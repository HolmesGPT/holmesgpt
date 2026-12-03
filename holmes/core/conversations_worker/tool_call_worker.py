"""
Remote tool-call worker — executes cross-cluster tool calls.

A Holmes instance in another cluster (the caller) asked relay's platform-mcp
to run a tool here. platform-mcp created a row in the "RemoteToolCalls" table
and broadcast a 'pending_tool_calls' event on holmes:submit:{account}:{cluster}.
This worker claims such rows (claim_n_pending_tool_calls RPC — only as many as
it has free pool slots), runs exactly one tool per row — no LLM loop — and
writes tool_response + terminal status in one atomic UPDATE
(post_remote_tool_call_result RPC).

Tool calls run in their own thread pool (TOOL_CALLER_MAX_CONCURRENT) so they
never compete with user chats for the conversation executors' slots.

Rows whose metadata carries a ``kind`` are internal requests from the
platform UI (``oauth_callback``, ``holmes_logs``), not tool calls: they skip
the caller-version guard and tool lookup, since their payloads are stable
request models rather than tool schemas, and are never offered to an LLM.

Design: relay repo, docs/design/2026-06-10_remote-tool-execution.md.
"""

import base64
import gzip
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from pydantic import ValidationError

from holmes.common.env_vars import (
    CONVERSATION_WORKER_POLL_INTERVAL_SECONDS_WITH_REALTIME,
    CONVERSATION_WORKER_POLL_INTERVAL_SECONDS_WITHOUT_REALTIME,
    REMOTE_TOOL_RESULT_COMPRESS_THRESHOLD_CHARS,
    REMOTE_TOOL_RESULT_MAX_BYTES,
    TOOL_CALLER_MAX_CONCURRENT,
)
from holmes.core.conversations_worker.models import RemoteToolCallStatus
from holmes.core.holmes_key import open_sealed
from holmes.core.models import OAuthCallbackRequest
from holmes.core.oauth_config import OAuthConfigLookupError, OAuthTokenExchangeError
from holmes.core.oauth_server_callbacks import handle_oauth_callback
from holmes.core.self_logs import HolmesLogsRequest, get_holmes_logs
from holmes.core.tools import (
    StructuredToolResult,
    StructuredToolResultStatus,
    ToolInvokeContext,
)
from holmes.version import get_version

if TYPE_CHECKING:
    from holmes.config import Config
    from holmes.core.supabase_dal import SupabaseDal


def _error_response(error: str, invocation: Optional[str] = None) -> Dict[str, Any]:
    return {
        "status": StructuredToolResultStatus.ERROR.value,
        "data": None,
        "compressed": False,
        "data_gz_b64": None,
        "images": None,
        "error": error,
        "invocation": invocation,
        "executor_holmes_version": get_version(),
    }


def serialize_tool_response(
    result: StructuredToolResult,
    elapsed_seconds: float,
    max_bytes: int = REMOTE_TOOL_RESULT_MAX_BYTES,
    compress_threshold: int = REMOTE_TOOL_RESULT_COMPRESS_THRESHOLD_CHARS,
    tool_call_id: str = "",
) -> Dict[str, Any]:
    """Serialize a StructuredToolResult into the tool_response payload.

    - Images travel in ``images`` as the tool returned them (base64, never
      gzipped: a PNG does not compress) and count against max_bytes; when
      text and images together exceed it but the text alone fits, the
      images are dropped, the text kept, and a note appended to the text so
      the caller's LLM knows a picture was omitted and why.
    - Uncompressed data larger than max_bytes (1MB) is rejected with a
      narrow-the-query error.
    - Data over compress_threshold chars is stored gzip+base64 so the DB row,
      WAL and realtime traffic stay small; relay inflates before replying —
      but only when the base64 of the gzip is actually smaller than the
      original text (incompressible data would otherwise grow ~33%).
    """
    data, _is_json = result.stringify_data(compact=False)
    data = data or ""
    images = _serializable_images(result.images)
    not_whole = (
        len(result.images) - len(images) if isinstance(result.images, list) else 0
    )

    payload: Dict[str, Any] = {
        "status": result.status.value
        if hasattr(result.status, "value")
        else str(result.status),
        "data": data,
        "compressed": False,
        "data_gz_b64": None,
        "images": images or None,
        "error": result.error,
        "return_code": result.return_code,
        "invocation": result.invocation,
        "elapsed_seconds": round(elapsed_seconds, 3),
        "executor_holmes_version": get_version(),
    }

    size = len(data.encode("utf-8", errors="replace"))
    if size > max_bytes:
        payload["status"] = StructuredToolResultStatus.ERROR.value
        payload["data"] = None
        payload["images"] = None
        payload["error"] = (
            f"result too large ({size} bytes > {max_bytes}); narrow the query "
            "(smaller time range, tighter filters, lower limit)"
        )
        return payload

    if not_whole:
        logging.warning(
            "remote tool call %s: %d image entr%s not base64 of a %s image, "
            "left out",
            tool_call_id or "?",
            not_whole,
            "y is" if not_whole == 1 else "ies are",
            _IMAGE_TYPES_NAMED,
        )
        data = _text_with_note(
            data,
            size,
            f"{not_whole} image(s) of tool call {tool_call_id or '?'} omitted: not "
            f"base64 of a {_IMAGE_TYPES_NAMED} image",
            max_bytes,
        )
        payload["data"] = data
        size = len(data.encode("utf-8", errors="replace"))

    images_size = sum(len(image["data"]) for image in images)
    if images and size + images_size > max_bytes:
        logging.warning(
            "remote tool call %s: dropping %d image(s) (%d bytes) that would "
            "take the result over %d bytes; the text is kept",
            tool_call_id or "?",
            len(images),
            images_size,
            max_bytes,
        )
        payload["images"] = None
        data = _text_with_note(
            data,
            size,
            f"{len(images)} image(s) ({images_size} bytes) omitted from tool call "
            f"{tool_call_id or '?'}: the result would exceed the {max_bytes}-byte "
            "limit of a remote tool call; narrow the request for a smaller image",
            max_bytes,
        )
        payload["data"] = data

    if len(data) > compress_threshold:
        gz_b64 = base64.b64encode(
            gzip.compress(data.encode("utf-8", errors="replace"))
        ).decode("ascii")
        if len(gz_b64) < len(data):
            payload["data_gz_b64"] = gz_b64
            payload["compressed"] = True
            payload["data"] = None

    return payload


def _text_with_note(data: str, size: int, note: str, max_bytes: int) -> str:
    """``data`` (``size`` bytes) plus a bracketed ``note`` for the caller's
    LLM, within ``max_bytes``: text that leaves no room for the note loses
    its tail instead, and the note says so."""
    note = f"\n\n[{note}"
    if size + len(note.encode("utf-8")) + 1 <= max_bytes:
        return data + note + "]"
    note += "; the end of the text was cut to make room for this note]"
    room = max(0, max_bytes - len(note.encode("utf-8")))
    cut = data.encode("utf-8", errors="replace")[:room].decode("utf-8", "ignore")
    return cut + note


# Whole quartets with padding, the shape an MCP client decodes.
_BASE64 = re.compile(r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?")
# The raster types every consumer shows: MCP clients, and the vision APIs
# the caller's Holmes may hand the image to. Relay applies the same rule.
IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
_IMAGE_TYPES_NAMED = "/".join(
    sorted(t.removeprefix("image/") for t in IMAGE_MIME_TYPES)
)


def _serializable_image(image: Any) -> Optional[Dict[str, str]]:
    """The ``{data, mimeType}`` of one image entry when it is whole: base64
    (line breaks removed, as a wrapped encoding has them) of one of
    IMAGE_MIME_TYPES."""
    if not isinstance(image, dict) or not isinstance(image.get("data"), str):
        return None
    data = "".join(image["data"].split())
    if not data or not _BASE64.fullmatch(data):
        return None
    mime_type = image.get("mimeType")
    if not isinstance(mime_type, str) or mime_type not in IMAGE_MIME_TYPES:
        return None
    return {"data": data, "mimeType": image["mimeType"]}


def _serializable_images(images: Any) -> List[Dict[str, str]]:
    """The whole entries of a tool's untyped image list; this is where it
    is validated, so the row holds only entries relay can forward as MCP
    image content."""
    if not isinstance(images, list):
        return []
    whole = (_serializable_image(image) for image in images)
    return [image for image in whole if image is not None]


# The approval for a call, from metadata only: the call itself
# (approval_request_id, approved_by) and/or the session prefixes saved for this
# cluster. Only relay can write the row, and no relay before ROB-1671 writes
# this field (an older one forwarded the caller's claim as
# metadata.remote_tool_approved and tool_request.session_approved_prefixes,
# both ignored here).
APPROVAL_METADATA_KEY = "remote_tool_approval"
_APPROVAL_KEYS = ("approval_request_id", "approved_by")


def _call_approval(metadata: Dict[str, Any]) -> Dict[str, Any]:
    approval = metadata.get(APPROVAL_METADATA_KEY)
    return approval if isinstance(approval, dict) else {}


def _approval_refusal(approval: Dict[str, Any], row_id: Any) -> Optional[str]:
    """Why an approval that is present cannot be used, or None."""
    request_id = approval.get("approval_request_id")
    if not isinstance(request_id, str) or not request_id or request_id == row_id:
        return "it names no earlier request"
    approved_by = approval.get("approved_by")
    if not isinstance(approved_by, str) or not approved_by:
        return "it names no approver"
    return None


def _session_prefixes(approval: Dict[str, Any]) -> List[str]:
    prefixes = approval.get("session_prefixes") or []
    if not isinstance(prefixes, list) or not all(isinstance(p, str) for p in prefixes):
        logging.warning("ToolCallWorker: ignoring malformed session prefixes")
        return []
    return prefixes


INTERNAL_KIND_OAUTH_CALLBACK = "oauth_callback"
INTERNAL_KIND_HOLMES_LOGS = "holmes_logs"


def _validation_error_summary(e: ValidationError) -> str:
    # Field locations and messages only: the inputs may be OAuth secrets.
    parts = [
        f"{'.'.join(str(p) for p in err.get('loc', ())) or '<payload>'}: {err.get('msg')}"
        for err in e.errors(include_input=False, include_url=False)
    ]
    return "; ".join(parts)


def _internal_success(data: Any, elapsed_seconds: float) -> Dict[str, Any]:
    # Through serialize_tool_response so the size cap and gzip rules match
    # tool results; relay's existing inflate logic then applies unchanged.
    result = StructuredToolResult(
        status=StructuredToolResultStatus.SUCCESS,
        data=json.dumps(data, ensure_ascii=False),
    )
    return serialize_tool_response(result, elapsed_seconds)


# Saturation must persist continuously this long before the INFO line fires
# (mirrors worker.py's _SATURATION_LOG_AFTER_SECONDS; kept local to avoid a
# circular import — worker.py imports this module).
_SATURATION_LOG_AFTER_SECONDS = 60.0


class ToolCallWorker:
    """Claims and executes remote tool calls for this cluster.

    Lifecycle mirrors a conversation executor's claim loop, with its own
    notify event (woken by the 'pending_tool_calls' broadcast via
    RealtimeManager) and its own thread pool.
    """

    def __init__(self, dal: "SupabaseDal", config: "Config", holmes_id: str):
        self.dal = dal
        self.config = config
        self.holmes_id = holmes_id

        self._running = False
        self._notify_event = threading.Event()
        self._claim_thread: Optional[threading.Thread] = None
        self._pool: Optional[ThreadPoolExecutor] = None
        self._llm = None  # lazily created; used only for in-tool token counting
        self._realtime_connected = lambda: False

        # Count of tool calls currently submitted to / running in the pool, so
        # we only claim as many new rows as we have free capacity. Surplus
        # rows stay 'pending' for the next poll or another Holmes instance.
        self._active_lock = threading.Lock()
        self._active_count = 0
        # Saturation-transition logging (ROB-759): claiming used to be
        # skipped silently at full capacity, which looks identical to a dead
        # claim loop. Same debounced enter/exit scheme as ConversationExecutor
        # (see _note_saturation there): the INFO fires only after 60s of
        # CONTINUOUS saturation, so backlog churn (free→refill per completed
        # call) never flickers.
        self._saturated_since: Optional[float] = None
        self._saturation_logged = False

    # ---- lifecycle ----

    def start(self, realtime_connected_fn=None) -> None:
        if self._running:
            return
        self._running = True
        if realtime_connected_fn is not None:
            self._realtime_connected = realtime_connected_fn
        self._pool = ThreadPoolExecutor(
            max_workers=TOOL_CALLER_MAX_CONCURRENT,
            thread_name_prefix="tool-call-worker",
        )
        self._claim_thread = threading.Thread(
            target=self._claim_loop, daemon=True, name="tool-call-claim-loop"
        )
        self._claim_thread.start()
        logging.info(
            "ToolCallWorker started (holmes_id=%s, max_concurrent=%d)",
            self.holmes_id,
            TOOL_CALLER_MAX_CONCURRENT,
        )

    def stop(self) -> None:
        self._running = False
        self._notify_event.set()
        if self._claim_thread:
            self._claim_thread.join(timeout=5)
            self._claim_thread = None
        if self._pool:
            self._pool.shutdown(wait=False)
            self._pool = None

    def claim_pending_tool_calls(self) -> None:
        """Routing target for RealtimeWorker on 'pending_tool_calls'
        broadcasts. Non-blocking: wakes the claim loop."""
        self._notify_event.set()

    # ---- claim loop ----

    def _claim_loop(self) -> None:
        # Claim once on startup to drain anything pending before we
        # subscribed (or while we were down).
        self._try_claim_and_dispatch()
        while self._running:
            if self._realtime_connected():
                timeout = CONVERSATION_WORKER_POLL_INTERVAL_SECONDS_WITH_REALTIME
            else:
                timeout = CONVERSATION_WORKER_POLL_INTERVAL_SECONDS_WITHOUT_REALTIME
            self._notify_event.wait(timeout=timeout)
            if not self._running:
                break
            self._notify_event.clear()
            try:
                self._try_claim_and_dispatch()
            except Exception:
                logging.exception("Error in ToolCallWorker claim loop", exc_info=True)

    def _try_claim_and_dispatch(self) -> None:
        # Claim only as many tool calls as we have free pool slots. Surplus
        # rows stay 'pending' so another Holmes instance can claim them and so
        # we never hold more than TOOL_CALLER_MAX_CONCURRENT claimed + running.
        # As running tool calls finish, _execute_safe wakes this loop to
        # re-claim.
        with self._active_lock:
            free = TOOL_CALLER_MAX_CONCURRENT - self._active_count
        if free <= 0:
            now = time.monotonic()
            if self._saturated_since is None:
                self._saturated_since = now
            elif (
                not self._saturation_logged
                and now - self._saturated_since >= _SATURATION_LOG_AFTER_SECONDS
            ):
                self._saturation_logged = True
                logging.info(
                    "ToolCallWorker claim capacity saturated for %.0fs: all %d "
                    "slots in use; pending tool calls will not be claimed "
                    "until one finishes.",
                    now - self._saturated_since,
                    TOOL_CALLER_MAX_CONCURRENT,
                )
            return
        if self._saturation_logged:
            logging.info(
                "ToolCallWorker claim capacity available again (free=%d) "
                "after %.0fs saturated",
                free,
                time.monotonic() - (self._saturated_since or 0.0),
            )
        self._saturated_since = None
        self._saturation_logged = False
        # Check pool/running BEFORE claiming so we never claim rows we won't
        # submit; once claimed we dispatch every row (no mid-loop _running
        # check) so a racing stop() can't strand claimed rows until timeout.
        pool = self._pool
        if pool is None or not self._running:
            return
        claimed = self.dal.claim_n_pending_tool_calls(self.holmes_id, free)
        if not claimed:
            return
        logging.info(
            "ToolCallWorker: claimed %d tool call(s) (free slots=%d)",
            len(claimed),
            free,
        )
        for row in claimed:
            with self._active_lock:
                self._active_count += 1
            try:
                pool.submit(self._execute_safe, row)
            except RuntimeError:
                # Pool shut down between the claim and here (stop() raced).
                # The row stays 'running' and relay times it out → 'stopped'.
                with self._active_lock:
                    self._active_count -= 1
                logging.warning(
                    "ToolCallWorker: pool shut down; dropping claimed row %s",
                    row.get("id"),
                )
                return

    # ---- execution ----

    def _execute_safe(self, row: Dict[str, Any]) -> None:
        row_id = row.get("id")
        try:
            try:
                response = self._execute(row)
                status = RemoteToolCallStatus.COMPLETED
            except Exception as e:
                logging.exception(
                    "ToolCallWorker: unexpected failure executing %s", row_id
                )
                response = _error_response(f"executor failure: {e}")
                status = RemoteToolCallStatus.FAILED

            ok = self.dal.post_remote_tool_call_result(
                tool_call_id=row_id,
                assignee=self.holmes_id,
                status=status.value,
                tool_response=response,
            )
            if not ok:
                # Row was reassigned or stopped (relay timed out) — log and drop.
                logging.warning(
                    "ToolCallWorker: result for %s rejected (stale assignee or "
                    "terminal row); dropping",
                    row_id,
                )
        finally:
            # A pool slot is now free — drop the in-flight count and wake the
            # claim loop so it re-claims any surplus 'pending' tool calls.
            with self._active_lock:
                self._active_count -= 1
            self._notify_event.set()

    def _execute(self, row: Dict[str, Any]) -> Dict[str, Any]:
        tool_request = row.get("tool_request") or {}
        metadata = row.get("metadata") or {}
        kind = metadata.get("kind")
        if kind is not None:
            return self._execute_internal(kind, row)
        tool_name = tool_request.get("tool_name")
        tool_params = dict(tool_request.get("tool_params") or {})
        instance = tool_request.get("instance")

        # 1. Version guard: identical caller/executor versions only.
        source_version = metadata.get("source_version")
        my_version = get_version()
        if source_version != my_version:
            return _error_response(
                f"version mismatch caller={source_version} executor={my_version}"
            )

        if not tool_name:
            return _error_response("tool_request.tool_name is missing")

        # 2. Resolve + exposure checks (defense in depth vs publish-time filtering).
        executor = self._get_tool_executor()
        tool = executor.tools_by_name.get(tool_name)
        toolset = executor._tool_to_toolset.get(tool_name)
        if tool is None or toolset is None:
            return _error_response(f"unknown tool '{tool_name}' on this cluster")
        if toolset.is_core:
            return _error_response(
                f"tool '{tool_name}' belongs to internal toolset '{toolset.name}' "
                "and cannot run remotely"
            )
        if not getattr(tool, "remotely_callable", True):
            return _error_response(
                f"tool '{tool_name}' is not available for remote execution"
            )

        # Instance resolution: given -> must be exposed; omitted with exactly
        # one exposed instance -> default; omitted with several -> error.
        get_instances = getattr(toolset, "remote_exposed_instances", None)
        exposed = get_instances() if callable(get_instances) else None
        is_exposed = bool(exposed) if exposed is not None else toolset.expose_remotely
        if not is_exposed:
            return _error_response(
                f"toolset '{toolset.name}' is not exposed for remote execution"
            )
        if exposed is not None:
            instance = instance or tool_params.get("instance")
            if instance:
                if instance not in exposed:
                    return _error_response(
                        f"instance '{instance}' is not exposed on this cluster; "
                        f"exposed instances: {sorted(exposed)}"
                    )
                tool_params["instance"] = instance
            elif len(exposed) == 1:
                tool_params["instance"] = exposed[0]
            else:
                return _error_response(
                    "this toolset has several instances on this cluster; pass "
                    f"'instance' explicitly. Exposed instances: {sorted(exposed)}"
                )
        elif instance:
            return _error_response(
                f"tool '{tool_name}' does not support instances on this cluster"
            )

        tool_call_id = str(tool_request.get("tool_call_id") or row.get("id") or "")
        approval = _call_approval(metadata)
        user_approved = any(key in approval for key in _APPROVAL_KEYS)
        if user_approved:
            refusal = _approval_refusal(approval, row.get("id"))
            if refusal:
                logging.warning(
                    "ToolCallWorker: refusing approved call %s to '%s': %s",
                    row.get("id"),
                    tool_name,
                    refusal,
                )
                return _error_response(
                    f"the approval for '{tool_name}' is incomplete ({refusal}); "
                    "the tool was not run"
                )
        session_approved_prefixes = _session_prefixes(approval)

        # 4. Tool invocation context.
        context = ToolInvokeContext(
            tool_number=None,
            user_approved=user_approved,
            llm=self._get_llm(),
            max_token_count=int(tool_request.get("max_token_count")),
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            session_approved_prefixes=session_approved_prefixes,
            request_context={"user_id": row.get("user_id")},
        )

        started = time.monotonic()
        result = tool.invoke(tool_params, context)
        elapsed = time.monotonic() - started

        # 5. Handle approval-required status.
        if result.status == StructuredToolResultStatus.APPROVAL_REQUIRED:
            if user_approved:
                return _error_response(
                    "tool still requires approval after user approval "
                    "(internal error); refusing to re-request to avoid a loop",
                    invocation=result.invocation,
                )
            return {
                "status": StructuredToolResultStatus.APPROVAL_REQUIRED.value,
                "data": None,
                "compressed": False,
                "data_gz_b64": None,
                "images": None,
                "error": result.error,
                "return_code": result.return_code,
                "invocation": result.invocation,
                "elapsed_seconds": round(elapsed, 3),
                "executor_holmes_version": get_version(),
                "approval_params": tool_params,
            }

        # 6. Inline result, <=1MB uncompressed, gzip over 100k, images
        # inline within the cap, no files.
        return serialize_tool_response(result, elapsed, tool_call_id=tool_call_id)

    # ---- internal request kinds ----

    def _execute_internal(self, kind: Any, row: Dict[str, Any]) -> Dict[str, Any]:
        tool_request = row.get("tool_request") or {}
        payload = tool_request.get("payload")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return _error_response(
                f"internal request '{kind}': payload must be an object"
            )
        if kind == INTERNAL_KIND_OAUTH_CALLBACK:
            return self._execute_oauth_callback(row, payload)
        if kind == INTERNAL_KIND_HOLMES_LOGS:
            return self._execute_holmes_logs(payload)
        return _error_response(
            f"unknown internal request kind '{kind}'; supported kinds: "
            f"{INTERNAL_KIND_OAUTH_CALLBACK}, {INTERNAL_KIND_HOLMES_LOGS}"
        )

    def _execute_oauth_callback(
        self, row: Dict[str, Any], payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        user_id = row.get("user_id")
        if not user_id:
            # Tokens are stored per user; without one they would land on the
            # shared default user.
            return _error_response("oauth_callback: row has no user_id")
        fields = {k: v for k, v in payload.items() if k != "user_id"}
        sealed = fields.pop("sealed", None)
        if sealed is not None:
            try:
                fields.update(json.loads(open_sealed(sealed)))
            except Exception as e:
                return _error_response(
                    f"oauth_callback: cannot decrypt the payload: {type(e).__name__}"
                )
        try:
            request = OAuthCallbackRequest(**fields, user_id=user_id)
        except ValidationError as e:
            return _error_response(
                f"oauth_callback: invalid payload: {_validation_error_summary(e)}"
            )
        except TypeError as e:
            return _error_response(f"oauth_callback: invalid payload: {e}")

        logging.info(
            "ToolCallWorker: oauth_callback %s toolset=%s client_id=%s "
            "client_secret_present=%s code_present=%s code_verifier_present=%s",
            row.get("id"),
            request.toolset_name,
            request.client_id,
            bool(request.client_secret),
            bool(request.code),
            bool(request.code_verifier),
        )
        started = time.monotonic()
        try:
            response = handle_oauth_callback(request, self.config, self.dal)
        except OAuthConfigLookupError as e:
            logging.error(
                "oauth_callback config error for '%s': %s",
                request.toolset_name,
                e.detail,
            )
            return _error_response(f"OAuth config error: {e.detail}")
        except OAuthTokenExchangeError as e:
            logging.error(
                "oauth_callback token exchange failed for '%s': %s",
                request.toolset_name,
                e,
            )
            return _error_response(str(e))
        except Exception as e:
            logging.error(
                "oauth_callback failed for '%s'",
                request.toolset_name,
                exc_info=True,
            )
            return _error_response(f"OAuth callback failed: {e}")
        return _internal_success(response.model_dump(), time.monotonic() - started)

    def _execute_holmes_logs(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            request = HolmesLogsRequest(**payload)
        except (ValidationError, ValueError, TypeError) as e:
            detail = (
                _validation_error_summary(e)
                if isinstance(e, ValidationError)
                else str(e)
            )
            return _error_response(f"holmes_logs: invalid payload: {detail}")
        started = time.monotonic()
        data = get_holmes_logs(request)
        return _internal_success(data, time.monotonic() - started)

    # ---- helpers ----

    def _get_tool_executor(self):
        # Returns the server's cached executor, usually built by the toolset
        # sync at startup, so a call doesn't re-check prerequisites.
        return self.config.create_server_tool_executor(self.dal)

    def _get_llm(self):
        # The executor's own configured LLM: used only for in-tool token
        # counting (truncation heuristics). The caller-derived budget
        # (max_token_count) is wired separately through tool_request.
        if self._llm is None:
            self._llm = self.config._get_llm()
        return self._llm
