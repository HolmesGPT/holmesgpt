import concurrent.futures
import json
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, Optional, Union

from benedict import benedict
from pydantic import FilePath

from holmes.core.config import config_path_dir
from holmes.core.init_event import EventCallback, StatusEvent, StatusEventKind, ToolsetStatus
from holmes.core.supabase_dal import SupabaseDal
from holmes.core.tools import SERVER_TOOLSET_TAGS, PrerequisiteCacheMode, Toolset, ToolsetStatusEnum, ToolsetTag, ToolsetType, YAMLToolset
from holmes.plugins.toolsets import load_builtin_toolsets, load_toolsets_from_config
from holmes.utils.config_hash import check_and_update_config_hashes, compute_file_hash
from holmes.utils.definitions import CUSTOM_TOOLSET_LOCATION

if TYPE_CHECKING:
    pass

display_logger = logging.getLogger("holmes.display.toolset_manager")

# Default per-prerequisite-check timeout. Datasources that fail to respond
# within this many seconds are marked failed so startup can proceed.
# Override with the HOLMES_TOOLSET_PREREQ_TIMEOUT_SECONDS env var.
DEFAULT_TOOLSET_PREREQ_TIMEOUT_SECONDS = 20.0


def get_prereq_timeout_seconds() -> float:
    """Resolve the prerequisite-check timeout from env or fall back to default."""
    raw = os.environ.get("HOLMES_TOOLSET_PREREQ_TIMEOUT_SECONDS")
    if not raw:
        return DEFAULT_TOOLSET_PREREQ_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logging.warning(
            f"Invalid HOLMES_TOOLSET_PREREQ_TIMEOUT_SECONDS={raw!r}; "
            f"falling back to {DEFAULT_TOOLSET_PREREQ_TIMEOUT_SECONDS}s"
        )
        return DEFAULT_TOOLSET_PREREQ_TIMEOUT_SECONDS
    if value <= 0:
        logging.warning(
            f"HOLMES_TOOLSET_PREREQ_TIMEOUT_SECONDS={raw!r} is non-positive; "
            f"falling back to {DEFAULT_TOOLSET_PREREQ_TIMEOUT_SECONDS}s"
        )
        return DEFAULT_TOOLSET_PREREQ_TIMEOUT_SECONDS
    return value


DEFAULT_TOOLSET_STATUS_LOCATION = os.path.join(config_path_dir, "toolsets_status.json")

# Mapping of deprecated toolset names to their new names
DEPRECATED_TOOLSET_NAMES: dict[str, str] = {
    "coralogix/logs": "coralogix",
    "runbook": "skills",
}

# Toolsets removed from HolmesGPT. A config entry naming one is skipped with a
# warning, rather than loaded as a custom toolset that fails validation.
REMOVED_TOOLSET_NAMES: set[str] = {"kubectl-run"}


def handle_deprecated_toolset_name(
    toolset_name: str, builtin_toolset_names: list[str]
) -> str:
    if toolset_name in DEPRECATED_TOOLSET_NAMES:
        new_name = DEPRECATED_TOOLSET_NAMES[toolset_name]
        if new_name in builtin_toolset_names:
            display_logger.warning(
                f"The toolset name '{toolset_name}' is deprecated. "
                f"Please use '{new_name}' instead. "
                "The old name will continue to work but may be removed in a future version."
            )
            return new_name
    return toolset_name


class ToolsetManager:
    """
    ToolsetManager is responsible for managing toolset locally.
    It can refresh the status of all toolsets and cache the status to a file.
    It also provides methods to get toolsets by name and to get the list of all toolsets.
    """

    def __init__(
        self,
        toolsets: Optional[dict[str, dict[str, Any]]] = None,
        mcp_servers: Optional[dict[str, dict[str, Any]]] = None,
        custom_toolsets: Optional[List[FilePath]] = None,
        custom_toolsets_from_cli: Optional[List[FilePath]] = None,
        toolset_status_location: Optional[FilePath] = None,
        custom_skill_paths: Optional[List[Union[str, FilePath]]] = None,
        config_file_path: Optional[Path] = None,
        additional_toolsets: Optional[List[Toolset]] = None,
    ):
        self.toolsets = toolsets
        self.toolsets = toolsets or {}
        self.additional_toolsets = additional_toolsets or []
        self.custom_skill_paths = custom_skill_paths
        if mcp_servers is not None:
            for _, mcp_server in mcp_servers.items():
                mcp_server["type"] = ToolsetType.MCP.value
        self.toolsets.update(mcp_servers or {})
        self.custom_toolsets = custom_toolsets
        self.config_file_path = config_file_path

        if toolset_status_location is None:
            toolset_status_location = FilePath(DEFAULT_TOOLSET_STATUS_LOCATION)

        # holmes container uses CUSTOM_TOOLSET_LOCATION to load custom toolsets
        if os.path.isfile(CUSTOM_TOOLSET_LOCATION):
            if self.custom_toolsets is None:
                self.custom_toolsets = []
            self.custom_toolsets.append(FilePath(CUSTOM_TOOLSET_LOCATION))

        self.custom_toolsets_from_cli = custom_toolsets_from_cli
        self.toolset_status_location = toolset_status_location
        # time.monotonic() of each toolset's last prerequisite check, by name, with
        # the custom toolset files' hashes at that time. Kept here rather than on the
        # toolset because a refresh whose results are unchanged keeps the previous
        # executor and discards the instances it checked.
        self._last_status_check: dict[str, tuple[float, tuple[Optional[str], ...]]] = {}

    @property
    def cli_tool_tags(self) -> List[ToolsetTag]:
        """
        Returns the list of toolset tags that are relevant for CLI tools.
        """
        return [ToolsetTag.CORE, ToolsetTag.CLI]

    def _list_all_toolsets(
        self,
        dal: Optional[SupabaseDal] = None,
        check_prerequisites=True,
        enable_all_toolsets=False,
        toolset_tags: Optional[List[ToolsetTag]] = None,
        silent: bool = False,
        on_event: EventCallback = None,
        previous_toolsets: Optional[List[Toolset]] = None,
    ) -> List[Toolset]:
        """
        List all built-in and custom toolsets.

        The method loads toolsets in this order, with later sources overriding earlier ones:
        1. Built-in toolsets
        2. Toolsets defined in self.toolsets can override both built-in and add new custom toolsets
        3. custom toolset from config can override both built-in and add new custom toolsets # for backward compatibility
        """
        # Load built-in toolsets
        # Extract search paths from custom skill paths
        additional_search_paths = None
        if self.custom_skill_paths:
            # Absolutize without resolving symlinks: a git-synced skill repo is
            # published through a `current` symlink that flips on every update,
            # and resolving it here would pin this long-lived toolset to one
            # commit's checkout. Scans resolve at scan time instead.
            # dirname only for an explicit SKILL.md file path -- a path that
            # does not exist yet (a repo whose first sync failed) must pass
            # through unchanged so scans report it unreadable rather than
            # walking its parent directory.
            additional_search_paths = [
                os.path.dirname(os.path.abspath(str(p))) if Path(p).is_file() else os.path.abspath(str(p))
                for p in self.custom_skill_paths
            ]

        builtin_toolsets = load_builtin_toolsets(dal, additional_search_paths)
        toolsets_by_name: dict[str, Toolset] = {
            toolset.name: toolset for toolset in builtin_toolsets
        }
        builtin_toolsets_names = list(toolsets_by_name.keys())

        if enable_all_toolsets:
            for toolset in toolsets_by_name.values():
                if not toolset.missing_config:
                    toolset.enabled = True
                else:
                    logging.debug(
                        f"Toolset '{toolset.name}' not auto-enabled: "
                        f"requires configuration that was not provided"
                    )

        # build-in toolset is enabled when it's explicitly enabled in the toolset or custom toolset config
        if self.toolsets is not None:
            toolsets_from_config = self._load_toolsets_from_config(
                self.toolsets, builtin_toolsets_names, dal
            )

            if toolsets_from_config:
                self.add_or_merge_onto_toolsets(
                    toolsets_from_config,
                    toolsets_by_name,
                )

        # custom toolset should not override built-in toolsets
        # to test the new change of built-in toolset, we should make code change and re-compile the program
        custom_toolsets = self.load_custom_toolsets(builtin_toolsets_names)
        self.add_or_merge_onto_toolsets(
            custom_toolsets,
            toolsets_by_name,
        )

        # Add additional Python toolsets passed programmatically
        if self.additional_toolsets:
            for toolset in self.additional_toolsets:
                toolset.type = ToolsetType.CUSTOMIZED
                toolsets_by_name[toolset.name] = toolset

        if toolset_tags is not None:
            filtered_toolsets_by_name = {}
            for name, toolset in toolsets_by_name.items():
                if any(tag in toolset_tags for tag in toolset.tags):
                    filtered_toolsets_by_name[name] = toolset
                elif toolset.enabled:
                    logging.warning(
                        f"Toolset '{name}' is enabled but was excluded because its tags "
                        f"{[tag.value for tag in toolset.tags]} don't match the current "
                        f"mode's tags {[tag.value for tag in toolset_tags]}"
                    )
            toolsets_by_name = filtered_toolsets_by_name

        # check_prerequisites against each enabled toolset
        if not check_prerequisites:
            return list(toolsets_by_name.values())

        # A toolset still inside its own status refresh interval keeps the
        # previous instance, with the status and tools its last check produced.
        # Custom toolset files are re-read on every refresh, so an edit to one
        # reaches the server without a reload and must not wait out the interval.
        previous_by_name = {t.name: t for t in previous_toolsets or []}
        now = time.monotonic()
        files_fingerprint = self._custom_toolsets_fingerprint()
        final_toolsets = []
        enabled_toolsets: List[Toolset] = []
        for name, toolset in toolsets_by_name.items():
            previous = previous_by_name.get(name)
            interval = toolset.status_refresh_interval_seconds
            last_check = self._last_status_check.get(name)
            if (
                toolset.enabled
                and previous is not None
                and previous.enabled
                and interval is not None
                and last_check is not None
                and now - last_check[0] < interval
                and last_check[1] == files_fingerprint
            ):
                final_toolsets.append(previous)
                continue
            final_toolsets.append(toolset)
            if toolset.enabled:
                enabled_toolsets.append(toolset)
                self._last_status_check[name] = (now, files_fingerprint)
            else:
                toolset.status = ToolsetStatusEnum.DISABLED
        self.check_toolset_prerequisites(enabled_toolsets, silent=silent, on_event=on_event)

        return final_toolsets

    def _custom_toolsets_fingerprint(self) -> tuple[Optional[str], ...]:
        paths = list(self.custom_toolsets or []) + list(self.custom_toolsets_from_cli or [])
        return tuple(compute_file_hash(str(path)) for path in paths)

    @classmethod
    def check_toolset_prerequisites(
        cls,
        toolsets: list[Toolset],
        silent: bool = False,
        on_event: EventCallback = None,
        timeout_seconds: Optional[float] = None,
    ):
        """Run prerequisite checks for each toolset in parallel with a timeout.

        Toolsets whose checks don't return within ``timeout_seconds`` are
        marked FAILED so a hung datasource can't block startup. The timeout
        defaults to ``HOLMES_TOOLSET_PREREQ_TIMEOUT_SECONDS`` (or 20s).

        Note: the timeout bounds *reporting latency*, not worker lifetime.
        Python cannot interrupt a thread blocked in C code (e.g.
        ``subprocess.run`` without its own ``timeout=``, a socket connect
        with no timeout). ``executor.shutdown(wait=False)`` lets us return
        early, but the interpreter's atexit handler still joins all pool
        threads on process exit, so a permanently stuck worker delays
        shutdown. ``_prereq_aborted`` only stops the worker between
        prerequisites, not mid-call. Toolset authors should set explicit
        timeouts on the I/O calls they make from prerequisite callables.
        """
        if timeout_seconds is None:
            timeout_seconds = get_prereq_timeout_seconds()

        if not toolsets:
            return

        # Size the pool to the batch so no toolset has to wait in the queue.
        # A queued toolset would inherit whatever time is left on the deadline
        # and could be reported as "timed out" without ever having run.
        max_workers = max(1, len(toolsets))
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)

        # Reset any abort flag from a previous call so we don't no-op the check.
        for toolset in toolsets:
            toolset._prereq_aborted = False

        try:
            future_to_toolset: dict[concurrent.futures.Future, Toolset] = {}
            for toolset in toolsets:
                if on_event is not None:
                    on_event(StatusEvent(kind=StatusEventKind.TOOLSET_CHECKING, name=toolset.name))
                future_to_toolset[executor.submit(toolset.check_prerequisites, silent)] = toolset

            # Single deadline shared across the batch. With max_workers ==
            # len(toolsets) every check starts immediately, so this functions
            # as a per-toolset wall-clock budget too.
            deadline = time.monotonic() + timeout_seconds
            pending = set(future_to_toolset.keys())
            while pending:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                done, pending = concurrent.futures.wait(
                    pending,
                    timeout=remaining,
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                if not done:
                    break
                for future in done:
                    ts = future_to_toolset[future]
                    # Surface unexpected exceptions from the worker —
                    # check_prerequisites catches the common ones, but a
                    # crash in interpolate_command, subprocess, etc. would
                    # otherwise leave ts in a stale state.
                    try:
                        future.result()
                    except Exception as exc:
                        logging.exception(
                            "Toolset %s prerequisite worker crashed", ts.name
                        )
                        ts.status = ToolsetStatusEnum.FAILED
                        ts.error = f"Prerequisite check failed unexpectedly: {exc!s}"
                    if on_event is not None:
                        on_event(
                            StatusEvent(
                                kind=StatusEventKind.TOOLSET_READY,
                                name=ts.name,
                                status=ToolsetStatus(ts.status.value),
                                error=ts.error or "",
                            )
                        )

            for future in pending:
                ts = future_to_toolset[future]
                # Tell the still-running worker to stop mutating ts.status /
                # ts.error before we write our own FAILED state. Toolset.
                # check_prerequisites accumulates results in locals and only
                # commits once at the end after re-checking this flag.
                ts._prereq_aborted = True
                ts.status = ToolsetStatusEnum.FAILED
                ts.error = (
                    f"Prerequisite check did not complete within "
                    f"{timeout_seconds:g}s (datasource unreachable or too slow). "
                    f"Increase the limit with HOLMES_TOOLSET_PREREQ_TIMEOUT_SECONDS."
                )
                future.cancel()
                if not silent:
                    display_logger.warning(
                        f"⏱  Toolset {ts.name}: timed out after {timeout_seconds:g}s"
                    )
                if on_event is not None:
                    on_event(
                        StatusEvent(
                            kind=StatusEventKind.TOOLSET_READY,
                            name=ts.name,
                            status=ToolsetStatus.FAILED,
                            error=ts.error,
                        )
                    )
        finally:
            executor.shutdown(wait=False)

    @staticmethod
    def _check_config_prerequisites(toolsets: list[Toolset]) -> None:
        """Run only fast config-validity checks for lazy-loaded toolsets.

        Validates static flags and environment variables without running
        callable or command prerequisites. Toolsets that pass config validation
        are marked for deferred initialization on first tool use.
        """
        for toolset in toolsets:
            toolset.check_config_prerequisites()

    def _load_toolsets_from_config(
        self,
        toolsets: dict[str, dict[str, Any]],
        builtin_toolset_names: list[str],
        dal: Optional[SupabaseDal] = None,
    ) -> List[Toolset]:
        if toolsets is None:
            logging.debug("No toolsets configured, skipping loading toolsets")
            return []

        builtin_toolsets_dict: dict[str, dict[str, Any]] = {}
        custom_toolsets_dict: dict[str, dict[str, Any]] = {}

        for toolset_name, toolset_config in toolsets.items():
            if toolset_name in REMOVED_TOOLSET_NAMES:
                display_logger.warning(
                    f"The toolset '{toolset_name}' no longer exists in HolmesGPT and is ignored. "
                    "Remove it from your configuration."
                )
                continue

            toolset_name = handle_deprecated_toolset_name(
                toolset_name, builtin_toolset_names
            )

            if toolset_name in builtin_toolset_names:
                # Direct reference to builtin toolset by name
                builtin_toolsets_dict[toolset_name] = toolset_config
            else:
                # Custom toolset (including HTTP, DATABASE, MCP, etc.)
                if toolset_config.get("type") is None:
                    toolset_config["type"] = ToolsetType.CUSTOMIZED.value
                # custom toolsets defaults to enabled when not explicitly disabled
                if toolset_config.get("enabled", True) is False:
                    toolset_config["enabled"] = False
                else:
                    toolset_config["enabled"] = True
                custom_toolsets_dict[toolset_name] = toolset_config

        # built-in toolsets and built-in MCP servers in the config can override the existing fields of built-in toolsets
        builtin_toolsets = load_toolsets_from_config(
            builtin_toolsets_dict, strict_check=False
        )

        # custom toolsets or MCP servers are expected to defined required fields
        custom_toolsets = load_toolsets_from_config(
            toolsets=custom_toolsets_dict, strict_check=True
        )

        return builtin_toolsets + custom_toolsets

    def refresh_toolset_status(
        self,
        dal: Optional[SupabaseDal] = None,
        enable_all_toolsets=False,
        toolset_tags: Optional[List[ToolsetTag]] = None,
        on_event: EventCallback = None,
    ):
        """
        Refresh the status of all toolsets and cache the status to a file.
        Loading cached toolsets status saves the time for runtime tool executor checking the status of each toolset

        enabled toolset when:
        - build-in toolset specified in the config and not explicitly disabled
        - custom toolset not explicitly disabled
        """

        all_toolsets = self._list_all_toolsets(
            dal=dal,
            check_prerequisites=True,
            enable_all_toolsets=enable_all_toolsets,
            toolset_tags=toolset_tags,
            on_event=on_event,
        )

        if self.toolset_status_location and not os.path.exists(
            os.path.dirname(self.toolset_status_location)
        ):
            os.makedirs(os.path.dirname(self.toolset_status_location))
        with open(self.toolset_status_location, "w") as f:
            toolset_status = [
                json.loads(
                    toolset.model_dump_json(
                        include={"name", "status", "enabled", "type", "path", "error"}
                    )
                )
                for toolset in all_toolsets
            ]
            json.dump(toolset_status, f, indent=2)
        display_logger.info(f"Toolset statuses are cached to {self.toolset_status_location}")

    def _get_datasource_file_paths(self) -> list[str]:
        """
        Collect all datasource config file paths for hash tracking.
        Includes the main config file and any custom toolset files from the config.
        """
        paths: list[str] = []
        if self.config_file_path:
            paths.append(str(self.config_file_path))
        if self.custom_toolsets:
            for p in self.custom_toolsets:
                paths.append(str(p))
        return paths

    def load_toolset_with_status(
        self,
        dal: Optional[SupabaseDal] = None,
        refresh_status: bool = False,
        enable_all_toolsets=False,
        toolset_tags: Optional[List[ToolsetTag]] = None,
        on_event: EventCallback = None,
    ) -> List[Toolset]:
        """
        Load the toolset with status from the cache file.
        1. load the built-in toolsets
        2. load the custom toolsets from config, and override the built-in toolsets
        3. load the custom toolsets from CLI, and raise error if the custom toolset from CLI conflicts with existing toolsets
        """

        # Check if any datasource config file has changed since the last run.
        # If so, force a refresh of toolset status even if cached status exists.
        if not refresh_status:
            datasource_paths = self._get_datasource_file_paths()
            if datasource_paths and check_and_update_config_hashes(datasource_paths):
                display_logger.info("Datasource config file(s) changed, refreshing toolsets")
                refresh_status = True

        if not os.path.exists(self.toolset_status_location) or refresh_status:
            display_logger.info("Refreshing available datasources (toolsets)")
            if on_event is not None:
                on_event(StatusEvent(kind=StatusEventKind.REFRESHING, message="Refreshing available datasources (toolsets)"))
            self.refresh_toolset_status(
                dal, enable_all_toolsets=enable_all_toolsets, toolset_tags=toolset_tags, on_event=on_event
            )
            using_cached = False
        else:
            using_cached = True

        cached_toolsets: List[dict[str, Any]] = []
        with open(self.toolset_status_location, "r") as f:
            cached_toolsets = json.load(f)

        # load status from cached file and update the toolset details
        toolsets_status_by_name: dict[str, dict[str, Any]] = {
            cached_toolset["name"]: cached_toolset for cached_toolset in cached_toolsets
        }
        all_toolsets_with_status = self._list_all_toolsets(
            dal=dal, check_prerequisites=False, toolset_tags=toolset_tags
        )

        enabled_toolsets_from_cache: List[Toolset] = []
        for toolset in all_toolsets_with_status:
            if toolset.name in toolsets_status_by_name:
                # Update the status and error from the cached status
                cached_status = toolsets_status_by_name[toolset.name]
                toolset.status = ToolsetStatusEnum(cached_status["status"])
                toolset.error = cached_status.get("error", None)
                toolset.enabled = cached_status.get("enabled", True)
                toolset.path = cached_status.get("path", None)
            # check prerequisites for only enabled toolset when the toolset is loaded from cache. When the toolset is
            # not loaded from cache, the prerequisites are checked in the refresh_toolset_status method.
            if toolset.enabled and (
                toolset.status == ToolsetStatusEnum.ENABLED
                or toolset.type == ToolsetType.MCP
            ):
                # MCP servers need to reload their tools even if previously failed, so rerun prerequisites
                enabled_toolsets_from_cache.append(toolset)

        if using_cached:
            # Lazy initialization: only run fast config-validity checks on startup
            # (static flags and env vars). Callable and command prerequisites are
            # deferred until the first time the LLM uses a tool from the toolset.
            lazy_toolsets: List[Toolset] = []
            eager_toolsets: List[Toolset] = []
            for toolset in enabled_toolsets_from_cache:
                if toolset.type == ToolsetType.MCP or (
                    not toolset.tools and not isinstance(toolset, YAMLToolset)
                ):
                    # MCP servers and toolsets that build their tools in the
                    # prerequisite check (e.g. multi-instance, HTTP) must be eagerly
                    # initialized, or the LLM never sees their tools. YAML toolsets
                    # declare their tools up front, so their check cannot add any.
                    eager_toolsets.append(toolset)
                else:
                    lazy_toolsets.append(toolset)

            self._check_config_prerequisites(lazy_toolsets)
            if on_event is not None:
                for ts in lazy_toolsets:
                    on_event(
                        StatusEvent(
                            kind=StatusEventKind.TOOLSET_LAZY,
                            name=ts.name,
                            status=ToolsetStatus(ts.status.value),
                            error=ts.error or "",
                        )
                    )
            if eager_toolsets:
                self.check_toolset_prerequisites(eager_toolsets, on_event=on_event)
        else:
            self.check_toolset_prerequisites(enabled_toolsets_from_cache, on_event=on_event)

        # CLI custom toolsets status are not cached, and their prerequisites are always checked whenever the CLI runs.
        custom_toolsets_from_cli = self._load_toolsets_from_paths(
            self.custom_toolsets_from_cli,
            list(toolsets_status_by_name.keys()),
            check_conflict_default=True,
        )

        # custom toolsets from cli as experimental toolset should not override custom toolsets from config
        enabled_toolsets_from_cli: List[Toolset] = []
        for custom_toolset_from_cli in custom_toolsets_from_cli:
            if custom_toolset_from_cli.name in toolsets_status_by_name:
                raise ValueError(
                    f"Toolset {custom_toolset_from_cli.name} from cli is already defined in existing toolset"
                )
            enabled_toolsets_from_cli.append(custom_toolset_from_cli)
        # status of custom toolsets from cli is not cached, and we need to check prerequisites every time the cli runs.
        self.check_toolset_prerequisites(enabled_toolsets_from_cli, on_event=on_event)

        all_toolsets_with_status.extend(custom_toolsets_from_cli)

        # Additional Python toolsets passed programmatically are not cached,
        # so check prerequisites for any that weren't already checked above.
        if self.additional_toolsets:
            already_checked_names = {ts.name for ts in enabled_toolsets_from_cache} | {
                ts.name for ts in enabled_toolsets_from_cli
            }
            additional_to_check = [
                ts
                for ts in all_toolsets_with_status
                if ts.name in {ats.name for ats in self.additional_toolsets}
                and ts.enabled
                and ts.name not in already_checked_names
            ]
            if additional_to_check:
                self.check_toolset_prerequisites(additional_to_check, on_event=on_event)

        if using_cached:
            num_available_toolsets = len(
                [toolset for toolset in all_toolsets_with_status if toolset.enabled]
            )
            msg = f"Using {num_available_toolsets} datasources (toolsets). To refresh: use flag `--refresh-toolsets`"
            display_logger.info(msg)
            if on_event is not None:
                on_event(StatusEvent(kind=StatusEventKind.DATASOURCE_COUNT, count=num_available_toolsets, message=msg))
        return all_toolsets_with_status

    def list_console_toolsets(
        self,
        dal: Optional[SupabaseDal] = None,
        refresh_status=False,
        on_event: EventCallback = None,
    ) -> List[Toolset]:
        """
        List all enabled toolsets that cli tools can use.

        listing console toolset does not refresh toolset status by default, and expects the status to be
        refreshed specifically and cached locally.
        """
        toolsets_with_status = self.load_toolset_with_status(
            dal,
            refresh_status=refresh_status,
            enable_all_toolsets=True,
            toolset_tags=self.cli_tool_tags,
            on_event=on_event,
        )
        return toolsets_with_status

    def list_server_toolsets(
        self, dal: Optional[SupabaseDal] = None, refresh_status=True
    ) -> List[Toolset]:
        """
        List all toolsets that are enabled and have the server tool tags.

        server will sync the status of toolsets to DB during startup instead of local cache.
        Refreshing the status by default for server to keep the toolsets up-to-date instead of relying on local cache.
        """
        toolsets_with_status = self._list_all_toolsets(
            dal,
            check_prerequisites=True,
            enable_all_toolsets=False,
            toolset_tags=SERVER_TOOLSET_TAGS,
        )
        return toolsets_with_status

    def refresh_server_toolsets_and_get_changes(
        self,
        current_toolsets: List[Toolset],
        dal: Optional[SupabaseDal] = None,
    ) -> tuple[List[Toolset], List[tuple[str, ToolsetStatusEnum, ToolsetStatusEnum]]]:
        old_status_by_name: dict[str, ToolsetStatusEnum] = {
            toolset.name: toolset.status for toolset in current_toolsets
        }

        new_toolsets = self._list_all_toolsets(
            dal,
            check_prerequisites=True,
            enable_all_toolsets=False,
            toolset_tags=SERVER_TOOLSET_TAGS,
            silent=True,
        )

        changes: List[tuple[str, ToolsetStatusEnum, ToolsetStatusEnum]] = []
        for toolset in new_toolsets:
            old_status = old_status_by_name.get(toolset.name)
            if old_status is not None and old_status != toolset.status:
                changes.append((toolset.name, old_status, toolset.status))

        return new_toolsets, changes

    # ── Unified API used by Config.create_tool_executor / refresh_tool_executor ──

    def prepare_toolsets(
        self,
        dal: Optional[SupabaseDal] = None,
        toolset_tag_filter: Optional[List[ToolsetTag]] = None,
        enable_all_toolsets_possible: bool = True,
        prerequisite_cache: PrerequisiteCacheMode = PrerequisiteCacheMode.ENABLED,
        on_event: EventCallback = None,
    ) -> List[Toolset]:
        """Load and return toolsets using explicit behavioral controls.

        Maps ``PrerequisiteCacheMode`` to the existing loading strategies:
        - DISABLED  → ``_list_all_toolsets`` with live checks, no disk cache.
        - ENABLED   → ``load_toolset_with_status`` with ``refresh_status=False``.
        - FORCE_REFRESH → ``load_toolset_with_status`` with ``refresh_status=True``.
        """
        tags = toolset_tag_filter or [ToolsetTag.CORE]

        if prerequisite_cache == PrerequisiteCacheMode.DISABLED:
            return self._list_all_toolsets(
                dal=dal,
                check_prerequisites=True,
                enable_all_toolsets=enable_all_toolsets_possible,
                toolset_tags=tags,
                on_event=on_event,
            )

        return self.load_toolset_with_status(
            dal=dal,
            refresh_status=(prerequisite_cache == PrerequisiteCacheMode.FORCE_REFRESH),
            enable_all_toolsets=enable_all_toolsets_possible,
            toolset_tags=tags,
            on_event=on_event,
        )

    def refresh_toolsets_and_get_changes(
        self,
        current_toolsets: List[Toolset],
        dal: Optional[SupabaseDal] = None,
        toolset_tag_filter: Optional[List[ToolsetTag]] = None,
        enable_all_toolsets_possible: bool = False,
    ) -> tuple[List[Toolset], List[tuple[str, ToolsetStatusEnum, ToolsetStatusEnum]]]:
        """Refresh toolsets and return (new_toolsets, changes) with explicit controls."""
        tags = toolset_tag_filter or [ToolsetTag.CORE]

        old_status_by_name: dict[str, ToolsetStatusEnum] = {
            toolset.name: toolset.status for toolset in current_toolsets
        }

        new_toolsets = self._list_all_toolsets(
            dal,
            check_prerequisites=True,
            enable_all_toolsets=enable_all_toolsets_possible,
            toolset_tags=tags,
            silent=True,
            previous_toolsets=current_toolsets,
        )

        changes: List[tuple[str, ToolsetStatusEnum, ToolsetStatusEnum]] = []
        for toolset in new_toolsets:
            old_status = old_status_by_name.get(toolset.name)
            if old_status is not None and old_status != toolset.status:
                changes.append((toolset.name, old_status, toolset.status))

        return new_toolsets, changes

    def _load_toolsets_from_paths(
        self,
        toolset_paths: Optional[List[FilePath]],
        builtin_toolsets_names: list[str],
        check_conflict_default: bool = False,
    ) -> List[Toolset]:
        if not toolset_paths:
            logging.debug("No toolsets configured, skipping loading toolsets")
            return []

        loaded_custom_toolsets: List[Toolset] = []
        for toolset_path in toolset_paths:
            if not os.path.isfile(toolset_path):
                raise FileNotFoundError(f"toolset file {toolset_path} does not exist")

            try:
                parsed_yaml = benedict(toolset_path)
            except Exception as e:
                raise ValueError(
                    f"Failed to load toolsets from {toolset_path}, error: {e}"
                ) from e
            toolsets_config: dict[str, dict[str, Any]] = parsed_yaml.get("toolsets", {})
            mcp_config: dict[str, dict[str, Any]] = parsed_yaml.get("mcp_servers", {})

            for server_config in mcp_config.values():
                server_config["type"] = ToolsetType.MCP.value

            for toolset_config in toolsets_config.values():
                toolset_config["path"] = toolset_path

            toolsets_config.update(mcp_config)

            if not toolsets_config:
                raise ValueError(
                    f"No 'toolsets' or 'mcp_servers' key found in: {toolset_path}"
                )

            toolsets_from_config = self._load_toolsets_from_config(
                toolsets_config, builtin_toolsets_names
            )
            if check_conflict_default:
                for toolset in toolsets_from_config:
                    if toolset.name in builtin_toolsets_names:
                        raise Exception(
                            f"Toolset {toolset.name} is already defined in the built-in toolsets. "
                            "Please rename the custom toolset or remove it from the custom toolsets configuration."
                        )

            loaded_custom_toolsets.extend(toolsets_from_config)

        return loaded_custom_toolsets

    def load_custom_toolsets(self, builtin_toolsets_names: list[str]) -> list[Toolset]:
        """
        Loads toolsets config from custom toolset path with YAMLToolset class.

        Example configuration:
        # override the built-in toolsets with custom toolsets
        kubernetes/logs:
            enabled: false

        # define a custom toolset with strictly defined fields
        test/configurations:
            enabled: true
            icon_url: "example.com"
            description: "test_description"
            docs_url: "https://docs.docker.com/"
            prerequisites:
                - env:
                    - API_ENDPOINT
                - command: "curl ${API_ENDPOINT}"
            tools:
                - name: "curl_example"
                  description: "Perform a curl request to example.com using variables"
                  command: "curl -X GET '{{api_endpoint}}?query={{ query_param }}' "
        """
        if not self.custom_toolsets and not self.custom_toolsets_from_cli:
            logging.debug(
                "No custom toolsets configured, skipping loading custom toolsets"
            )
            return []

        loaded_custom_toolsets: List[Toolset] = []
        custom_toolsets = self._load_toolsets_from_paths(
            self.custom_toolsets, builtin_toolsets_names
        )
        loaded_custom_toolsets.extend(custom_toolsets)

        return loaded_custom_toolsets

    def add_or_merge_onto_toolsets(
        self,
        new_toolsets: list[Toolset],
        existing_toolsets_by_name: dict[str, Toolset],
    ) -> None:
        """
        Add new or merge toolsets onto existing toolsets.
        """

        for new_toolset in new_toolsets:
            if new_toolset.name in existing_toolsets_by_name.keys():
                existing_toolsets_by_name[new_toolset.name].override_with(new_toolset)
            else:
                existing_toolsets_by_name[new_toolset.name] = new_toolset

