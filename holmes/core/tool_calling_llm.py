import concurrent.futures
import json
from json import tool
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Type, Union

# Named logger for user-facing display messages (tool progress, AI messages, etc.)
# In interactive mode this logger is silenced; the CLI renders from stream events instead.
display_logger = logging.getLogger("holmes.display.tool_calling_llm")

import sentry_sdk
from openai import APIError, BadRequestError
from openai.types.chat.chat_completion_message_tool_call import (
    ChatCompletionMessageToolCall,
)
from pydantic import BaseModel, Field

from holmes.common.env_vars import (
    LOG_LLM_USAGE_RESPONSE,
    RESET_REPEATED_TOOL_CALL_CHECK_AFTER_COMPACTION,
    TEMPERATURE,
    load_bool,
)
from holmes.core.llm import LLM
from holmes.core.llm_rate_limit import LLMRetryCancelled, rate_limit_retry_scope
from holmes.core.llm_usage import (
    RequestStats,
    attach_request_usage,
    failure_usage,
)
from holmes.core.models import (
    FrontendToolResult,
    PendingFrontendToolCall,
    PendingToolApproval,
    ToolApprovalDecision,
    ToolCallResult,
)
from holmes.core.oauth_config import OAuthTokenExchangeError, _get_exchange_manager, parse_oauth_decision
from holmes.core.oauth_utils import _get_token_manager
from holmes.core.relay_refusal import RELAY_REFUSAL_ERROR_CODES, RelayRefusal
from holmes.core.safeguards import prevent_overly_repeated_tool_call
from holmes.core.tools import (
    OAUTH_METADATA_PARAM,
    StructuredToolResult,
    StructuredToolResultStatus,
    ToolInvokeContext,
)
from holmes.core.tools_utils.tool_context_window_limiter import (
    spill_oversized_tool_result,
)
from holmes.core.tools_utils.tool_executor import ToolExecutor
from holmes.core.otel_tracing import (
    ATTR_GEN_AI_REQUEST_MODEL,
    ATTR_GEN_AI_SYSTEM,
    ATTR_GEN_AI_USAGE_INPUT_TOKENS,
    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS,
    ATTR_GEN_AI_USAGE_TOTAL_TOKENS,
    DIM_GEN_AI_REQUEST_MODEL,
    DIM_GEN_AI_SYSTEM,
    DIM_GEN_AI_TOKEN_TYPE,
    DIM_TOOL_NAME,
)
from holmes.core.tracing import (
    HOLMES_LANGFUSE_ATTRIBUTES,
    DummySpan,
    TracingFactory,
)
from holmes.core.truncation.input_context_window_limiter import (
    CompactionInsufficientError,
    check_compaction_needed,
    compact_if_necessary,
)
from holmes.utils.approval_tokens import (
    APPROVAL_REJECTION_MESSAGE,
    ApprovalTokenError,
    mint_prefix_token,
    mint_token,
    verify_prefix_token,
    verify_token,
)
from holmes.utils.colors import AI_COLOR
from holmes.utils.stream import (
    StreamEvents,
    StreamMessage,
    add_token_count_to_metadata,
    build_stream_event_token_count,
)
from holmes.utils.tags import parse_messages_tags


class LLMInterruptedError(Exception):
    """Raised when the user interrupts an in-progress LLM call (e.g. via Escape key)."""

    pass


# Create a named logger for cost tracking
cost_logger = logging.getLogger("holmes.costs")


def _extract_text_from_content(content: Any) -> str:
    """Extract text from message content, handling both string and array formats.

    OpenAI/LiteLLM message content can be:
    - A plain string: "some text"
    - An array of content objects: [{"type": "text", "text": "some text", ...}]

    The array format is used by our cache_control feature (see llm.py add_cache_control_to_last_message)
    which converts string content to a single-item array. For tool messages, there's always
    only one text item containing the full tool output with tool_call_metadata at the start.

    Args:
        content: Message content (string or array)

    Returns:
        Extracted text as a string
    """
    if isinstance(content, str):
        return content

    if isinstance(content, list):
        # Tool messages have a single text item (created by format_tool_result_data,
        # possibly wrapped in array by cache_control). Return the first text item.
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                return item.get("text", "")

    return ""


def _merge_choices(response: Any) -> None:
    """Fold multi-choice responses (e.g. Responses API) into choices[0]."""
    choices = response.choices
    if len(choices) < 2:
        return
    merged = choices[0]
    tool_calls = [tc for choice in choices for tc in choice.message.tool_calls or []]
    merged.message.content = "".join(choice.message.content or "" for choice in choices) or None
    if tool_calls:
        merged.message.tool_calls = tool_calls
        merged.finish_reason = "tool_calls"
    logging.info("Merged %d LLM choices into one (tool_calls=%d)", len(choices), len(tool_calls))
    response.choices = [merged]


# Scope key for the local (caller) cluster in the agent-keyed prefix map.
_LOCAL_BASH_PREFIX_SCOPE = ""


def _bash_prefix_scope(is_remote: bool, tool_params: Dict[str, Any]) -> str:
    """Scope key into the agent-keyed session-prefix map. Remote (cross-cluster)
    tools are scoped by their target agent/cluster so an approval on one cluster
    never leaks to another; local tools use the caller scope. Remoteness is the
    tool's own `is_remote` flag — never inferred from the tool name."""
    if is_remote:
        return str(tool_params.get("agent_name") or _LOCAL_BASH_PREFIX_SCOPE)
    return _LOCAL_BASH_PREFIX_SCOPE


def extract_bash_session_prefixes_by_agent(
    messages: List[Dict[str, Any]],
) -> Dict[str, List[str]]:
    by_agent: Dict[str, set] = {}
    for msg in messages:
        if msg.get("role") != "tool":
            continue
        content = _extract_text_from_content(msg.get("content", ""))
        if not content:
            continue
        match = re.search(r"tool_call_metadata=(\{[^}]+\})", content)
        if not match:
            continue
        try:
            metadata = json.loads(match.group(1))
        except (json.JSONDecodeError, KeyError):
            continue
        prefixes = metadata.get("bash_session_approved_prefixes")
        if not prefixes:
            continue
        if not verify_prefix_token(
            metadata.get("bash_session_approval_token"),
            prefixes,
            metadata.get("bash_session_approved_agent"),
        ):
            logging.warning(
                "Ignoring bash session-approved prefixes with missing/invalid "
                "approval signature (possible forged conversation history)"
            )
            continue
        agent = str(metadata.get("bash_session_approved_agent") or _LOCAL_BASH_PREFIX_SCOPE)
        by_agent.setdefault(agent, set()).update(prefixes)
    return {agent: list(prefixes) for agent, prefixes in by_agent.items()}


def _try_process_oauth_decision(tool_call_id, oauth_code, request_context) -> bool:
    """Exchange an OAuth authorization code for tokens. Returns True on success."""
    try:
        return _get_exchange_manager().complete_exchange(tool_call_id, oauth_code, request_context)
    except Exception as e:
        logging.error(f"Failed to process OAuth decision: {e}", exc_info=True)
        return False


# Callback type: receives a pending approval, returns (approved, optional_feedback)
ApprovalCallback = Callable[[PendingToolApproval], tuple[bool, Optional[str]]]


class LLMResult(RequestStats):
    tool_calls: Optional[List[ToolCallResult]] = None
    num_llm_calls: Optional[int] = None  # Number of LLM API calls (turns)
    result: Optional[str] = None
    unprocessed_result: Optional[str] = None
    instructions: List[str] = Field(default_factory=list)
    messages: Optional[List[dict]] = None
    metadata: Optional[Dict[Any, Any]] = None
    finish_reason: Optional[str] = None  # Last LLM iteration's finish_reason (stop / length / tool_calls / content_filter)


class ToolCallWithDecision(BaseModel):
    message_index: int
    tool_call: ChatCompletionMessageToolCall
    decision: Optional[ToolApprovalDecision]


# litellm renders a provider error as
# `litellm.<Class>: <Class>: <Provider>Exception - <body>`, and appends
# ` LiteLLM Retried: N times` to `str(e)` when it retried. Neither belongs in
# what the user is asked to act on.
_LITELLM_PREFIX_RE = re.compile(
    r"^(?:litellm\.\w+:\s*)?(?:\w*Error:\s*)?(?:\w*Exception\s*-\s*)?"
)
_LITELLM_RETRY_SUFFIX_RE = re.compile(
    r"\s*LiteLLM Retried: \d+ times(?:, LiteLLM Max Retries: \d+)?\s*$"
)
# The statuses relay refuses with; see RelayRefusal.
REFUSAL_STATUS_CODES = tuple(RELAY_REFUSAL_ERROR_CODES)


_REFUSAL_FINISH_REASONS = ("content_filter", "refusal")


def _empty_answer_message(finish_reason: Optional[str]) -> str:
    if finish_reason in _REFUSAL_FINISH_REASONS:
        return (
            "The model declined to answer this request: its provider stopped the "
            f"response (finish_reason: {finish_reason}). Rephrase the request or "
            "use a different model."
        )
    return (
        "The model ended its turn without an answer "
        f"(finish_reason: {finish_reason or 'unknown'}). Try the request again."
    )


def _message_from_body(body: Any) -> Optional[str]:
    """The human sentence inside an error body, whichever shape it arrived in:
    FastAPI's `{"detail": ...}`, relay's `{"msg": ..., "error_code": ...}`, or
    OpenAI's `{"error": {"message": ...}}` (which litellm hands over already
    unwrapped to `{"message": ..., "type": ...}`)."""
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    if not isinstance(body, dict):
        return None
    candidates = (body.get(key) for key in ("detail", "msg", "message"))
    return next((c for c in candidates if isinstance(c, str) and c), None)


def _refusal_message(error: Exception) -> str:
    """The text the server put in the body of its refusal.

    The structured body is the source: litellm keeps it on the exception, or on
    the httpx response it wrapped. Only when neither carries one do we fall
    back to unwrapping litellm's own decoration of the message.
    """
    body = getattr(error, "body", None)
    if body is None:
        response = getattr(error, "response", None)
        if response is not None:
            try:
                body = response.json()
            except Exception:
                body = None

    message = _message_from_body(body)
    if message:
        return message

    text = getattr(error, "message", None) or str(error)
    text = _LITELLM_RETRY_SUFFIX_RE.sub("", text)
    return _LITELLM_PREFIX_RE.sub("", text).strip()


def _is_robusta_refusal(llm: LLM, error: Exception) -> bool:
    return (
        isinstance(error, APIError)
        and getattr(error, "status_code", None) in REFUSAL_STATUS_CODES
        and llm.is_robusta_model
    )


class ToolCallingLLM:
    llm: LLM

    def __init__(
        self,
        tool_executor: ToolExecutor,
        max_steps: int,
        llm: LLM,
        tool_results_dir: Optional[Path],
        tracer=None,
    ):
        self.tool_executor = tool_executor
        self.max_steps = max_steps
        self.tracer = tracer
        self.llm = llm
        self.tool_results_dir = tool_results_dir

    def with_executor(self, tool_executor: ToolExecutor) -> "ToolCallingLLM":
        """Return a shallow copy with a different ToolExecutor.

        Used to inject per-request frontend tools via a cloned executor
        without mutating the shared ToolCallingLLM instance.
        """
        clone = ToolCallingLLM(
            tool_executor=tool_executor,
            max_steps=self.max_steps,
            llm=self.llm,
            tool_results_dir=self.tool_results_dir,
            tracer=self.tracer,
        )
        return clone

    def reset_interaction_state(self) -> None:
        """
        For interactive loop. No transient per-interaction state is currently
        tracked, but this hook is kept for the interactive loop to call.
        """
        return None

    def _supports_vision(self) -> bool:
        """Check if vision/multimodal input is enabled.

        Always True unless explicitly disabled via HOLMES_DISABLE_VISION=true.
        """
        return not load_bool("HOLMES_DISABLE_VISION", False)

    def _has_bash_for_file_access(self) -> bool:
        """Check if bash toolset is available for reading saved tool result files."""
        for toolset in self.tool_executor.enabled_toolsets:
            if toolset.name == "bash":
                config = toolset.config
                if config:
                    return config.builtin_allowlist != "none"
                return False
        return False

    def _execute_tool_decisions(
        self,
        messages: List[Dict[str, Any]],
        tool_decisions: List[ToolApprovalDecision],
        request_context: Optional[Dict[str, Any]] = None,
        trace_span: Any = None,
    ) -> tuple[List[Dict[str, Any]], list[StreamMessage]]:
        """Execute approved tools and record rejections for denied ones.

        Called after the user (CLI callback or HTTP client) has decided on each
        pending tool call. Re-invokes approved tools with user_approved=True,
        and injects denial errors for rejected ones.

        Returns:
            Updated messages list with tool execution results and stream events.
        """
        if trace_span is None:
            trace_span = DummySpan()

        events: list[StreamMessage] = []
        if not tool_decisions:
            return messages, events

        # Create decision lookup
        decisions_by_tool_call_id = {
            decision.tool_call_id: decision for decision in tool_decisions
        }

        pending_tool_calls: list[ToolCallWithDecision] = []

        for i in reversed(range(len(messages))):
            msg = messages[i]
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                message_tool_calls = msg.get("tool_calls", [])
                for tool_call in message_tool_calls:
                    decision = decisions_by_tool_call_id.get(tool_call.get("id"), None)
                    if tool_call.get("pending_approval"):
                        try:
                            verify_token(
                                tool_call.get("approval_token"),
                                tool_call_id=tool_call.get("id", ""),
                                tool_name=tool_call.get("function", {}).get("name", ""),
                                args_json=tool_call.get("function", {}).get("arguments", ""),
                            )
                        except ApprovalTokenError as exc:
                            logging.warning(
                                "%s reason=%s tool_call_id=%s tool_name=%s",
                                APPROVAL_REJECTION_MESSAGE,
                                exc.reason,
                                tool_call.get("id"),
                                tool_call.get("function", {}).get("name"),
                            )
                            decision = ToolApprovalDecision(
                                tool_call_id=tool_call["id"],
                                approved=False,
                                verified=False,
                                feedback=APPROVAL_REJECTION_MESSAGE,
                            )
                        # Strip the one-shot fields so they don't ride future
                        # round-trips or get re-redeemed.
                        del tool_call["pending_approval"]
                        tool_call.pop("approval_token", None)
                        pending_tool_calls.append(
                            ToolCallWithDecision(
                                tool_call=ChatCompletionMessageToolCall(**tool_call),
                                decision=decision,
                                message_index=i,
                            )
                        )

        if not pending_tool_calls:
            error_message = f"Received {len(tool_decisions)} tool decisions but no pending approvals found in conversation history"
            logging.error(error_message)
            raise Exception(error_message)
        session_prefixes_by_agent = extract_bash_session_prefixes_by_agent(messages)

        for tool_call_with_decision in pending_tool_calls:
            tool_call = tool_call_with_decision.tool_call
            tool_decision = tool_call_with_decision.decision
            tool_result: Optional[ToolCallResult] = None
            if tool_decision and tool_decision.approved:
                # Process OAuth auth code exchange if this decision carries one
                oauth_code = parse_oauth_decision(tool_decision.decision)
                user_id = (request_context or {}).get("user_id")
                if oauth_code and user_id:
                    oauth_success = _try_process_oauth_decision(tool_call.id, oauth_code, request_context)
                    toolset = self.tool_executor._tool_to_toolset.get(tool_call.function.name) if oauth_success else None
                    if oauth_success and toolset:
                        self.tool_executor.oauth_connector.load_tools_for_user(user_id, toolset, request_context)
                    else:
                        tool_result = ToolCallResult(
                            tool_call_id=tool_call.id,
                            tool_name=tool_call.function.name,
                            description="",
                            result=StructuredToolResult(
                                status=StructuredToolResultStatus.ERROR,
                                error="OAuth authentication failed. Please try again.",
                            ),
                        )

                if not tool_result:
                    tool_result = self._invoke_llm_tool_call(
                        tool_to_call=tool_call,
                        previous_tool_calls=[],
                        trace_span=trace_span,
                        tool_number=None,
                        user_approved=True,
                        session_approved_prefixes_by_agent=session_prefixes_by_agent,
                        request_context=request_context,
                        enable_tool_approval=True,  # always True when processing decisions
                    )
            else:
                # Tool was rejected or no decision found
                if tool_decision and not tool_decision.verified:
                    error_text = tool_decision.feedback or "Tool execution was denied by the server."
                else:
                    feedback_text = (
                        f" User feedback: {tool_decision.feedback}"
                        if tool_decision and tool_decision.feedback
                        else ""
                    )
                    error_text = f"Tool execution was denied by the user.{feedback_text}"
                tool_result = ToolCallResult(
                    tool_call_id=tool_call.id,
                    tool_name=tool_call.function.name,
                    description=tool_call.function.name,
                    result=StructuredToolResult(
                        status=StructuredToolResultStatus.ERROR,
                        error=error_text,
                    ),
                )

            events.append(
                StreamMessage(
                    event=StreamEvents.TOOL_RESULT,
                    data=tool_result.to_client_dict(),
                )
            )

            # If user chose "Yes, and don't ask again", include prefixes in metadata
            extra_metadata = None
            if tool_decision and tool_decision.approved and tool_decision.save_prefixes:
                try:
                    decided_params = json.loads(tool_call.function.arguments or "{}")
                except (json.JSONDecodeError, TypeError):
                    decided_params = {}
                decided_tool = self.tool_executor.get_tool_by_name(
                    tool_call.function.name,
                    user_id=(request_context or {}).get("user_id"),
                )
                approved_agent = _bash_prefix_scope(
                    bool(getattr(decided_tool, "is_remote", False)), decided_params
                )
                authenticated_prefixes = decided_params.get("suggested_prefixes") or []
                saved_prefixes = [
                    p for p in tool_decision.save_prefixes if p in authenticated_prefixes
                ]
                dropped_prefixes = [
                    p
                    for p in tool_decision.save_prefixes
                    if p not in authenticated_prefixes
                ]
                if dropped_prefixes:
                    logging.warning(
                        "Refusing to persist bash prefixes absent from the approved "
                        "command's suggested_prefixes (possible inflated "
                        "save_prefixes): %s",
                        dropped_prefixes,
                    )
                if saved_prefixes:
                    logging.info(
                        "Saving bash session prefixes for future commands on scope '%s': %s",
                        approved_agent or "local",
                        saved_prefixes,
                    )
                    extra_metadata = {
                        "bash_session_approved_prefixes": saved_prefixes,
                        "bash_session_approved_agent": approved_agent,
                        "bash_session_approval_token": mint_prefix_token(
                            saved_prefixes, approved_agent
                        ),
                    }

            tool_call_message = tool_result.to_llm_message(
                extra_metadata=extra_metadata,
                supports_vision=self._supports_vision(),
            )

            # It is expected that the tool call result directly follows the tool call request from the LLM
            # The API call may contain a user ask which is appended to the messages so we can't just append
            # tool call results; they need to be inserted right after the llm's message requesting tool calls
            messages.insert(
                tool_call_with_decision.message_index + 1, tool_call_message
            )

        return messages, events

    def _resolve_orphaned_tool_calls(
        self, messages: List[Dict[str, Any]]
    ) -> tuple[List[Dict[str, Any]], list[StreamMessage]]:
        """Inject denial tool results for assistant tool_calls that have no result.

        A tool call is "orphaned" when the assistant requested it but the
        conversation never recorded a matching tool result. This happens when a
        user abandons a pending tool approval — closing the approval modal or
        asking a new follow-up question instead of approving/denying. Without a
        matching tool result, the next LLM call fails because providers
        (Anthropic/Bedrock) require every tool_use block to be immediately
        followed by a tool_result block.

        We treat any such abandoned call as denied so the conversation can
        continue with the user's new request.
        """
        resolved_ids = {
            msg.get("tool_call_id")
            for msg in messages
            if msg.get("role") == "tool" and msg.get("tool_call_id")
        }

        events: list[StreamMessage] = []
        # Walk from the end so insertions don't shift indices we haven't visited.
        for i in reversed(range(len(messages))):
            msg = messages[i]
            if msg.get("role") != "assistant" or not msg.get("tool_calls"):
                continue
            insert_offset = 1
            for tool_call in msg.get("tool_calls", []):
                tool_call_id = tool_call.get("id")
                if not tool_call_id or tool_call_id in resolved_ids:
                    continue
                # Drop any stale pending_approval flag so it isn't re-emitted,
                # and the matching token so it can't ride future LLM round-trips.
                tool_call.pop("pending_approval", None)
                tool_call.pop("approval_token", None)
                function = tool_call.get("function") or {}
                tool_name = function.get("name") or "unknown"
                tool_result = ToolCallResult(
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    description=tool_name,
                    result=StructuredToolResult(
                        status=StructuredToolResultStatus.ERROR,
                        error="Tool execution was cancelled because the user "
                        "submitted a new request before approving it.",
                    ),
                )
                messages.insert(
                    i + insert_offset,
                    tool_result.to_llm_message(
                        supports_vision=self._supports_vision()
                    ),
                )
                resolved_ids.add(tool_call_id)
                insert_offset += 1
                events.append(
                    StreamMessage(
                        event=StreamEvents.TOOL_RESULT,
                        data=tool_result.to_client_dict(),
                    )
                )

        return messages, events

    @staticmethod
    def _process_frontend_tool_results(
        messages: List[Dict[str, Any]],
        frontend_tool_results: List[FrontendToolResult],
    ) -> tuple[List[Dict[str, Any]], list[StreamMessage]]:
        """Inject frontend tool results into the conversation history.

        Called when the client sends results for tools it executed locally.
        Finds the pending frontend tool calls in messages, clears their
        pending flag, and inserts tool result messages.

        Returns:
            Updated messages list and stream events for each result.
        """
        events: list[StreamMessage] = []
        if not frontend_tool_results:
            return messages, events

        results_by_id = {r.tool_call_id: r for r in frontend_tool_results}
        matched_ids: set[str] = set()

        # Find pending frontend tool calls in messages (reverse to insert correctly)
        for i in reversed(range(len(messages))):
            msg = messages[i]
            if msg.get("role") == "assistant" and msg.get("tool_calls"):
                for tool_call in msg.get("tool_calls", []):
                    if not tool_call.get("pending_frontend"):
                        continue

                    tool_call_id = tool_call.get("id")
                    result = results_by_id.get(tool_call_id)
                    if tool_call_id:
                        matched_ids.add(tool_call_id)
                    if not result:
                        logging.warning(
                            f"No frontend result for pending tool call {tool_call.get('id')}"
                        )
                        # Insert an error so the LLM knows
                        tool_result_msg = {
                            "tool_call_id": tool_call["id"],
                            "role": "tool",
                            "name": tool_call.get("function", {}).get("name", "unknown"),
                            "content": "Error: frontend did not return a result for this tool call.",
                        }
                    else:
                        tool_result_msg = {
                            "tool_call_id": result.tool_call_id,
                            "role": "tool",
                            "name": result.tool_name,
                            "content": result.result,
                        }

                    # Clean up the pending flag
                    del tool_call["pending_frontend"]

                    # Insert result right after the assistant message
                    messages.insert(i + 1, tool_result_msg)

                    tool_result = ToolCallResult(
                        tool_call_id=tool_call["id"],
                        tool_name=tool_call.get("function", {}).get("name", "unknown"),
                        description=f"Frontend tool: {tool_call.get('function', {}).get('name', 'unknown')}",
                        result=StructuredToolResult(
                            status=StructuredToolResultStatus.SUCCESS if result else StructuredToolResultStatus.ERROR,
                            data=result.result if result else None,
                            error="Frontend did not return a result" if not result else None,
                        ),
                    )
                    events.append(
                        StreamMessage(
                            event=StreamEvents.TOOL_RESULT,
                            data=tool_result.to_client_dict(),
                        )
                    )

        # Warn about results that didn't match any pending frontend tool call
        unmatched = set(results_by_id.keys()) - matched_ids
        if unmatched:
            logging.warning(
                f"Frontend tool results provided for unknown tool_call_ids (ignored): {unmatched}"
            )

        return messages, events

    def _get_tools(self) -> list:
        """Get the tools list in OpenAI format.

        If a user_id is available (from request_context), per-user OAuth tools
        replace _connect placeholders for authenticated users.
        """
        user_id = (self._request_context or {}).get("user_id") if hasattr(self, "_request_context") else None
        return self.tool_executor.get_all_tools_openai_format(
            user_id=user_id,
        )

    @sentry_sdk.trace
    def call(  # type: ignore
        self,
        messages: List[Dict[str, str]],
        response_format: Optional[Union[dict, Type[BaseModel]]] = None,
        trace_span=DummySpan(),
        tool_number_offset: int = 0,
        request_context: Optional[Dict[str, Any]] = None,
        cancel_event: Optional[threading.Event] = None,
        approval_callback: Optional[ApprovalCallback] = None,
    ) -> LLMResult:
        """Synchronous wrapper around call_stream(). Drains the generator
        and reconstructs an LLMResult."""

        all_tool_calls: list[dict] = []
        tool_decisions: Optional[List[ToolApprovalDecision]] = None
        total_num_llm_calls = 0
        accumulated_stats = RequestStats()

        while True:
            stream = self.call_stream(
                msgs=messages,
                response_format=response_format,
                enable_tool_approval=approval_callback is not None,
                tool_decisions=tool_decisions,
                trace_span=trace_span,
                cancel_event=cancel_event,
                tool_number_offset=tool_number_offset,
                request_context=request_context,
                iteration_offset=total_num_llm_calls,
                prior_usage=accumulated_stats,
            )

            tool_decisions = None
            terminal_data = None
            terminal_event = None
            start_tool_count = 0
            saw_tool_results = False

            for event in stream:
                # Log blank line when a tool batch ends (transition away from TOOL_RESULT)
                if saw_tool_results and event.event != StreamEvents.TOOL_RESULT:
                    display_logger.info("")
                    saw_tool_results = False

                if event.event == StreamEvents.START_TOOL:
                    start_tool_count += 1
                elif event.event == StreamEvents.TOOL_RESULT:
                    tool_number_offset += 1
                    saw_tool_results = True
                    all_tool_calls.append(event.data)
                    if start_tool_count > 0:
                        display_logger.info(
                            f"The AI requested [bold]{start_tool_count}[/bold] tool call(s)."
                        )
                        start_tool_count = 0
                elif event.event == StreamEvents.AI_MESSAGE:
                    reasoning = event.data.get("reasoning")
                    content = event.data.get("content")
                    if reasoning:
                        display_logger.info(
                            f"[italic dim]AI reasoning:\n\n{reasoning}[/italic dim]\n"
                        )
                    if content and content.strip():
                        display_logger.info(
                            f"[bold {AI_COLOR}]AI:[/bold {AI_COLOR}] {content}"
                        )
                elif event.event in (
                    StreamEvents.ANSWER_END,
                    StreamEvents.APPROVAL_REQUIRED,
                ):
                    terminal_data = event.data
                    terminal_event = event.event
                    break

            if not terminal_data:
                raise Exception("Stream ended without ANSWER_END or APPROVAL_REQUIRED")

            # call_stream returns the absolute iteration count (including offset),
            # so we assign rather than accumulate to avoid double-counting.
            total_num_llm_calls = terminal_data.get("num_llm_calls", 0)
            accumulated_stats += RequestStats(**terminal_data.get("costs", {}))

            if terminal_event == StreamEvents.APPROVAL_REQUIRED:
                # Check if there are frontend tool calls — can't execute in sync mode
                pending_frontend = terminal_data.get("pending_frontend_tool_calls", [])
                if pending_frontend:
                    logging.warning(
                        "Frontend tool calls requested but no frontend available in sync mode. "
                        f"Pending: {[fc['tool_name'] for fc in pending_frontend]}"
                    )
                    return LLMResult(
                        result="Investigation paused: the AI requested frontend-defined tools that cannot be executed in sync mode.",
                        tool_calls=all_tool_calls,  # type: ignore
                        num_llm_calls=total_num_llm_calls,
                        messages=terminal_data.get("messages"),
                        metadata=terminal_data.get("metadata"),
                        finish_reason=(terminal_data.get("metadata") or {}).get("finish_reason"),
                        **accumulated_stats.model_dump(),
                    )

                # Only approval pauses — prompt via callback and continue
                messages = terminal_data["messages"]
                tool_decisions = self._prompt_for_approval_decisions(
                    terminal_data["pending_approvals"],
                    approval_callback,
                )
                continue

            # ANSWER_END — deduplicate tool calls keeping last per ID
            deduped: dict[str, dict] = {}
            for tc in all_tool_calls:
                deduped[tc.get("tool_call_id", id(tc))] = tc
            content = terminal_data["content"]
            if isinstance(content, list):
                content = "".join(
                    block.get("text", "")
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
            return LLMResult(
                result=content,
                tool_calls=list(deduped.values()),
                num_llm_calls=total_num_llm_calls,
                messages=terminal_data["messages"],
                metadata=terminal_data.get("metadata"),
                finish_reason=(terminal_data.get("metadata") or {}).get("finish_reason"),
                **accumulated_stats.model_dump(),
            )

    def _prompt_for_approval_decisions(
        self,
        pending_approvals: List[dict],
        approval_callback: Optional[ApprovalCallback] = None,
    ) -> List[ToolApprovalDecision]:
        """Prompt the user for approval decisions on each pending tool call.

        For CLI: the approval_callback shows an interactive menu per tool.
        When a user approves one tool with "save prefix", a subsequent tool
        in the same batch with the same prefix is auto-approved (re-check).
        """
        decisions: List[ToolApprovalDecision] = []
        for approval_dict in pending_approvals:
            approval = PendingToolApproval(**approval_dict)

            # Re-check: a previous approval in this batch may have saved
            # the prefix to disk, making this tool no longer need approval.
            if self._is_tool_call_already_approved(approval.tool_name, approval.params):
                logging.debug(f"Approval no longer needed for {approval.tool_name}")
                decisions.append(
                    ToolApprovalDecision(
                        tool_call_id=approval.tool_call_id,
                        approved=True,
                    )
                )
                continue

            if not approval_callback:
                decisions.append(
                    ToolApprovalDecision(
                        tool_call_id=approval.tool_call_id,
                        approved=False,
                    )
                )
                continue

            approved, feedback = approval_callback(approval)
            decisions.append(
                ToolApprovalDecision(
                    tool_call_id=approval.tool_call_id,
                    approved=approved,
                    feedback=feedback if not approved else None,
                )
            )

        return decisions

    def _directly_invoke_tool_call(
        self,
        tool_name: str,
        tool_params: dict,
        user_approved: bool,
        tool_call_id: str,
        tool_number: Optional[int] = None,
        session_approved_prefixes: Optional[List[str]] = None,
        request_context: Optional[Dict[str, Any]] = None,
    ) -> StructuredToolResult:
        # Ensure the toolset is initialized (lazy initialization on first use)
        init_error = self.tool_executor.ensure_toolset_initialized(tool_name)
        if isinstance(init_error, str):
            return StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error=init_error,
                params=tool_params,
            )

        user_id = (request_context or {}).get("user_id")
        tool = self.tool_executor.get_tool_by_name(tool_name, user_id=user_id)
        if not tool:
            logging.warning(
                f"Skipping tool execution for {tool_name}: args: {tool_params}"
            )
            return StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error=f"Failed to find tool {tool_name}",
                params=tool_params,
            )

        try:
            invoke_context = ToolInvokeContext(
                tool_number=tool_number,
                user_approved=user_approved,
                llm=self.llm,
                max_token_count=self.llm.get_max_token_count_for_single_tool(),
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                session_approved_prefixes=session_approved_prefixes or [],
                request_context=request_context,
            )
            tool_response = tool.invoke(tool_params, context=invoke_context)

            # Store OAuth tools discovered by a _connect placeholder
            if tool_response.oauth_tools:
                effective_user = _get_token_manager().require_user_id(request_context)
                toolset_name = self.tool_executor.get_toolset_name(tool_name, user_id=user_id)
                if toolset_name:
                    self.tool_executor.oauth_connector.store_user_tools(effective_user, toolset_name, tool_response.oauth_tools)

        except Exception as e:
            logging.error(
                f"Tool call to {tool_name} failed with an Exception", exc_info=True
            )
            tool_response = StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error=f"Tool call failed: {e}",
                params=tool_params,
            )
        return tool_response

    @staticmethod
    def _log_tool_call_result(
        tool_span,
        tool_call_result: ToolCallResult,
        approval_possible=True,
        original_token_count=None,
        image_count=0,
    ):
        tool_span.set_attributes(name=tool_call_result.tool_name)
        status = tool_call_result.result.status

        is_oauth = OAUTH_METADATA_PARAM in (tool_call_result.result.params or {})
        if (
            status == StructuredToolResultStatus.APPROVAL_REQUIRED
            and not approval_possible
            and not is_oauth
        ):
            status = StructuredToolResultStatus.ERROR

        if status == StructuredToolResultStatus.ERROR:
            error = (
                tool_call_result.result.error
                if tool_call_result.result.error
                else "Unspecified error"
            )
        else:
            error = None

        # Include images in output if present (before spill clears them)
        images = tool_call_result.result.images
        if images:
            output = {
                "data": tool_call_result.result.data,
                "images": [
                    {
                        "mimeType": img.get("mimeType", ""),
                        "data_length": len(img.get("data", "")),
                    }
                    for img in images
                ],
            }
        else:
            output = tool_call_result.result.data

        metadata = {
            "status": status,
            "description": tool_call_result.description,
            "return_code": tool_call_result.result.return_code,
            "error": tool_call_result.result.error,
            "original_token_count": original_token_count,
        }
        if image_count > 0:
            metadata["image_count"] = image_count

        tool_span.log(
            input=tool_call_result.result.params,
            output=output,
            error=error,
            metadata=metadata,
        )

    def _invoke_llm_tool_call(
        self,
        tool_to_call: ChatCompletionMessageToolCall,
        previous_tool_calls: list[dict],
        trace_span=None,
        tool_number=None,
        user_approved: bool = False,
        session_approved_prefixes_by_agent: Optional[Dict[str, List[str]]] = None,
        request_context: Optional[Dict[str, Any]] = None,
        enable_tool_approval: bool = False,
    ) -> ToolCallResult:
        if trace_span is None:
            trace_span = DummySpan()
        # Extract tool name early for span naming
        tool_name_for_span = getattr(getattr(tool_to_call, "function", None), "name", "unknown_tool")
        _tool_start = time.time()
        with trace_span.start_span(name=f"holmesgpt.tool.{tool_name_for_span}", type="tool") as tool_span:
            # ChatCompletionMessageToolCall is a union of FunctionToolCall (has 'function')
            # and CustomToolCall (has 'custom'). We only support function tool calls.
            if not hasattr(tool_to_call, "function"):
                logging.error(f"Unsupported custom tool call: {tool_to_call}")
                tool_call_result = ToolCallResult(
                    tool_call_id=tool_to_call.id,
                    tool_name="Unknown_Custom_Tool",
                    description="NA",
                    result=StructuredToolResult(
                        status=StructuredToolResultStatus.ERROR,
                        error="Custom tool calls are not supported",
                        params=None,
                    ),
                )
                ToolCallingLLM._log_tool_call_result(
                    tool_span, tool_call_result, enable_tool_approval
                )
                return tool_call_result

            tool_name = tool_to_call.function.name
            tool_arguments = tool_to_call.function.arguments
            tool_id = tool_to_call.id

            tool_params = {}
            try:
                tool_params = json.loads(tool_arguments)
            except Exception:
                logging.warning(
                    f"Failed to parse arguments for tool: {tool_name}. args: {tool_arguments}"
                )

            user_id = (request_context or {}).get("user_id")
            tool = self.tool_executor.get_tool_by_name(tool_name, user_id=user_id)

            tool_response = None
            if not user_approved:
                tool_response = prevent_overly_repeated_tool_call(
                    tool_name=tool_name,
                    tool_params=tool_params,
                    tool_calls=previous_tool_calls,
                )

            scope = _bash_prefix_scope(
                bool(getattr(tool, "is_remote", False)), tool_params
            )
            session_approved_prefixes = (session_approved_prefixes_by_agent or {}).get(
                scope, []
            )

            if not tool_response:
                tool_response = self._directly_invoke_tool_call(
                    tool_name=tool_name,
                    tool_params=tool_params,
                    user_approved=user_approved,
                    tool_number=tool_number,
                    tool_call_id=tool_id,
                    session_approved_prefixes=session_approved_prefixes,
                    request_context=request_context,
                )

            toolset_name = self.tool_executor.get_toolset_name(tool_name, user_id=user_id)
            tool_call_result = ToolCallResult(
                tool_call_id=tool_id,
                tool_name=tool_name,
                description=str(tool.get_parameterized_one_liner(tool_params))
                if tool
                else "",
                result=tool_response,
                toolset_name=toolset_name if isinstance(toolset_name, str) else None,
            )

            # Save image count before spill_oversized_tool_result clears them
            image_count = (
                len(tool_call_result.result.images)
                if tool_call_result.result.images
                else 0
            )

            # See docs/reference/context-management.md for how this fits with compaction
            original_token_count = spill_oversized_tool_result(
                tool_call_result=tool_call_result,
                llm=self.llm,
                tool_results_dir=self.tool_results_dir
                if self.tool_results_dir and self._has_bash_for_file_access()
                else None,
            )

            # Record OTel tool span attributes
            tool_span.log(metadata={
                "holmesgpt.tool.name": tool_call_result.tool_name,
                "holmesgpt.tool.status": tool_call_result.result.status.value if tool_call_result.result.status else "unknown",
            })

            # Record OTel tool call metrics
            otel_metrics = TracingFactory.get_metrics()
            if otel_metrics:
                tool_attrs = {DIM_TOOL_NAME: tool_call_result.tool_name}
                otel_metrics.tool_call_count.add(1, tool_attrs)
                otel_metrics.tool_call_duration.record(time.time() - _tool_start, tool_attrs)
                if tool_call_result.result.status == StructuredToolResultStatus.ERROR:
                    otel_metrics.tool_call_errors.add(1, tool_attrs)

            ToolCallingLLM._log_tool_call_result(
                tool_span,
                tool_call_result,
                enable_tool_approval,
                original_token_count,
                image_count,
            )
            return tool_call_result

    def _is_tool_call_already_approved(
        self,
        tool_name: str,
        params: dict,
        session_approved_prefixes: Optional[List[str]] = None,
    ) -> bool:
        """Check whether a tool call would pass approval without user interaction.

        Checks both static allow lists (config + CLI-saved prefixes) and
        optionally session-approved prefixes from the conversation history.
        """
        tool = self.tool_executor.get_tool_by_name(tool_name)
        if not tool:
            return False
        context = ToolInvokeContext(
            llm=self.llm,
            max_token_count=self.llm.get_max_token_count_for_single_tool(),
            tool_name=tool_name,
            tool_call_id="",
            session_approved_prefixes=session_approved_prefixes or [],
        )
        approval = tool.requires_approval(params, context)
        return not approval or not approval.needs_approval

    def _emit_token_count(
        self,
        messages: list[dict],
        tools: Optional[list],
        full_response: Any,
        limit_result: Any,
        metadata: Dict[Any, Any],
        stats: RequestStats,
    ) -> StreamMessage:
        """Build a TOKEN_COUNT event with current token usage and costs."""
        tokens = self.llm.count_tokens(messages=messages, tools=tools)
        add_token_count_to_metadata(
            tokens=tokens,
            full_llm_response=full_response,
            max_context_size=limit_result.max_context_size,
            maximum_output_token=limit_result.maximum_output_token,
            metadata=metadata,
        )
        metadata["costs"] = stats.model_dump()
        return build_stream_event_token_count(metadata=metadata)

    def call_stream(
        self,
        response_format: Optional[Union[dict, Type[BaseModel]]] = None,
        msgs: Optional[list[dict]] = None,
        enable_tool_approval: bool = False,
        tool_decisions: List[ToolApprovalDecision] | None = None,
        frontend_tool_results: Optional[List[FrontendToolResult]] = None,
        request_context: Optional[Dict[str, Any]] = None,
        trace_span: Any = None,
        cancel_event: Optional[threading.Event] = None,
        tool_number_offset: int = 0,
        iteration_offset: int = 0,
        prior_usage: Optional[RequestStats] = None,
    ):
        """
        This function DOES NOT call llm.completion(stream=true).
        This function streams holmes one iteration at a time instead of waiting for all iterations to complete.

        Frontend tools: Frontend tools are registered as FrontendPauseTool instances
        in the ToolExecutor (via clone_with_extra_tools). When the LLM calls one,
        it returns FRONTEND_PAUSE status. call_stream handles this by pausing the
        stream with an APPROVAL_REQUIRED event containing pending_frontend_tool_calls.
        The client executes the tool and resumes by sending frontend_tool_results.
        """
        stats = RequestStats()
        try:
            yield from self._call_stream(
                stats,
                response_format=response_format,
                msgs=msgs,
                enable_tool_approval=enable_tool_approval,
                tool_decisions=tool_decisions,
                frontend_tool_results=frontend_tool_results,
                request_context=request_context,
                trace_span=trace_span,
                cancel_event=cancel_event,
                tool_number_offset=tool_number_offset,
                iteration_offset=iteration_offset,
            )
        except Exception as e:
            # `stats` dies with the raise and the usage recorder only sees the
            # error, so the request's usage so far (including earlier approval
            # rounds, `prior_usage`) travels on it.
            total = prior_usage.model_copy() if prior_usage else RequestStats()
            total += stats
            total += failure_usage(e)
            attach_request_usage(e, total)
            raise

    def _call_stream(
        self,
        stats: RequestStats,
        response_format: Optional[Union[dict, Type[BaseModel]]] = None,
        msgs: Optional[list[dict]] = None,
        enable_tool_approval: bool = False,
        tool_decisions: List[ToolApprovalDecision] | None = None,
        frontend_tool_results: Optional[List[FrontendToolResult]] = None,
        request_context: Optional[Dict[str, Any]] = None,
        trace_span: Any = None,
        cancel_event: Optional[threading.Event] = None,
        tool_number_offset: int = 0,
        iteration_offset: int = 0,
    ):
        if trace_span is None:
            trace_span = DummySpan()

        self._request_context = request_context
        all_tool_calls: list[dict] = []

        # Process tool decisions if provided (approval resume)
        if msgs and tool_decisions:
            logging.info(f"Processing {len(tool_decisions)} tool decisions")
            msgs, events = self._execute_tool_decisions(
                msgs, tool_decisions, request_context, trace_span=trace_span
            )
            for ev in events:
                yield ev
                # Collect tool results from approval re-invocations
                if ev.event == StreamEvents.TOOL_RESULT:
                    all_tool_calls.append(ev.data)

        # Process frontend tool results if provided (frontend tool resume)
        if msgs and frontend_tool_results:
            logging.info(f"Processing {len(frontend_tool_results)} frontend tool results")
            msgs, events = self._process_frontend_tool_results(msgs, frontend_tool_results)
            for ev in events:
                yield ev
                if ev.event == StreamEvents.TOOL_RESULT:
                    all_tool_calls.append(ev.data)

        # Deny any tool calls the user abandoned (e.g. closed the approval modal
        # or asked a new question without deciding). Otherwise the LLM call fails
        # because every tool_use block must be followed by a tool_result block.
        if msgs:
            msgs, events = self._resolve_orphaned_tool_calls(msgs)
            for ev in events:
                yield ev
                if ev.event == StreamEvents.TOOL_RESULT:
                    all_tool_calls.append(ev.data)

        messages: list[dict] = list(msgs) if msgs else []
        tool_calls: list[dict] = []
        guarded_tool_call_ids: set[str] = set()
        tools: Optional[list] = self._get_tools()
        max_steps = self.max_steps
        metadata: Dict[Any, Any] = {}
        if iteration_offset < 0:
            raise ValueError("iteration_offset must be non-negative")
        i = iteration_offset

        while i < max_steps:
            if cancel_event and cancel_event.is_set():
                raise LLMInterruptedError()

            i += 1
            logging.debug(f"running iteration {i}")

            tools = None if i == max_steps else tools
            tool_choice = "auto" if tools else None

            compaction_start_event = check_compaction_needed(self.llm, messages, tools)
            if compaction_start_event:
                yield compaction_start_event

            try:
                with rate_limit_retry_scope(cancel_event=cancel_event):
                    limit_result = compact_if_necessary(
                        llm=self.llm, messages=messages, tools=tools
                    )
            except CompactionInsufficientError as e:
                yield from e.events
                raise
            except LLMRetryCancelled as e:
                raise LLMInterruptedError() from e

            yield from limit_result.events
            messages = limit_result.messages
            metadata = metadata | limit_result.metadata

            # After compaction, emit a fresh token count so clients can update
            if limit_result.conversation_history_compacted:
                yield build_stream_event_token_count(
                    metadata={
                        "tokens": limit_result.tokens.model_dump(),
                        "max_tokens": limit_result.max_context_size,
                        "max_output_tokens": limit_result.maximum_output_token,
                    }
                )

            # Accumulate compaction costs
            compaction = limit_result.compaction_usage
            if compaction and compaction.total_tokens > 0:
                compaction.num_compactions = 1
                cost_logger.debug(
                    f"Compaction cost (streaming): ${compaction.total_cost:.6f} | "
                    f"Tokens: {compaction.prompt_tokens} prompt + {compaction.completion_tokens} completion = {compaction.total_tokens} total"
                )
            if compaction:
                # Also a failed compaction, which can still have backed off.
                stats += compaction

            if (
                limit_result.conversation_history_compacted
                and RESET_REPEATED_TOOL_CALL_CHECK_AFTER_COMPACTION
            ):
                # Outputs that overflowed the history would overflow it again if
                # fetched again, compacting in a loop until max_steps (ROB-1519).
                # Keep those calls, and the ones kept by earlier compactions, so
                # repeating one is refused and the agent narrows its query; every
                # other call may run again as before.
                guarded_tool_call_ids.update(limit_result.compaction_overflowing_tool_call_ids)
                tool_calls = [call for call in tool_calls if call.get("tool_call_id") in guarded_tool_call_ids]

            logging.debug(f"sending messages={messages}\n\ntools={tools}")

            # Create a child gen_ai.chat span for each LLM call iteration.
            # The span is activated in context so httpx calls during completion()
            # (e.g. LiteLLM HTTP calls) become children of this gen_ai.chat span.
            with trace_span.start_span(name="gen_ai.chat") as llm_span:
              try:
                _llm_call_start = time.time()
                with rate_limit_retry_scope(cancel_event=cancel_event):
                    full_response = self.llm.completion(
                        messages=parse_messages_tags(messages),  # type: ignore
                        tools=tools,
                        tool_choice=tool_choice,
                        response_format=response_format,
                        temperature=TEMPERATURE,
                        stream=False,
                        drop_params=True,
                    )
                _merge_choices(full_response)

                # Accumulate cost information for this iteration
                response_stats = RequestStats.from_response(full_response)
                if response_stats.total_tokens > 0:
                    cost_logger.debug(
                        f"LLM iteration cost: ${response_stats.total_cost:.6f} | "
                        f"Tokens: {response_stats.prompt_tokens} prompt + {response_stats.completion_tokens} completion = {response_stats.total_tokens} total"
                    )
                elif response_stats.total_cost > 0:
                    cost_logger.debug(
                        f"LLM iteration cost: ${response_stats.total_cost:.6f} | Token usage not available"
                    )
                if LOG_LLM_USAGE_RESPONSE:
                    usage = getattr(full_response, "usage", None)
                    if usage:
                        logging.info(f"LLM usage response:\n{usage}\n")
                stats += response_stats

                # Record OTel LLM metrics
                otel_metrics = TracingFactory.get_metrics()
                if otel_metrics:
                    model_attrs = {DIM_GEN_AI_REQUEST_MODEL: self.llm.model, DIM_GEN_AI_SYSTEM: "litellm"}
                    if response_stats.prompt_tokens > 0:
                        otel_metrics.token_usage.add(response_stats.prompt_tokens, {**model_attrs, DIM_GEN_AI_TOKEN_TYPE: "input"})
                    if response_stats.completion_tokens > 0:
                        otel_metrics.token_usage.add(response_stats.completion_tokens, {**model_attrs, DIM_GEN_AI_TOKEN_TYPE: "output"})
                    llm_duration = time.time() - _llm_call_start
                    otel_metrics.llm_call_duration.record(llm_duration, model_attrs)

                # Log GenAI semantic convention attributes on the LLM child span
                llm_span.log(metadata={
                    ATTR_GEN_AI_SYSTEM: "litellm",
                    ATTR_GEN_AI_REQUEST_MODEL: self.llm.model,
                    ATTR_GEN_AI_USAGE_INPUT_TOKENS: stats.prompt_tokens,
                    ATTR_GEN_AI_USAGE_OUTPUT_TOKENS: stats.completion_tokens,
                    ATTR_GEN_AI_USAGE_TOTAL_TOKENS: stats.total_tokens,
                    "holmesgpt.iteration": i,
                })

                # Log prompt (input) + response content/reasoning/tool_calls (output).
                # Only needed when Langfuse enrichment is on. Must stay in the `with` block.
                if HOLMES_LANGFUSE_ATTRIBUTES:
                    _resp_msg = full_response.choices[0].message  # type: ignore
                    _raw_tool_calls = getattr(_resp_msg, "tool_calls", None) or []
                    _tool_calls_out = []
                    for _tc in _raw_tool_calls:
                        _dump = getattr(_tc, "model_dump", None)
                        _tool_calls_out.append(_dump() if callable(_dump) else str(_tc))
                    llm_span.log(
                        input=messages,
                        output={
                            "content": getattr(_resp_msg, "content", None),
                            "reasoning": getattr(_resp_msg, "reasoning_content", None),
                            "tool_calls": _tool_calls_out,
                        },
                    )

              # One clause, because the checks are ordered rather than typed:
              # litellm maps a refusal by the body's error *type*, so a 401
              # whose body says `invalid_request_error` arrives as a
              # BadRequestError carrying status 401. The refusal is therefore
              # recognised by status before anything keyed on the class runs;
              # the Azure case below is a 400, so it can never be taken first.
              except Exception as e:
                if isinstance(e, LLMRetryCancelled):
                    raise LLMInterruptedError() from e
                if _is_robusta_refusal(self.llm, e):
                    # _is_robusta_refusal already established the status is one
                    # of REFUSAL_STATUS_CODES.
                    status_code = e.status_code  # type: ignore[attr-defined]
                    logging.warning(
                        f"Relay refused the call on model={self.llm.model} "
                        f"(status {status_code}): {e}"
                    )
                    raise RelayRefusal(_refusal_message(e), status_code) from e

                # a known error that occurs with Azure, replaced with something
                # more obvious to the user
                if isinstance(e, BadRequestError):
                    if (
                        "Unrecognized request arguments supplied: tool_choice, tools"
                        in str(e)
                    ):
                        raise Exception(
                            "The Azure model you chose is not supported. Model version 1106 and higher required."
                        ) from e
                    logging.error(
                        f"LLM BadRequestError on model={self.llm.model} (streaming iteration {i}): {e}",
                        exc_info=True,
                    )
                    raise

                logging.error(
                    f"LLM call failed on model={self.llm.model} (streaming iteration {i}): "
                    f"{type(e).__name__}: {e}",
                    exc_info=True,
                )
                raise

            if cancel_event and cancel_event.is_set():
                raise LLMInterruptedError()

            response_message = full_response.choices[0].message  # type: ignore

            messages.append(
                response_message.model_dump(
                    exclude_defaults=True, exclude_unset=True, exclude_none=True
                )
            )

            yield self._emit_token_count(
                messages, tools, full_response, limit_result, metadata, stats
            )

            tools_to_call = getattr(response_message, "tool_calls", None)
            if not tools_to_call:
                # Capture the final iteration's finish_reason for usage tracking
                # (HolmesUsageEvents.finish_reason). Earlier iterations always end
                # with 'tool_calls'; this last one tells us why the loop terminated
                # (stop / length / content_filter / etc.). Skip if the value isn't
                # a real string (e.g. MagicMock in tests), so pydantic validation
                # of LLMResult below doesn't blow up.
                try:
                    fr = full_response.choices[0].finish_reason  # type: ignore
                    if isinstance(fr, str):
                        metadata["finish_reason"] = fr
                except (AttributeError, IndexError, TypeError):
                    pass
                content = response_message.content
                if not content or (isinstance(content, str) and not content.strip()):
                    content = _empty_answer_message(metadata.get("finish_reason"))
                    logging.warning(
                        f"model={self.llm.model} ended the turn with no answer "
                        f"(finish_reason={metadata.get('finish_reason')})"
                    )
                    # Follow-up turns see the answer the user was shown.
                    messages[-1]["content"] = content
                # Final answer as the trace root output (prompt set as root input by caller).
                trace_span.log(output=content)
                yield StreamMessage(
                    event=StreamEvents.ANSWER_END,
                    data={
                        "content": content,
                        "messages": messages,
                        "metadata": metadata,
                        "tool_calls": all_tool_calls,
                        "num_llm_calls": i,
                        "costs": stats.model_dump(),
                    },
                )
                return

            reasoning = getattr(response_message, "reasoning_content", None)
            message = response_message.content
            if reasoning or message:
                yield StreamMessage(
                    event=StreamEvents.AI_MESSAGE,
                    data={
                        "content": message,
                        "reasoning": reasoning,
                        "metadata": metadata,
                    },
                )

            # Check if any tools require approval or are frontend-defined
            pending_approvals = []
            pending_frontend_calls: list[PendingFrontendToolCall] = []

            session_prefixes_by_agent = extract_bash_session_prefixes_by_agent(messages)

            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as executor:
                futures = []
                for tool_index, t in enumerate(tools_to_call, 1):  # type: ignore
                    tool_number = tool_number_offset + tool_index

                    future = executor.submit(
                        self._invoke_llm_tool_call,
                        tool_to_call=t,  # type: ignore
                        previous_tool_calls=tool_calls,
                        trace_span=trace_span,
                        tool_number=tool_number,
                        session_approved_prefixes_by_agent=session_prefixes_by_agent,
                        request_context=request_context,
                        enable_tool_approval=enable_tool_approval,
                    )
                    futures.append(future)
                    yield StreamMessage(
                        event=StreamEvents.START_TOOL,
                        data={"tool_name": t.function.name, "id": t.id},
                    )

                for future in concurrent.futures.as_completed(futures):
                    if cancel_event and cancel_event.is_set():
                        for f in futures:
                            f.cancel()
                        raise LLMInterruptedError()

                    tool_call_result: ToolCallResult = future.result()

                    tool_result_dict = tool_call_result.to_client_dict()

                    if (
                        tool_call_result.result.status
                        == StructuredToolResultStatus.APPROVAL_REQUIRED
                    ):
                        # OAuth approvals are always sent to frontend (user must authenticate)
                        is_oauth = OAUTH_METADATA_PARAM in (tool_call_result.result.params or {})
                        if enable_tool_approval or is_oauth:
                            pending_approvals.append(
                                PendingToolApproval(
                                    tool_call_id=tool_call_result.tool_call_id,
                                    tool_name=tool_call_result.tool_name,
                                    description=tool_call_result.description,
                                    params=tool_call_result.result.params or {},
                                )
                            )

                            all_tool_calls.append(tool_result_dict)
                            yield StreamMessage(
                                event=StreamEvents.TOOL_RESULT,
                                data=tool_result_dict,
                            )
                        else:
                            # No approval flow exists in this conversation, so
                            # the error must state that nothing was executed OR
                            # queued: a bare "requires approval" reads as if an
                            # approval is now pending, and the model then tells
                            # the user the command is waiting for a human to
                            # approve it, which is false.
                            original_error = (
                                tool_call_result.result.error
                                or "This tool call requires approval."
                            )
                            tool_call_result.result.status = (
                                StructuredToolResultStatus.ERROR
                            )
                            tool_call_result.result.error = (
                                "Tool call rejected: it requires human approval, "
                                "and approval is not available in this conversation. "
                                f"({original_error}) "
                                "The command was NOT executed and NOT submitted or queued for approval - "
                                "nothing is waiting for anyone's approval. "
                                "Do not tell the user the command was submitted or is awaiting approval. "
                                "Instead, explain that you cannot run this command in this conversation and why."
                            )
                            tool_result_dict = tool_call_result.to_client_dict()

                            tool_calls.append(tool_result_dict)
                            all_tool_calls.append(tool_result_dict)
                            messages.append(
                                tool_call_result.to_llm_message(
                                    supports_vision=self._supports_vision()
                                )
                            )

                            yield StreamMessage(
                                event=StreamEvents.TOOL_RESULT,
                                data=tool_result_dict,
                            )

                    elif (
                        tool_call_result.result.status
                        == StructuredToolResultStatus.FRONTEND_PAUSE
                    ):
                        # Frontend tool — collect for pause, don't feed result to LLM
                        pending_frontend_calls.append(
                            PendingFrontendToolCall(
                                tool_call_id=tool_call_result.tool_call_id,
                                tool_name=tool_call_result.tool_name,
                                arguments=tool_call_result.result.params or {},
                            )
                        )
                        frontend_call_dict = {
                            "tool_call_id": tool_call_result.tool_call_id,
                            "tool_name": tool_call_result.tool_name,
                            "name": tool_call_result.tool_name,
                        }
                        tool_calls.append(frontend_call_dict)
                        all_tool_calls.append(frontend_call_dict)

                    else:
                        tool_calls.append(tool_result_dict)
                        all_tool_calls.append(tool_result_dict)
                        messages.append(tool_call_result.to_llm_message())

                        yield StreamMessage(
                            event=StreamEvents.TOOL_RESULT,
                            data=tool_result_dict,
                        )

                # Emit updated token counts after tool results
                yield self._emit_token_count(
                    messages, tools, full_response, limit_result, metadata, stats
                )

                # Mark any pending frontend tool calls in assistant messages
                if pending_frontend_calls:
                    for fc in pending_frontend_calls:
                        tool_call = self.find_assistant_tool_call_request(
                            tool_call_id=fc.tool_call_id, messages=messages
                        )
                        tool_call["pending_frontend"] = True

                # Mark any pending approval tool calls in assistant messages
                # and mint a signed token bound to {id, name, args_hash}.
                if pending_approvals:
                    for approval in pending_approvals:
                        tool_call = self.find_assistant_tool_call_request(
                            tool_call_id=approval.tool_call_id, messages=messages
                        )
                        token = mint_token(
                            tool_call_id=tool_call["id"],
                            tool_name=tool_call.get("function", {}).get("name", ""),
                            args_json=tool_call.get("function", {}).get("arguments", ""),
                        )
                        tool_call["pending_approval"] = True
                        tool_call["approval_token"] = token

                # If either type of pause is needed, emit a single APPROVAL_REQUIRED
                # event that carries both pending_approvals and pending_frontend_tool_calls.
                # The client checks which lists are populated and handles accordingly.
                #
                # Special case: the model produced content AND only frontend tool calls
                # (nothing needing approval). Frontend calls such as SuggestSkills are
                # side-effects, not a request for another turn -- pausing here hands the
                # client a content-less APPROVAL_REQUIRED, which resumes the loop and makes
                # the model re-answer. The regenerated answer is a shorter version of the
                # one it already gave, so the original detail is lost before grading. See
                # #2428. Emit the answer that already exists instead of pausing.
                if pending_approvals or pending_frontend_calls:
                    if message and pending_frontend_calls and not pending_approvals:
                        yield StreamMessage(
                            event=StreamEvents.ANSWER_END,
                            data={
                                "content": message,
                                "messages": messages,
                                "metadata": metadata,
                                "tool_calls": all_tool_calls,
                                "num_llm_calls": i,
                                "prompt": json.dumps(messages, indent=2),
                                "costs": stats.model_dump(),
                            },
                        )
                        return

                    yield StreamMessage(
                        event=StreamEvents.APPROVAL_REQUIRED,
                        data={
                            "content": None,
                            "messages": messages,
                            "pending_approvals": [
                                approval.model_dump() for approval in pending_approvals
                            ],
                            "pending_frontend_tool_calls": [
                                fc.model_dump() for fc in pending_frontend_calls
                            ],
                            "num_llm_calls": i,
                            "costs": stats.model_dump(),
                        },
                    )
                    return

                # Update the tool number offset for the next iteration
                tool_number_offset += len(tools_to_call)

                # Re-fetch tools if the tool list changed (skill activation, OAuth tool discovery, etc.)
                if tools is not None:
                    new_tools = self._get_tools()
                    old_names = {t["function"]["name"] for t in tools}
                    new_names = {t["function"]["name"] for t in new_tools}
                    if old_names != new_names:
                        logging.warning(
                            f"Tool list changed - refreshing ({len(tools)} -> {len(new_tools)} tools)"
                        )
                        tools = new_tools

        raise Exception(
            f"Too many LLM calls - exceeded max_steps: {i}/{self.max_steps}"
        )

    def find_assistant_tool_call_request(
        self, tool_call_id: str, messages: list[dict[str, Any]]
    ) -> dict[str, Any]:
        for message in messages:
            if message.get("role") == "assistant":
                for tool_call in message.get("tool_calls", []):
                    if tool_call.get("id") == tool_call_id:
                        return tool_call

        # Should not happen unless there is a bug.
        # If we are here
        raise Exception(
            f"Failed to find assistant request for a tool_call in conversation history. tool_call_id={tool_call_id}"
        )
