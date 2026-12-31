import fnmatch
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    ClassVar,
    Dict,
    Iterator,
    List,
    Optional,
    OrderedDict,
    Set,
    Tuple,
    Type,
    Union,
)

from jinja2 import Template
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment

from holmes.core.json_schema_coerce import coerce_params
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FilePath,
    PrivateAttr,
    model_validator,
)
from rich.console import Console
from rich.table import Table

from holmes.common.env_vars import TOOL_SUBPROCESS_TIMEOUT_SECONDS
from holmes.core.llm import LLM
from holmes.core.openai_formatting import format_tool_to_open_ai_standard
from holmes.core.transformers import (
    Transformer,
    TransformerError,
    registry,
)
from holmes.plugins.prompts import load_and_render_prompt
from holmes.utils.config_utils import merge_transformers
from holmes.utils.memory_limit import check_oom_and_append_hint, get_ulimit_prefix
from holmes.utils.pydantic_utils import build_config_example

if TYPE_CHECKING:
    from holmes.core.transformers import BaseTransformer

logger = logging.getLogger(__name__)
# Named logger for user-facing display messages (tool progress lines).
# In interactive mode this logger is silenced; the CLI renders from stream events instead.
display_logger = logging.getLogger("holmes.display.tools")

# Tool commands currently running, each the leader of its own session.
_running_tool_processes: Set["subprocess.Popen[str]"] = set()


# How long a timed-out command gets to clean up after SIGTERM before SIGKILL.
_TERMINATE_GRACE_SECONDS = 5


def forward_terminal_signals_to_tool_commands() -> None:
    """Pass Ctrl+C (SIGINT) and terminal close (SIGHUP) on to running tool commands.

    Tool commands run in their own session, so the terminal's signals do not
    reach them. Without this, Holmes would wait for them (up to their timeout)
    on Ctrl+C, and they would keep running after the terminal closes."""
    for name in ("SIGINT", "SIGHUP"):
        if hasattr(signal, name):  # Windows has no SIGHUP
            _forward_signal_to_tool_commands(getattr(signal, name))


def _forward_signal_to_tool_commands(sig: signal.Signals) -> None:
    previous_handler = signal.getsignal(sig)
    if previous_handler is None or previous_handler == signal.SIG_IGN:
        return  # ignored (e.g. a background job or nohup); keep it that way

    def handler(signum: int, frame: Any) -> None:
        # No lock: the handler may interrupt the thread that is updating the set.
        for process in list(_running_tool_processes):
            if process.returncode is None:
                _signal_process_group(process.pid, sig)
        if callable(previous_handler):
            previous_handler(signum, frame)
        else:
            # Default action: let the signal terminate Holmes as it would have.
            signal.signal(sig, signal.SIG_DFL)
            os.kill(os.getpid(), sig)

    signal.signal(sig, handler)


def _signal_process_group(pgid: int, sig: signal.Signals) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass  # already exited


def _session_process_groups(session_id: int) -> Set[int]:
    """Process groups in a session. A command can have several: GNU `timeout`,
    for example, moves itself and its child into a new group."""
    if os.path.isdir("/proc/self"):
        pids = [int(entry) for entry in os.listdir("/proc") if entry.isdigit()]
    else:  # macOS
        try:
            ps = subprocess.run(
                ["ps", "-A", "-o", "pid="], capture_output=True, text=True, timeout=5
            )
        except (OSError, subprocess.TimeoutExpired):
            return set()
        pids = [int(pid) for pid in ps.stdout.split()]

    groups = set()
    for pid in pids:
        try:
            if os.getsid(pid) == session_id:
                groups.add(os.getpgid(pid))
        except (ProcessLookupError, PermissionError):
            continue
    return groups


def _signal_session(session_id: int, sig: signal.Signals) -> None:
    # The leader's own group is always included, in case listing processes failed.
    for pgid in _session_process_groups(session_id) | {session_id}:
        _signal_process_group(pgid, sig)


class StructuredToolResultStatus(str, Enum):
    SUCCESS = "success"
    ERROR = "error"
    NO_DATA = "no_data"
    APPROVAL_REQUIRED = "approval_required"
    FRONTEND_PAUSE = "frontend_pause"

    def to_color(self) -> str:
        if self == StructuredToolResultStatus.SUCCESS:
            return "green"
        elif self == StructuredToolResultStatus.ERROR:
            return "red"
        elif self == StructuredToolResultStatus.APPROVAL_REQUIRED:
            return "yellow"
        elif self == StructuredToolResultStatus.FRONTEND_PAUSE:
            return "cyan"
        else:
            return "white"

    def to_emoji(self) -> str:
        if self == StructuredToolResultStatus.SUCCESS:
            return "✔"
        elif self == StructuredToolResultStatus.ERROR:
            return "❌"
        elif self == StructuredToolResultStatus.APPROVAL_REQUIRED:
            return "⚠️"
        elif self == StructuredToolResultStatus.FRONTEND_PAUSE:
            return "⏸"
        else:
            return "⚪️"


class StructuredToolResult(BaseModel):
    schema_version: str = "robusta:v1.0.0"
    status: StructuredToolResultStatus
    error: Optional[str] = None
    return_code: Optional[int] = None
    data: Optional[Any] = None
    images: Optional[List[Dict[str, str]]] = None
    url: Optional[str] = None
    invocation: Optional[str] = None
    params: Optional[Dict] = None
    icon_url: Optional[str] = None
    elapsed_seconds: Optional[float] = None
    # OAuth: real tools discovered by _connect placeholder, stored by the LLM layer
    oauth_tools: Optional[List[Any]] = Field(default=None, exclude=True)

    def stringify_data(self, compact: bool = True) -> Tuple[str, bool]:
        """Serialize the data field to a string.

        Args:
            compact: If True, produce minified JSON (saves tokens).
                     If False, produce pretty-printed JSON (readable for grep/head/tail).

        Returns:
            A tuple of (stringified_data, is_json).
        """
        if self.data is None:
            return "", False

        if isinstance(self.data, str):
            return self.data, False

        try:
            if isinstance(self.data, BaseModel):
                return self.data.model_dump_json(indent=None if compact else 2), True
            else:
                if compact:
                    return json.dumps(self.data, separators=(",", ":"), ensure_ascii=False), True
                else:
                    return json.dumps(self.data, indent=2, ensure_ascii=False), True
        except Exception:
            return str(self.data), False

    def get_stringified_data(self) -> str:
        text, _ = self.stringify_data(compact=True)
        return text


# Key under which a tool's approval check describes the sign-in it needs.
# Only the approval check sets it.
OAUTH_METADATA_PARAM = "__oauth_metadata"


class ApprovalRequirement(BaseModel):
    needs_approval: bool
    reason: str = ""
    # Prefixes to save when user approves (for bash toolset)
    prefixes_to_save: Optional[List[str]] = None


def sanitize(param):
    # allow empty strings to be unquoted - useful for optional params
    # it is up to the user to ensure that the command they are using is ok with empty strings
    # and if not to take that into account via an appropriate jinja template
    if param == "":
        return ""

    return shlex.quote(str(param))


def sanitize_params(params):
    return {k: sanitize(str(v)) for k, v in params.items()}


class ShellInjectionError(ValueError):
    """Raised when an untrusted value would inject shell syntax into a command."""


# Characters that can start a subshell/command substitution, break out of a
# quote, or trigger word-splitting/globbing once interpolated into a shell
# command. request_context values are attacker controlled (arbitrary HTTP
# headers, unauthenticated by default) and reach a /bin/bash sink, so we reject
# any value containing these. Rejecting (rather than shlex.quote'ing) is what
# makes the value inert regardless of how the tool template quotes it: the
# documented `-H "X-Token: {{ ... }}"` pattern nests the value inside double
# quotes, where `$(...)`/backticks still execute and shlex.quote's single-quote
# wrapping would only be inserted as literal characters. Legitimate tokens
# (JWTs, API keys, tenant ids, `Bearer <token>`) contain none of these, so
# permitted values render exactly as they did before this fix. See ROB-1104.
_SHELL_METACHARACTERS = frozenset("`$\\\"'();|&<>*?[]{}\n\r")


def reject_shell_metacharacters(value: str, source: str) -> str:
    found = sorted({c for c in value if c in _SHELL_METACHARACTERS})
    if found:
        raise ShellInjectionError(
            f"{source} contains disallowed shell metacharacter(s) "
            f"{''.join(found)!r}; refusing to run it in a shell command. "
            f"Disallowed: {''.join(sorted(_SHELL_METACHARACTERS))!r}"
        )
    return value


class _ShellSafeOnReadDict(Mapping[str, Any]):
    """Checks values only when read, so unused headers (`Accept: */*`) pass."""

    def __init__(self, data: Mapping[str, Any], label: str):
        self._data = {k.lower(): (k, v) for k, v in data.items()}
        self._label = label

    def __getitem__(self, key: str) -> Any:
        value = self._data[key.lower()][1]
        if isinstance(value, str):
            reject_shell_metacharacters(value, f"{self._label} {key!r}")
        return value

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and key.lower() in self._data

    def __iter__(self) -> Iterator[str]:
        return (k for k, _ in self._data.values())

    def __len__(self) -> int:
        return len(self._data)

    def __repr__(self) -> str:
        return repr(dict(self.items()))


# Blocks `_`-prefixed attributes, so a template can't read `_data` unchecked.
_TEMPLATE_SANDBOX = SandboxedEnvironment()


class PrerequisiteCacheMode(str, Enum):
    """Controls how prerequisite check results are cached.

    DISABLED:      Run full prerequisite checks eagerly, no disk caching.
    ENABLED:       Use cached results if available; fast config-validity checks on startup.
    FORCE_REFRESH: Re-run all checks now and update the disk cache.
    """

    DISABLED = "disabled"
    ENABLED = "enabled"
    FORCE_REFRESH = "force_refresh"


class ToolsetStatusEnum(str, Enum):
    ENABLED = "enabled"
    DISABLED = "disabled"
    FAILED = "failed"


class ToolsetTag(str, Enum):
    CORE = "core"
    CLUSTER = "cluster"
    CLI = "cli"


# The toolset tags of the Holmes server's cached tool executor. See
# Config.create_server_tool_executor for how server callers must request it.
SERVER_TOOLSET_TAGS = [ToolsetTag.CORE, ToolsetTag.CLUSTER]


class ToolsetType(str, Enum):
    BUILTIN = "built-in"
    CUSTOMIZED = "custom"
    MCP = "mcp"
    HTTP = "http"
    DATABASE = "database"
    MONGODB = "mongodb"


class ToolParameter(BaseModel):
    description: Optional[str] = None
    # JSON Schema allows type to be a string or array of strings for union types
    # e.g., "string" or ["string", "null"] for nullable types
    type: Union[str, List[str]] = "string"
    required: bool = True
    properties: Optional[Dict[str, "ToolParameter"]] = None  # For object types
    items: Optional["ToolParameter"] = None  # For array item schemas
    enum: Optional[List[Any]] = None  # For restricting to specific values (JSON Schema allows any type)
    # For object types: stores the additionalProperties JSON Schema value.
    # None = not specified, False = no additional properties allowed,
    # dict = schema for dynamic key-value maps (e.g. Dict[str, str])
    additional_properties: Optional[Union[bool, Dict[str, Any]]] = None
    # JSON Schema validation keywords (minItems, maxItems, minimum, maximum,
    # minLength, maxLength, pattern, etc.) preserved from the source schema.
    # These are passed through to the OpenAI-formatted schema so the LLM
    # knows about constraints.
    json_schema_extra: Optional[Dict[str, Any]] = None
    # For union types with multiple non-null branches (anyOf in JSON Schema).
    # When set, type_to_open_ai_schema emits {"anyOf": [...]} instead of a
    # single type.  Each entry is a ToolParameter representing one branch.
    any_of: Optional[List["ToolParameter"]] = None

    def is_strict_compatible(self) -> bool:
        """Check if this parameter (and all nested parameters) can be used in strict mode.

        Strict mode requires additionalProperties: false on all objects.
        Parameters with dynamic keys (additionalProperties set to a schema dict or True)
        are incompatible with strict mode.
        """
        # If this parameter has additionalProperties with a schema or True, it's not strict-compatible
        if self.additional_properties is not None and self.additional_properties is not False:
            return False
        # A free-form object (no properties, additionalProperties unspecified) would be
        # closed with additionalProperties: false, leaving `{}` as its only valid value.
        types = self.type if isinstance(self.type, list) else [self.type]
        if "object" in types and not self.properties and self.additional_properties is None:
            return False
        # Recursively check nested properties
        if self.properties:
            for prop in self.properties.values():
                if not prop.is_strict_compatible():
                    return False
        # Recursively check array items
        if self.items and not self.items.is_strict_compatible():
            return False
        # Recursively check anyOf branches
        if self.any_of:
            for branch in self.any_of:
                if not branch.is_strict_compatible():
                    return False
        return True

    @property
    def primary_type(self) -> str:
        """Return the primary (non-null) type as a string."""
        if isinstance(self.type, list):
            non_null = [t for t in self.type if t != "null"]
            return non_null[0] if non_null else "string"
        return self.type


class ToolInvokeContext(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    tool_number: Optional[int] = None
    user_approved: bool = False
    llm: LLM
    max_token_count: int
    tool_call_id: str
    tool_name: str
    session_approved_prefixes: List[
        str
    ] = []  # Bash prefixes approved during this session
    request_context: Optional[Dict[str, Any]] = None

    def model_dump(self, **kwargs):
        """Override to exclude sensitive context from serialization"""
        data = super().model_dump(**kwargs)
        if data.get("request_context"):
            data["request_context"] = {
                k: "***REDACTED***" for k in data["request_context"].keys()
            }
        return data

    def __str__(self):
        """Override to prevent accidental context leakage in logs"""
        context_keys = list((self.request_context or {}).keys())
        return f"ToolInvokeContext(tool_number={self.tool_number}, user_approved={self.user_approved}, context_keys={context_keys})"


class Tool(ABC, BaseModel):
    # False keeps a tool out of cross-cluster publication and remote execution.
    remotely_callable: ClassVar[bool] = True

    name: str
    description: str
    parameters: Dict[str, ToolParameter] = {}
    user_description: Optional[str] = (
        None  # templated string to show to the user describing this tool invocation (not seen by llm)
    )
    icon_url: Optional[str] = Field(
        default=None,
        description="The URL of the icon for the tool, if None will get toolset icon",
    )
    transformers: Optional[List[Transformer]] = None

    # Private attribute to store initialized transformer instances for performance
    _transformer_instances: Optional[List["BaseTransformer"]] = PrivateAttr(
        default=None
    )

    def model_post_init(self, __context) -> None:
        """Initialize transformer instances once during tool creation for better performance."""
        logger.debug(
            f"Tool '{self.name}' model_post_init: creating transformer instances"
        )

        if self.transformers:
            logger.debug(
                f"Tool '{self.name}' has {len(self.transformers)} transformers to initialize"
            )
            self._transformer_instances = []
            for transformer in self.transformers:
                if not transformer:
                    continue
                logger.debug(
                    f"  Initializing transformer '{transformer.name}' with config: {transformer.config}"
                )
                try:
                    # Create transformer instance once and cache it
                    transformer_instance = registry.create_transformer(
                        transformer.name, transformer.config
                    )
                    self._transformer_instances.append(transformer_instance)
                    logger.debug(
                        f"Initialized transformer '{transformer.name}' for tool '{self.name}'"
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to initialize transformer '{transformer.name}' for tool '{self.name}': {e}"
                    )
                    # Continue with other transformers, don't fail the entire initialization
                    continue
        else:
            logger.debug(f"Tool '{self.name}' has no transformers")
            self._transformer_instances = None

    def _coerce_params(self, params: Dict) -> Dict:
        """Coerce LLM tool-call parameters to match their JSON Schema types.

        Delegates to :func:`holmes.core.json_schema_coerce.coerce_params`.
        See that module's docstring for the full rationale and design notes.
        """
        return coerce_params(params, self.parameters, tool_name=self.name)

    def get_openai_format(self):
        return format_tool_to_open_ai_standard(
            tool_name=self.name,
            tool_description=self.description,
            tool_parameters=self.parameters,
        )

    def invoke(
        self,
        params: Dict,
        context: ToolInvokeContext,
    ) -> StructuredToolResult:
        if isinstance(params, dict):
            params.pop(OAUTH_METADATA_PARAM, None)

        tool_number_str = f"#{context.tool_number} " if context.tool_number else ""
        display_logger.info(
            f"Running tool {tool_number_str}[bold]{self.name}[/bold]: {self.get_parameterized_one_liner(params)}"
        )

        if not context.user_approved:
            approval_check = self._get_approval_requirement(params, context)
            if approval_check and approval_check.needs_approval:
                display_logger.info(
                    f"  [yellow]Tool '{self.name}' requires approval: {approval_check.reason}[/yellow]"
                )
                # Bash toolset: override suggested_prefixes with filtered list
                if approval_check.prefixes_to_save is not None:
                    params["suggested_prefixes"] = approval_check.prefixes_to_save
                return StructuredToolResult(
                    status=StructuredToolResultStatus.APPROVAL_REQUIRED,
                    error=approval_check.reason,
                    params=params,
                    invocation=self.get_parameterized_one_liner(params),
                )

        params = self._coerce_params(params)

        start_time = time.time()
        result = self._invoke(params=params, context=context)
        result.icon_url = self.icon_url

        transformed_result = self._apply_transformers(result)
        elapsed = time.time() - start_time
        transformed_result.elapsed_seconds = elapsed
        output_str = (
            transformed_result.get_stringified_data()
            if hasattr(transformed_result, "get_stringified_data")
            else str(transformed_result)
        )
        show_hint = f"/show {context.tool_number}" if context.tool_number else "/show"
        line_count = output_str.count("\n") + 1 if output_str else 0
        display_logger.info(
            f"  [dim]Finished {tool_number_str}with status {transformed_result.status.value} in {elapsed:.2f}s, output length: {len(output_str):,} characters ({line_count:,} lines) - {show_hint} to view contents[/dim]"
        )
        return transformed_result

    def _get_approval_requirement(
        self, params: Dict, context: ToolInvokeContext
    ) -> Optional[ApprovalRequirement]:
        toolset_approval = self._check_approval_config()
        if toolset_approval and toolset_approval.needs_approval:
            return toolset_approval
        return self.requires_approval(params, context)

    def _check_approval_config(self) -> Optional[ApprovalRequirement]:
        toolset = getattr(self, "toolset", None)
        if not toolset:
            return None

        # Match the real name, not the collision-namespaced exposed name.
        real_name = getattr(self, "mcp_tool_name", "") or self.name
        for pattern in getattr(toolset, "approval_required_tools", []):
            if fnmatch.fnmatch(real_name, pattern):
                return ApprovalRequirement(
                    needs_approval=True,
                    reason=f"Tool '{real_name}' matches approval pattern '{pattern}'",
                )
        return None

    def requires_approval(
        self, params: Dict, context: ToolInvokeContext
    ) -> Optional[ApprovalRequirement]:
        """Override to implement tool-specific approval logic."""
        return None

    def _apply_transformers(self, result: StructuredToolResult) -> StructuredToolResult:
        """
        Apply configured transformers to the tool result.

        Args:
            result: The original tool result

        Returns:
            The tool result with transformed data, or original result if transformation fails
        """
        if (
            not self._transformer_instances
            or result.status != StructuredToolResultStatus.SUCCESS
        ):
            return result

        # Get the output string to transform
        original_data = result.get_stringified_data()
        if not original_data:
            return result

        transformed_data = original_data
        transformers_applied = []

        # Use cached transformer instances instead of creating new ones
        for transformer_instance in self._transformer_instances:
            try:
                # Check if transformer should be applied
                if not transformer_instance.should_apply(transformed_data):
                    logger.debug(
                        f"Transformer '{transformer_instance.name}' skipped for tool '{self.name}' (conditions not met)"
                    )
                    continue

                # Apply transformation
                pre_transform_size = len(transformed_data)
                transform_start_time = time.time()
                original_data = transformed_data  # Keep a copy for potential reversion
                transformed_data = transformer_instance.transform(transformed_data)
                transform_elapsed = time.time() - transform_start_time

                # Check if this is llm_summarize and revert if summary is not smaller
                post_transform_size = len(transformed_data)
                if (
                    transformer_instance.name == "llm_summarize"
                    and post_transform_size >= pre_transform_size
                ):
                    # Revert to original data if summary is not smaller
                    transformed_data = original_data
                    logger.debug(
                        f"Transformer '{transformer_instance.name}' reverted for tool '{self.name}' "
                        f"(output size {post_transform_size:,} >= input size {pre_transform_size:,})"
                    )
                    continue  # Don't mark as applied

                transformers_applied.append(transformer_instance.name)

                # Generic logging - transformers can override this with their own specific metrics
                size_change = post_transform_size - pre_transform_size
                logger.info(
                    f"Applied transformer '{transformer_instance.name}' to tool '{self.name}' output "
                    f"in {transform_elapsed:.2f}s (size: {pre_transform_size:,} → {post_transform_size:,} chars, "
                    f"change: {size_change:+,})"
                )

            except TransformerError as e:
                logger.warning(
                    f"Transformer '{transformer_instance.name}' failed for tool '{self.name}': {e}"
                )
                # Continue with other transformers, don't fail the entire chain
                continue
            except Exception as e:
                logger.error(
                    f"Unexpected error applying transformer '{transformer_instance.name}' to tool '{self.name}': {e}"
                )
                # Continue with other transformers
                continue

        # If any transformers were applied, update the result
        if transformers_applied:
            # Create a copy of the result with transformed data
            result_dict = result.model_dump(exclude={"data"})
            result_dict["data"] = transformed_data
            return StructuredToolResult(**result_dict)

        return result

    @abstractmethod
    def _invoke(
        self,
        params: dict,
        context: ToolInvokeContext,
    ) -> StructuredToolResult:
        """
        params: the tool params
        user_approved: whether the tool call is approved by the user. Can be used to confidently execute unsafe actions.
        """
        pass

    @abstractmethod
    def get_parameterized_one_liner(self, params: Dict) -> str:
        return ""


class YAMLTool(Tool, BaseModel):
    command: Optional[str] = None
    script: Optional[str] = None
    # Overrides TOOL_SUBPROCESS_TIMEOUT_SECONDS for tools that need longer (or less).
    timeout_seconds: Optional[int] = Field(default=None, gt=0)

    def __init__(self, **data):
        super().__init__(**data)
        self.__infer_parameters()

    def __infer_parameters(self):
        # Find parameters that appear inside self.command or self.script but weren't declared in parameters
        template = self.command or self.script
        # Shell comments may mention {{ placeholders }} in prose; those are not parameters
        executable_template = re.sub(r"^\s*#.*$", "", template, flags=re.MULTILINE)
        inferred_params = re.findall(
            r"\{\{\s*([\w]+)[\.\|]?.*?\s*\}\}", executable_template
        )
        # TODO: if filters were used in template, take only the variable name
        # Regular expression to match Jinja2 placeholders with or without filters
        # inferred_params = re.findall(r'\{\{\s*(\w+)(\s*\|\s*[^}]+)?\s*\}\}', self.command)
        # for param_tuple in inferred_params:
        #    param = param_tuple[0]  # Extract the parameter name
        #    if param not in self.parameters:
        #        self.parameters[param] = ToolParameter()
        for param in inferred_params:
            if param not in self.parameters:
                self.parameters[param] = ToolParameter()

    def get_parameterized_one_liner(self, params) -> str:
        params = sanitize_params(params)
        if self.user_description:
            template = Template(self.user_description)
        else:
            cmd_or_script = self.command or self.script
            template = Template(cmd_or_script)  # type: ignore
        return template.render(params)

    def _build_context(
        self, params: dict, request_context: Optional[Dict[str, Any]] = None
    ) -> dict:
        params = sanitize_params(params)
        context: Dict[str, Any] = {**params}
        context["env"] = os.environ
        # request_context (propagated HTTP headers, user_id, ...) is attacker
        # controlled and reaches the same /bin/bash sink as tool params, but
        # unlike params it is never something the tool author designed for.
        # A value with shell metacharacters is rejected when the template reads
        # it; permitted values are passed through unchanged so legitimate tokens
        # render exactly as before, in whatever quoting the template uses (ROB-1104).
        request_context = request_context or {}
        headers = _ShellSafeOnReadDict(
            request_context.get("headers") or {}, "request header"
        )
        # Lookups are case-insensitive, so a "Headers" key would replace `headers`.
        rest = {k: v for k, v in request_context.items() if k.lower() != "headers"}
        context["request_context"] = _ShellSafeOnReadDict(
            {**rest, "headers": headers}, "request_context"
        )
        return context

    def _get_status(
        self, return_code: int, raw_output: str
    ) -> StructuredToolResultStatus:
        if return_code != 0:
            return StructuredToolResultStatus.ERROR
        if raw_output == "":
            return StructuredToolResultStatus.NO_DATA
        return StructuredToolResultStatus.SUCCESS

    def _invoke(
        self,
        params: dict,
        context: ToolInvokeContext,
    ) -> StructuredToolResult:
        try:
            if self.command is not None:
                raw_output, return_code, invocation = self.__invoke_command(
                    params, context.request_context
                )
            else:
                raw_output, return_code, invocation = self.__invoke_script(
                    params, context.request_context
                )
        except (ShellInjectionError, SecurityError) as e:
            return StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error=str(e),
                params=params,
            )

        error = (
            None
            if return_code == 0
            else f"Command `{invocation}` failed with return code {return_code}"
        )
        status = self._get_status(return_code, raw_output)

        return StructuredToolResult(
            status=status,
            error=error,
            return_code=return_code,
            data=raw_output,
            params=params,
            invocation=invocation,
        )

    def __invoke_command(
        self,
        params: dict,
        request_context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, int, str]:
        context = self._build_context(params, request_context)
        command = os.path.expandvars(self.command)  # type: ignore
        template = _TEMPLATE_SANDBOX.from_string(command)
        rendered_command = template.render(context)
        output, return_code = self.__execute_subprocess(rendered_command)
        return output, return_code, rendered_command

    def __invoke_script(
        self,
        params: dict,
        request_context: Optional[Dict[str, Any]] = None,
    ) -> Tuple[str, int, str]:
        context = self._build_context(params, request_context)
        script = os.path.expandvars(self.script)  # type: ignore
        template = _TEMPLATE_SANDBOX.from_string(script)
        rendered_script = template.render(context)

        with tempfile.NamedTemporaryFile(
            mode="w+", delete=False, suffix=".sh"
        ) as temp_script:
            temp_script.write(rendered_script)
            temp_script_path = temp_script.name
        subprocess.run(["chmod", "+x", temp_script_path], check=True)

        try:
            output, return_code = self.__execute_subprocess(temp_script_path)
        finally:
            try:
                os.remove(temp_script_path)
            except FileNotFoundError:
                pass
        return output, return_code, rendered_script

    def __execute_subprocess(self, cmd: str) -> Tuple[str, int]:
        try:
            logger.debug(f"Running `{cmd}`")
            protected_cmd = get_ulimit_prefix() + cmd

            # start_new_session=True puts the shell (and everything it spawns,
            # e.g. `kubectl`) in its own session, so a timeout can stop all of it
            # instead of leaving orphaned grandchildren running forever.
            timeout = self.timeout_seconds or TOOL_SUBPROCESS_TIMEOUT_SECONDS
            process = subprocess.Popen(
                protected_cmd,
                shell=True,
                executable="/bin/bash",
                text=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            _running_tool_processes.add(process)
            try:
                stdout, _ = process.communicate(timeout=timeout)
                return_code = process.returncode
            except subprocess.TimeoutExpired:
                logger.warning(
                    f"Tool `{self.name}` did not complete within "
                    f"{timeout}s, killing it"
                )
                stdout = self.__terminate_session_and_collect_output(process)
                # 124 is the conventional timeout exit code (matches GNU `timeout`)
                return_code = 124
                timeout_notice = (
                    f"Command timed out after {timeout} seconds and was killed."
                )
                output = f"{stdout}\n{timeout_notice}" if stdout else timeout_notice
                return output, return_code
            finally:
                _running_tool_processes.discard(process)

            output = (stdout or "").strip()
            output = check_oom_and_append_hint(output, return_code)
            return output, return_code
        except Exception as e:
            logger.error(
                f"An unexpected error occurred while running '{cmd}': {e}",
                exc_info=True,
            )
            output = f"Command execution failed with error: {e}"
            return output, 1

    @staticmethod
    def __terminate_session_and_collect_output(
        process: "subprocess.Popen[str]",
    ) -> str:
        """Stop everything a timed-out command started and return the output it
        had produced. SIGTERM first, so clients that clean up on exit (e.g.
        `kubectl run --rm`) can do so, then SIGKILL for whatever is left."""
        # start_new_session makes the shell the session leader, so its pid is the
        # session id, even after the shell itself has exited.
        session_id = process.pid
        deadline = time.monotonic() + _TERMINATE_GRACE_SECONDS
        _signal_session(session_id, signal.SIGTERM)
        try:
            stdout, _ = process.communicate(timeout=_TERMINATE_GRACE_SECONDS)
            # Processes that redirected their output don't hold the pipe open,
            # but they get the same grace period.
            while _session_process_groups(session_id) and time.monotonic() < deadline:
                time.sleep(0.1)
            _signal_session(session_id, signal.SIGKILL)
        except subprocess.TimeoutExpired:
            _signal_session(session_id, signal.SIGKILL)
            try:
                stdout, _ = process.communicate(timeout=5)
            except subprocess.TimeoutExpired as e:
                # A descendant that started its own session can still hold the
                # pipe open; never block forever, but keep the output read so
                # far. e.output is raw bytes even in text mode.
                stdout = e.output
                if isinstance(stdout, bytes):
                    stdout = stdout.decode(errors="replace")
        return (stdout or "").strip()


class StaticPrerequisite(BaseModel):
    enabled: bool
    disabled_reason: str


class CallablePrerequisite(BaseModel):
    callable: Callable[[dict[str, Any]], Tuple[bool, str]]


class ToolsetCommandPrerequisite(BaseModel):
    command: str  # must complete successfully (error code 0) for prereq to be satisfied
    expected_output: Optional[str] = None  # optional


class ToolsetEnvironmentPrerequisite(BaseModel):
    env: List[str] = []  # optional


def _prereq_priority(prereq: Union[StaticPrerequisite, ToolsetCommandPrerequisite, ToolsetEnvironmentPrerequisite, CallablePrerequisite]) -> int:
    """Priority ordering for prerequisite checks. Lower number = higher priority.

    Static checks and env vars are fast config-validity checks (0-1).
    Callable and command checks may involve network/IO and are deferrable (2-3).
    """
    if isinstance(prereq, StaticPrerequisite):
        return 0
    elif isinstance(prereq, ToolsetEnvironmentPrerequisite):
        return 1
    elif isinstance(prereq, CallablePrerequisite):
        return 2
    elif isinstance(prereq, ToolsetCommandPrerequisite):
        return 3
    return 4


class Toolset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    experimental: bool = False
    config_classes: ClassVar[List[Type[BaseModel]]] = []

    enabled: bool = False
    name: str
    description: str
    docs_url: Optional[str] = None
    icon_url: Optional[str] = None
    installation_instructions: Optional[str] = None
    prerequisites: List[
        Union[
            StaticPrerequisite,
            ToolsetCommandPrerequisite,
            ToolsetEnvironmentPrerequisite,
            CallablePrerequisite,
        ]
    ] = []
    tools: List[Tool]
    tags: List[ToolsetTag] = Field(
        default_factory=lambda: [ToolsetTag.CORE],
    )
    config: Optional[Any] = None

    llm_instructions: Optional[str] = None
    transformers: Optional[List[Transformer]] = None

    approval_required_tools: List[str] = Field(
        default_factory=list,
        description="Tool names/patterns that require user approval before execution (use '*' for all tools)",
    )
    expose_remotely: bool = Field(
        default=False,
        description=(
            "Publish this toolset's tools so Holmes instances in other clusters "
            "can run them here via relay's platform-mcp (cross-cluster remote "
            "tool execution). Only meaningful for toolsets that must run inside "
            "this cluster (kubectl, in-cluster prometheus, ...)."
        ),
    )
    status_refresh_interval_seconds: Optional[int] = Field(
        default=None,
        gt=0,
        description=(
            "Re-check this toolset at most once per this many seconds during the "
            "server's periodic status refresh, keeping its last status and tools in "
            "between. Unset, it is re-checked on every refresh "
            "(TOOLSET_STATUS_REFRESH_INTERVAL_SECONDS)."
        ),
    )

    def remote_exposure_default(
        self, instance_config: Optional[Dict[str, Any]] = None
    ) -> Optional[bool]:
        """Per-instance locality heuristic for remote exposure.

        A fallback: it applies only when neither the instance nor the user's
        toolset-level config sets ``expose_remotely``. Returns True/False to
        expose or withhold the instance, or None for "no opinion" (use the
        toolset's default ``expose_remotely``). Toolsets that are only useful
        in-cluster for some configs (e.g. prometheus: in-cluster URL vs
        external SaaS) override this.
        """
        return None

    # Marks internal agent-machinery toolsets (TodoWrite, skills, platform-mcp
    # client) that must NEVER be exposed remotely, regardless of
    # expose_remotely. Deliberately a PrivateAttr + read-only property rather
    # than a model field: with `extra="forbid"` a user config can neither set
    # nor unset it (a core toolset must stay core). Subclasses / the
    # multi-instance wrapper set ``self._is_core`` directly.
    _is_core: bool = PrivateAttr(default=False)

    # Set when user config sets expose_remotely, so it wins over the
    # toolset's locality heuristic for every instance that doesn't set its own.
    _expose_remotely_explicit: bool = PrivateAttr(default=False)

    @property
    def is_core(self) -> bool:
        return self._is_core

    # warning! private attributes are not copied, which can lead to subtle bugs.
    # e.g. l.extend([some_tool]) will reset these private attribute to None

    # Lazy initialization tracking
    _lazy_init: bool = PrivateAttr(default=False)
    _initialized: bool = PrivateAttr(default=True)
    _init_lock: threading.Lock = PrivateAttr(default_factory=threading.Lock)

    # Set by the prerequisite-check timeout handler to tell a still-running
    # background worker to stop mutating self.status / self.error after the
    # main thread has already marked this toolset FAILED.
    _prereq_aborted: bool = PrivateAttr(default=False)

    # status fields that be cached
    type: Optional[ToolsetType] = None
    path: Optional[FilePath] = None
    status: ToolsetStatusEnum = ToolsetStatusEnum.DISABLED
    error: Optional[str] = None
    meta: Optional[Dict[str, Any]] = None

    # Optional top-level YAML disambiguator for multi-variant toolsets
    # (e.g. Database: `subtype: mysql`; Prometheus: `subtype: victoriametrics`).
    # The value is toolset-specific; consult the toolset's documentation for
    # accepted values. Toolsets that don't support variants ignore this field.
    subtype: Optional[str] = None

    def override_with(self, override: "Toolset") -> None:
        """
        Overrides the current attributes with values from the Toolset loaded from custom config
        if they are not None.
        """
        # Read values via getattr (not model_dump) so custom types like benedict
        # don't round-trip through a serializer that loses in-place mutations
        # such as env-var substitution.
        for field in override.model_fields_set:
            if field == "name" or field not in self.__class__.model_fields:
                continue
            value = getattr(override, field)
            if value in (None, [], {}, ""):
                continue
            setattr(self, field, value)
            if field == "expose_remotely":
                self._expose_remotely_explicit = True

    @model_validator(mode="before")
    def warn_on_removed_restricted_tools(cls, values):
        # Backwards compatibility: the restricted_tools mechanism was removed.
        # Ignore the deprecated key (rather than hard-failing old configs) and
        # warn so users migrate to approval_required_tools.
        if isinstance(values, dict) and "restricted_tools" in values:
            values.pop("restricted_tools", None)
            logging.warning(
                "Config field 'restricted_tools' has been removed and is now "
                "ignored. Tool approval is controlled solely by "
                "'approval_required_tools'."
            )
        return values

    @model_validator(mode="before")
    def preprocess_tools(cls, values):
        transformers = values.get("transformers", None)
        tools_data = values.get("tools", [])

        # Convert raw dict transformers to Transformer objects BEFORE merging
        if transformers:
            converted_transformers = []
            for t in transformers:
                if isinstance(t, dict):
                    try:
                        transformer_obj = Transformer(**t)
                        # Check if transformer is registered
                        from holmes.core.transformers import registry

                        if not registry.is_registered(transformer_obj.name):
                            logger.warning(
                                f"Invalid toolset transformer configuration: Transformer '{transformer_obj.name}' is not registered"
                            )
                            continue  # Skip invalid transformer
                        converted_transformers.append(transformer_obj)
                    except Exception as e:
                        # Log warning and skip invalid transformer
                        logger.warning(
                            f"Invalid toolset transformer configuration: {e}"
                        )
                        continue
                else:
                    # Already a Transformer object
                    converted_transformers.append(t)
            transformers = converted_transformers if converted_transformers else None

        tools = []
        for tool in tools_data:
            if isinstance(tool, dict):
                # Convert tool-level transformers to Transformer objects
                tool_transformers = tool.get("transformers")
                if tool_transformers:
                    converted_tool_transformers = []
                    for t in tool_transformers:
                        if isinstance(t, dict):
                            try:
                                transformer_obj = Transformer(**t)
                                # Check if transformer is registered
                                from holmes.core.transformers import registry

                                if not registry.is_registered(transformer_obj.name):
                                    logger.warning(
                                        f"Invalid tool transformer configuration: Transformer '{transformer_obj.name}' is not registered"
                                    )
                                    continue  # Skip invalid transformer
                                converted_tool_transformers.append(transformer_obj)
                            except Exception as e:
                                # Log warning and skip invalid transformer
                                logger.warning(
                                    f"Invalid tool transformer configuration: {e}"
                                )
                                continue
                        else:
                            # Already a Transformer object
                            converted_tool_transformers.append(t)
                    tool_transformers = (
                        converted_tool_transformers
                        if converted_tool_transformers
                        else None
                    )

                # Merge toolset-level transformers with tool-level configs
                tool["transformers"] = merge_transformers(
                    base_transformers=transformers,
                    override_transformers=tool_transformers,
                )
            if isinstance(tool, Tool):
                # Merge toolset-level transformers with tool-level configs
                tool.transformers = merge_transformers(  # type: ignore
                    base_transformers=transformers,
                    override_transformers=tool.transformers,
                )
            tools.append(tool)
        values["tools"] = tools

        return values

    def get_environment_variables(self) -> List[str]:
        env_vars = set()

        for prereq in self.prerequisites:
            if isinstance(prereq, ToolsetEnvironmentPrerequisite):
                env_vars.update(prereq.env)
        return list(env_vars)

    def interpolate_command(self, command: str) -> str:
        interpolated_command = os.path.expandvars(command)

        return interpolated_command

    @property
    def missing_config(self) -> bool:
        """True when this toolset has required config fields but no config was provided."""
        if not self.config_classes:
            return False

        requires_config = any(
            config_cls.has_required_fields()
            for config_cls in self.config_classes
            if hasattr(config_cls, "has_required_fields")
        )
        if not requires_config:
            return False

        return self.config is None

    def check_prerequisites(self, silent: bool = False):
        if self._prereq_aborted:
            # Timeout handler has already finalized status; don't touch it.
            return

        # Sort prerequisites by type to fail fast on missing env vars before
        # running slow commands (e.g., ArgoCD checks that timeout):
        # 1. Static checks (instant)
        # 2. Environment variable checks (instant, often required by commands)
        # 3. Callable checks (variable speed)
        # 4. Command checks (slowest - may timeout or hang)
        sorted_prereqs = sorted(self.prerequisites, key=_prereq_priority)

        # Accumulate results in locals so we can commit atomically at the end
        # — a concurrent timeout-handler may declare this toolset FAILED while
        # we're mid-check, and we must not overwrite that decision.
        local_status: ToolsetStatusEnum = ToolsetStatusEnum.ENABLED
        local_error: Optional[str] = None

        for prereq in sorted_prereqs:
            if self._prereq_aborted:
                return
            if isinstance(prereq, ToolsetCommandPrerequisite):
                try:
                    command = self.interpolate_command(prereq.command)
                    result = subprocess.run(
                        command,
                        shell=True,
                        check=True,
                        text=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    if (
                        prereq.expected_output
                        and prereq.expected_output not in result.stdout
                    ):
                        local_status = ToolsetStatusEnum.FAILED
                        local_error = f"`{prereq.command}` did not include `{prereq.expected_output}`"
                except subprocess.CalledProcessError as e:
                    local_status = ToolsetStatusEnum.FAILED
                    stderr = (e.stderr or "").strip()
                    detail = f": {stderr}" if stderr else ""
                    local_error = (
                        f"`{prereq.command}` failed with exit code {e.returncode}{detail}"
                    )

            elif isinstance(prereq, ToolsetEnvironmentPrerequisite):
                for env_var in prereq.env:
                    if env_var not in os.environ:
                        local_status = ToolsetStatusEnum.FAILED
                        local_error = f"Environment variable {env_var} was not set"

            elif isinstance(prereq, StaticPrerequisite):
                if not prereq.enabled:
                    local_status = ToolsetStatusEnum.FAILED
                    local_error = f"{prereq.disabled_reason}"

            elif isinstance(prereq, CallablePrerequisite):
                try:
                    (enabled, error_message) = prereq.callable(self.config or {})
                    if not enabled:
                        local_status = ToolsetStatusEnum.FAILED
                    if error_message:
                        local_error = f"{error_message}"
                except Exception as e:
                    logger.exception(f"Toolset {self.name} prerequisite check failed")
                    local_status = ToolsetStatusEnum.FAILED
                    local_error = f"Prerequisite call failed unexpectedly: {str(e)}"

            if local_status in (ToolsetStatusEnum.DISABLED, ToolsetStatusEnum.FAILED):
                # no point checking further prerequisites if one failed
                break

        if self._prereq_aborted:
            # Timeout handler claimed this toolset while we were running; honor it.
            return

        self.status = local_status
        self.error = local_error
        if local_status in (ToolsetStatusEnum.DISABLED, ToolsetStatusEnum.FAILED):
            if not silent:
                display_logger.info(f"❌ Toolset {self.name}: {self.error}")
            return

        if not silent:
            display_logger.info(f"✅ Toolset {self.name}")

    def check_config_prerequisites(self, silent: bool = False) -> None:
        """Run only fast config-validity checks (static flags and environment variables).

        Callable and command prerequisites are deferred for lazy initialization
        on first tool use. This avoids slow network/IO operations at startup when
        using cached toolset status.
        """
        self.status = ToolsetStatusEnum.ENABLED

        sorted_prereqs = sorted(self.prerequisites, key=_prereq_priority)
        has_deferred_prereqs = False

        for prereq in sorted_prereqs:
            if isinstance(prereq, StaticPrerequisite):
                if not prereq.enabled:
                    self.status = ToolsetStatusEnum.FAILED
                    self.error = f"{prereq.disabled_reason}"

            elif isinstance(prereq, ToolsetEnvironmentPrerequisite):
                for env_var in prereq.env:
                    if env_var not in os.environ:
                        self.status = ToolsetStatusEnum.FAILED
                        self.error = f"Environment variable {env_var} was not set"

            elif isinstance(prereq, (CallablePrerequisite, ToolsetCommandPrerequisite)):
                has_deferred_prereqs = True
                continue

            if (
                self.status == ToolsetStatusEnum.DISABLED
                or self.status == ToolsetStatusEnum.FAILED
            ):
                if not silent:
                    display_logger.info(f"❌ Toolset {self.name}: {self.error}")
                return

        if has_deferred_prereqs:
            self._lazy_init = True
            self._initialized = False
        else:
            self._initialized = True

    @property
    def needs_initialization(self) -> bool:
        """Whether this toolset requires lazy initialization before its tools can be used."""
        return self._lazy_init and not self._initialized

    def lazy_initialize(self, silent: bool = False) -> bool:
        """Run deferred initialization (callable and command prerequisites).

        Called on first tool use for toolsets that were loaded from cache.
        Thread-safe: concurrent calls from parallel tool invocations are
        serialized so that only one thread performs initialization.
        Returns True if initialization succeeded, False otherwise.
        """
        if self._initialized:
            return self.status == ToolsetStatusEnum.ENABLED

        with self._init_lock:
            # Re-check after acquiring lock; another thread may have initialized
            if self._initialized:
                return self.status == ToolsetStatusEnum.ENABLED

            display_logger.info(f"Lazily initializing toolset {self.name}...")
            self.check_prerequisites(silent=silent)
            self._initialized = True
            self._lazy_init = False
            return self.status == ToolsetStatusEnum.ENABLED

    def get_config_example(self) -> Optional[Dict[str, Any]]:
        """Returns a JSON-serializable example object for the toolset's configuration.

        Returns the example of the first config class (if any), otherwise returns None.
        """
        if self.config_classes:
            return build_config_example(self.config_classes[0])
        return None

    def get_config_schema(self) -> Optional[Dict[str, Any]]:
        """Returns the per-variant JSON Schema map for the toolset's configuration.

        Returns `{ config_class_name: <schema entry> }` if `config_classes` is
        set, otherwise None. Each entry's shape and the rules for hiding /
        requiring fields are documented on `ToolsetConfig.build_schema_entry`.
        """
        if not self.config_classes:
            return None
        return {cls.__name__: cls.build_schema_entry() for cls in self.config_classes}

    def _load_llm_instructions(self, jinja_template: str):
        tool_names = [t.name for t in self.tools]
        self.llm_instructions = load_and_render_prompt(
            prompt=jinja_template,
            context={"tool_names": tool_names, "config": self.config},
        )

    def _load_llm_instructions_from_file(self, file_dir: str, filename: str) -> None:
        """Helper method to load LLM instructions from a jinja2 template file.

        Args:
            file_dir: Directory where the template file is located (typically os.path.dirname(__file__))
            filename: Name of the jinja2 template file (e.g., "toolset_grafana_dashboard.jinja2")
        """
        template_file_path = os.path.abspath(os.path.join(file_dir, filename))
        self._load_llm_instructions(jinja_template=f"file://{template_file_path}")


class YAMLToolset(Toolset):
    tools: List[YAMLTool]  # type: ignore

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        if self.llm_instructions:
            self._load_llm_instructions(self.llm_instructions)


class ToolsetYamlFromConfig(Toolset):
    """
    ToolsetYamlFromConfig represents a toolset loaded from a YAML configuration file.
    To override a build-in toolset fields, we don't have to explicitly set all required fields,
    instead, we only put the fields we want to override in the YAML file.
    ToolsetYamlFromConfig helps py-pass the pydantic validation of the required fields and together with
    `override_with` method, a build-in toolset object with new configurations is created.
    """

    name: str
    # YamlToolset is loaded from a YAML file specified by the user and should be enabled by default
    # Built-in toolsets are exception and should be disabled by default when loaded
    enabled: bool = True
    prerequisites: List[
        Union[
            StaticPrerequisite,
            ToolsetCommandPrerequisite,
            ToolsetEnvironmentPrerequisite,
        ]
    ] = []  # type: ignore
    tools: Optional[List[YAMLTool]] = []  # type: ignore
    description: Optional[str] = None  # type: ignore
    docs_url: Optional[str] = None
    icon_url: Optional[str] = None
    installation_instructions: Optional[str] = None
    config: Optional[Any] = None
    url: Optional[str] = None  # MCP toolset

    approval_required_tools: List[str] = Field(default_factory=list)


class ToolsetDBModel(BaseModel):
    account_id: str
    cluster_id: str
    toolset_name: str
    icon_url: Optional[str] = None
    status: Optional[str] = None
    error: Optional[str] = None
    description: Optional[str] = None
    docs_url: Optional[str] = None
    installation_instructions: Optional[str] = None
    meta: Optional[Dict[str, Any]] = None
    # The publishing Holmes version; the platform routes remote tools by it.
    version: Optional[str] = None
    updated_at: str = Field(default_factory=datetime.now().isoformat)


def pretty_print_toolset_status(toolsets: list[Toolset], console: Console) -> None:
    display_fields = ["name", "status", "type", "path", "error"]
    toolsets_status = []
    for toolset in sorted(toolsets, key=lambda ts: ts.status.value):
        status_fields = ["name", "enabled", "status", "type", "path", "error"]
        toolset_status = json.loads(toolset.model_dump_json(include=status_fields))  # type: ignore

        # Merge enabled (configured/unconfigured) and status (enabled/failed) into one column:
        # failed & unconfigured -> unconfigured, enabled & unconfigured -> enabled
        # failed & configured -> failed, enabled & configured -> enabled
        raw_status = toolset_status.get("status", "")
        is_configured = toolset_status.get("enabled", False)
        error_value = toolset_status.get("error", "")

        if raw_status == "enabled":
            toolset_status["status"] = "[green]enabled[/green]"
        elif raw_status == "failed" and is_configured:
            toolset_status["status"] = "[red]failed[/red]"
            toolset_status["error"] = f"[red]{error_value}[/red]"
        elif raw_status == "failed" and not is_configured:
            toolset_status["status"] = "[yellow]unconfigured[/yellow]"
        else:
            toolset_status["status"] = f"[yellow]{raw_status}[/yellow]"

        # Replace None with "" for Path and Error columns
        for field in ["path", "error"]:
            if toolset_status.get(field) is None:
                toolset_status[field] = ""

        order_toolset_status = OrderedDict(
            (k.capitalize(), toolset_status[k])
            for k in display_fields
            if k in toolset_status
        )
        toolsets_status.append(order_toolset_status)

    table = Table(show_header=True, header_style="bold")
    for col in display_fields:
        table.add_column(col.capitalize())

    for row in toolsets_status:
        table.add_row(*(str(row.get(col.capitalize(), "")) for col in display_fields))

    console.print(table)
