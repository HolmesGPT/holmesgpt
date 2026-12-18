import json
import logging
import os
import platform
import tempfile
from typing import Optional

# Recommended models for different providers
RECOMMENDED_OPENAI_MODEL = "gpt-4.1"
RECOMMENDED_ANTHROPIC_MODEL = "anthropic/claude-opus-4-1-20250805"

# Default user_id for CLI mode (no authenticated user)
DEFAULT_CLI_USER = "__no_user__"

# Default model for HolmesGPT
DEFAULT_MODEL = RECOMMENDED_OPENAI_MODEL
FALLBACK_CONTEXT_WINDOW_SIZE = (
    200000  # Fallback context window size if it can't be determined from the model
)


def load_bool(env_var, default: Optional[bool]) -> Optional[bool]:
    env_value = os.environ.get(env_var)
    if env_value is None:
        return default

    return json.loads(env_value.lower())


ENABLED_BY_DEFAULT_TOOLSETS = os.environ.get(
    "ENABLED_BY_DEFAULT_TOOLSETS", "kubernetes/core,kubernetes/logs,robusta,internet"
)
HOLMES_HOST = os.environ.get("HOLMES_HOST", "0.0.0.0")
HOLMES_PORT = int(os.environ.get("HOLMES_PORT", 5050))
# TLS: when both certfile and keyfile are set, the API server serves HTTPS instead
# of HTTP. HOLMES_SSL_CA_CERTS additionally enables mTLS (client-cert verification).
HOLMES_SSL_CERTFILE = os.environ.get("HOLMES_SSL_CERTFILE", "")
HOLMES_SSL_KEYFILE = os.environ.get("HOLMES_SSL_KEYFILE", "")
HOLMES_SSL_KEYFILE_PASSWORD = os.environ.get("HOLMES_SSL_KEYFILE_PASSWORD", "")
HOLMES_SSL_CA_CERTS = os.environ.get("HOLMES_SSL_CA_CERTS", "")
ROBUSTA_CONFIG_PATH = os.environ.get(
    "ROBUSTA_CONFIG_PATH", "/etc/robusta/config/active_playbooks.yaml"
)

ROBUSTA_ACCOUNT_ID = os.environ.get("ROBUSTA_ACCOUNT_ID", "")
STORE_URL = os.environ.get("STORE_URL", "")
STORE_API_KEY = os.environ.get("STORE_API_KEY", "")
STORE_EMAIL = os.environ.get("STORE_EMAIL", "")
STORE_PASSWORD = os.environ.get("STORE_PASSWORD", "")
ROBUSTA_AI = load_bool("ROBUSTA_AI", None)
LOAD_ALL_ROBUSTA_MODELS = load_bool("LOAD_ALL_ROBUSTA_MODELS", True)
ROBUSTA_API_ENDPOINT = os.environ.get("ROBUSTA_API_ENDPOINT", "https://api.robusta.dev")

LOG_PERFORMANCE = os.environ.get("LOG_PERFORMANCE", None)


AZURE_AD_TOKEN_AUTH = load_bool("AZURE_AD_TOKEN_AUTH", False)
# Override the default scope used when acquiring Entra ID tokens for Azure AI Foundry endpoints
# Default aligns with Azure Cognitive Services (Azure AI Foundry)
AZURE_COGNITIVE_SERVICES_SCOPE = os.environ.get(
    "AZURE_COGNITIVE_SERVICES_SCOPE",
    "https://cognitiveservices.azure.com/.default",
)

ENABLE_TELEMETRY = load_bool("ENABLE_TELEMETRY", False)
DEVELOPMENT_MODE = load_bool("DEVELOPMENT_MODE", False)
# When true, logs are emitted as JSON (one object per line) instead of the
# default colored text format. Useful for log scrapers like Filebeat. Matches
# the toggle used by the Robusta runner and relay. Defaults to false.
ENABLE_JSON_LOGS_FORMAT = load_bool("ENABLE_JSON_LOGS_FORMAT", False)
SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
SENTRY_TRACES_SAMPLE_RATE = float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "0.0"))

EXTRA_HEADERS = os.environ.get("EXTRA_HEADERS", "")
THINKING = os.environ.get("THINKING", "")
REASONING_EFFORT = os.environ.get("REASONING_EFFORT", "").strip().lower()


def _load_temperature() -> Optional[float]:
    # Set TEMPERATURE to an empty string / "none" / "null" to send NO temperature at
    # all. Required for models that reject the parameter (e.g. Anthropic Opus 4.7+:
    # "temperature is deprecated for this model"); LiteLLM's drop_params can't strip
    # it because the deprecation isn't in its static param metadata, so it must be
    # omitted at the source.
    raw = os.environ.get("TEMPERATURE", "0.00000001").strip()
    if raw.lower() in ("", "none", "null"):
        return None
    return float(raw)


TEMPERATURE = _load_temperature()

# Set default memory limit based on CPU architecture
# ARM architectures typically need more memory
_default_memory_limit = (
    1500 if platform.machine().lower() in ("arm64", "aarch64", "arm") else 800
)

_CGROUP_MEMORY_LIMIT_FILES = (
    "/sys/fs/cgroup/memory.max",  # cgroup v2
    "/sys/fs/cgroup/memory/memory.limit_in_bytes",  # cgroup v1
)
# cgroup v1 reports "no limit" as a number close to 2**63 instead of "max"
_CGROUP_UNLIMITED_THRESHOLD = 2**60


def _cgroup_memory_limit_mb(
    paths: tuple[str, ...] = _CGROUP_MEMORY_LIMIT_FILES,
) -> Optional[int]:
    """Memory limit of the container in MB, or None if there is none."""
    for path in paths:
        try:
            with open(path) as f:
                raw = f.read().strip()
        except OSError:
            continue
        if raw.isdigit() and int(raw) < _CGROUP_UNLIMITED_THRESHOLD:
            return int(raw) // (1024 * 1024)
        return None
    return None


def _load_tool_memory_limit_mb() -> int:
    if "TOOL_MEMORY_LIMIT_MB" in os.environ:
        return int(os.environ["TOOL_MEMORY_LIMIT_MB"])

    percent_raw = os.environ.get("TOOL_MEMORY_LIMIT_PERCENT")
    if percent_raw:
        try:
            percent = float(percent_raw)
        except ValueError:
            percent = 0.0  # unparseable input takes the out-of-range path below
        if not 0 < percent <= 100:
            logging.warning(
                f"Ignoring TOOL_MEMORY_LIMIT_PERCENT={percent_raw}: must be in (0, 100]"
            )
        else:
            container_limit_mb = _cgroup_memory_limit_mb()
            if container_limit_mb is None:
                logging.warning(
                    "TOOL_MEMORY_LIMIT_PERCENT is set but no container memory limit was found; "
                    f"using the default of {_default_memory_limit} MB"
                )
            else:
                return max(1, int(container_limit_mb * percent / 100))

    return _default_memory_limit


TOOL_MEMORY_LIMIT_MB = _load_tool_memory_limit_mb()

# Max tool calls the LLM can have running at the same time within one turn.
# Clamped to 1: ThreadPoolExecutor raises on max_workers <= 0.
TOOL_MAX_PARALLEL_CALLS = max(1, int(os.environ.get("TOOL_MAX_PARALLEL_CALLS", 16)))

STREAM_CHUNKS_PER_PARSE = int(
    os.environ.get("STREAM_CHUNKS_PER_PARSE", 80)
)  # Empirical value with 6~ parsing calls. Consider using larger value if LLM response is long as to reduce markdown to section calls.

USE_LEGACY_KUBERNETES_LOGS = load_bool("USE_LEGACY_KUBERNETES_LOGS", False)
KUBERNETES_LOGS_TIMEOUT_SECONDS = int(
    os.environ.get("KUBERNETES_LOGS_TIMEOUT_SECONDS", 60)
)

TOOL_CALL_SAFEGUARDS_ENABLED = load_bool("TOOL_CALL_SAFEGUARDS_ENABLED", True)
IS_OPENSHIFT = load_bool("IS_OPENSHIFT", False)

STRICT_TOOL_CALLS_ENABLED = not load_bool("HOLMES_DISABLE_STRICT_TOOL_CALLS", False)
TOOL_SCHEMA_NO_PARAM_OBJECT_IF_NO_PARAMS = load_bool(
    "TOOL_SCHEMA_NO_PARAM_OBJECT_IF_NO_PARAMS", False
)

MAX_OUTPUT_TOKEN_RESERVATION = int(
    os.environ.get("MAX_OUTPUT_TOKEN_RESERVATION", 16384)
)  # 16k

# When using the bash tool, setting BASH_TOOL_UNSAFE_ALLOW_ALL will skip any command validation and run any command requested by the LLM
BASH_TOOL_UNSAFE_ALLOW_ALL = load_bool("BASH_TOOL_UNSAFE_ALLOW_ALL", False)

LOG_LLM_USAGE_RESPONSE = load_bool("LOG_LLM_USAGE_RESPONSE", False)
TRACE_TOKEN_USAGE = load_bool("TRACE_TOKEN_USAGE", False)


MAX_GRAPH_POINTS = float(os.environ.get("MAX_GRAPH_POINTS", 300))
MAX_GRAPH_POINTS_HARD_LIMIT = float(
    os.environ.get("MAX_GRAPH_POINTS_HARD_LIMIT", MAX_GRAPH_POINTS * 2)
)

# Limit each tool response to N% of the total context window.
# Number between 0 and 100
# Setting to either 0 or any number above 100 disables the logic that limits tool response size
TOOL_MAX_ALLOCATED_CONTEXT_WINDOW_PCT = float(
    os.environ.get("TOOL_MAX_ALLOCATED_CONTEXT_WINDOW_PCT", 15)
)

# Absolute max tokens to allocate for a single tool response
TOOL_MAX_ALLOCATED_CONTEXT_WINDOW_TOKENS = int(
    os.environ.get("TOOL_MAX_ALLOCATED_CONTEXT_WINDOW_TOKENS", 25000)
)

MAX_EVIDENCE_DATA_CHARACTERS_BEFORE_TRUNCATION = int(
    os.environ.get("MAX_EVIDENCE_DATA_CHARACTERS_BEFORE_TRUNCATION", 3000)
)

ENABLE_CONVERSATION_HISTORY_COMPACTION = load_bool(
    "ENABLE_CONVERSATION_HISTORY_COMPACTION", default=True
)

DISABLE_PROMETHEUS_TOOLSET = load_bool("DISABLE_PROMETHEUS_TOOLSET", False)

RESET_REPEATED_TOOL_CALL_CHECK_AFTER_COMPACTION = load_bool(
    "RESET_REPEATED_TOOL_CALL_CHECK_AFTER_COMPACTION", True
)

SSE_READ_TIMEOUT = float(os.environ.get("SSE_READ_TIMEOUT", "120"))

MCP_TOOL_CALL_TIMEOUT_SEC = float(
    os.environ.get("MCP_TOOL_CALL_TIMEOUT_SEC", SSE_READ_TIMEOUT)
)

LLM_REQUEST_TIMEOUT = float(os.environ.get("LLM_REQUEST_TIMEOUT", "600"))
LITELLM_COST_MAP_REFRESH_INTERVAL_SECONDS = int(
    os.environ.get("LITELLM_COST_MAP_REFRESH_INTERVAL_SECONDS", str(24 * 60 * 60))
)

# Max time one LLM call may spend backing off from rate-limit / overloaded /
# 503 errors before the error is raised. 0 disables these retries.
LLM_RATE_LIMIT_MAX_WAIT_SECONDS = float(
    os.environ.get("LLM_RATE_LIMIT_MAX_WAIT_SECONDS", "30")
)

# Extra message fields to strip before sending messages to the provider API.
# Comma-separated. Set this if a provider rejects a field with an error like:
#   "messages.N.<field>: Extra inputs are not permitted"
# Example: LLM_EXTRA_STRIP_MESSAGE_FIELDS="provider_specific_fields,reasoning_content"
LLM_EXTRA_STRIP_MESSAGE_FIELDS = frozenset(
    f.strip()
    for f in os.environ.get("LLM_EXTRA_STRIP_MESSAGE_FIELDS", "").split(",")
    if f.strip()
)

ENABLE_CONNECTION_KEEPALIVE = load_bool("ENABLE_CONNECTION_KEEPALIVE", False)
ENABLE_CHAT_API_TOOL_APPROVAL = load_bool("ENABLE_CHAT_API_TOOL_APPROVAL", False)
KEEPALIVE_IDLE = int(os.environ.get("KEEPALIVE_IDLE", 2))
KEEPALIVE_INTVL = int(os.environ.get("KEEPALIVE_INTVL", 2))
KEEPALIVE_CNT = int(os.environ.get("KEEPALIVE_CNT", 5))

# Controls whether scheduled prompts executor runs at startup (defaults to on)
ENABLED_SCHEDULED_PROMPTS = load_bool("ENABLED_SCHEDULED_PROMPTS", True)
# Polling interval in seconds for accounts with active scheduled prompts (defaults to 60 seconds)
SCHEDULED_PROMPTS_ACTIVE_POLL_INTERVAL_SECONDS = int(
    os.environ.get("SCHEDULED_PROMPTS_ACTIVE_POLL_INTERVAL_SECONDS", 60)
)
# Polling interval in seconds for accounts without scheduled prompts (defaults to 15 minutes)
SCHEDULED_PROMPTS_INACTIVE_POLL_INTERVAL_SECONDS = int(
    os.environ.get("SCHEDULED_PROMPTS_INACTIVE_POLL_INTERVAL_SECONDS", 900)
)
# Heartbeat interval in seconds for updating scheduled prompt run status during execution
SCHEDULED_PROMPTS_HEARTBEAT_INTERVAL_SECONDS = int(
    os.environ.get("SCHEDULED_PROMPTS_HEARTBEAT_INTERVAL_SECONDS", 60)
)
# for embedds
ROBUSTA_UI_DOMAIN = os.environ.get(
    "ROBUSTA_UI_DOMAIN",
    "https://platform.robusta.dev",
)
# Periodic refresh interval for toolset status in server mode (in seconds)
# Set to 0 to disable periodic refresh
TOOLSET_STATUS_REFRESH_INTERVAL_SECONDS = int(
    os.environ.get("TOOLSET_STATUS_REFRESH_INTERVAL_SECONDS", 300)
)
# Backoff schedule (seconds) for retrying failed MCP servers before falling
# back to TOOLSET_STATUS_REFRESH_INTERVAL_SECONDS.
MCP_RETRY_BACKOFF_SCHEDULE = [30, 60, 120]

# Filesystem storage for large tool results
HOLMES_TOOL_RESULT_STORAGE_PATH = os.environ.get(
    "HOLMES_TOOL_RESULT_STORAGE_PATH", os.path.join(tempfile.gettempdir(), ".holmes")
)

# Conversation Worker (M2)
ENABLE_CONVERSATION_WORKER = load_bool("ENABLE_CONVERSATION_WORKER", True)
# Size of a conversation executor whose name has no built-in default; 'manual'
# and 'auto' are sized from account settings / their built-ins instead (see
# holmes/core/conversations_worker/sizing.py).
CONVERSATION_WORKER_MAX_CONCURRENT = int(
    os.environ.get("CONVERSATION_WORKER_MAX_CONCURRENT", 5)
)
# An in-flight conversation holding its executor slot longer than this is
# considered stuck and triggers a WARNING while claiming is blocked at full
# capacity (ROB-759). Long-running conversations are legitimate, so the
# default is deliberately generous; local/dev stacks set it much lower.
CONVERSATION_WORKER_SLOT_STUCK_WARN_SECONDS = float(
    os.environ.get("CONVERSATION_WORKER_SLOT_STUCK_WARN_SECONDS", 1800)
)

# Remote tool execution (cross-cluster tool calls via relay's platform-mcp).
# Tool calls run in their own pool so they never compete with user chats.
TOOL_CALLER_MAX_CONCURRENT = int(os.environ.get("TOOL_CALLER_MAX_CONCURRENT", 10))
# Hard cap on the uncompressed serialized tool result returned to the caller.
REMOTE_TOOL_RESULT_MAX_BYTES = int(
    os.environ.get("REMOTE_TOOL_RESULT_MAX_BYTES", 1024 * 1024)
)
# Holmes's own logs for the platform UI (the holmes_logs internal request).
HOLMES_LOGS_DEFAULT_TAIL_LINES = int(os.environ.get("HOLMES_LOGS_DEFAULT_TAIL_LINES", 500))
HOLMES_LOGS_MAX_TAIL_LINES = int(os.environ.get("HOLMES_LOGS_MAX_TAIL_LINES", 5000))
# Results whose data exceeds this many chars are stored gzip+base64 in the DB
# (relay inflates before replying, callers always see plain text).
REMOTE_TOOL_RESULT_COMPRESS_THRESHOLD_CHARS = int(
    os.environ.get("REMOTE_TOOL_RESULT_COMPRESS_THRESHOLD_CHARS", 100_000)
)
# Only used when realtime is disabled or disconnected. When realtime is enabled
# and connected, Holmes relies on Postgres Changes notifications and does not
# poll.
CONVERSATION_WORKER_POLL_INTERVAL_SECONDS_WITHOUT_REALTIME = int(
    os.environ.get("CONVERSATION_WORKER_POLL_INTERVAL_SECONDS_WITHOUT_REALTIME", 30)
)
# Safety-net poll interval when realtime IS connected. Supabase Realtime
# has at-most-once delivery, so this caps the maximum latency for a missed
# broadcast/pgchanges notification.
CONVERSATION_WORKER_POLL_INTERVAL_SECONDS_WITH_REALTIME = int(
    os.environ.get("CONVERSATION_WORKER_POLL_INTERVAL_SECONDS_WITH_REALTIME", 300)
)
CONVERSATION_WORKER_EVENT_BATCH_INTERVAL_SECONDS = float(
    os.environ.get("CONVERSATION_WORKER_EVENT_BATCH_INTERVAL_SECONDS", 1.0)
)
CONVERSATION_WORKER_REALTIME_RECONNECT_MAX_SECONDS = int(
    os.environ.get("CONVERSATION_WORKER_REALTIME_RECONNECT_MAX_SECONDS", 120)
)
CONVERSATION_WORKER_REALTIME_ENABLED = load_bool(
    "CONVERSATION_WORKER_REALTIME_ENABLED", True
)
CONVERSATION_WORKER_AUTH_REFRESH_INTERVAL_SECONDS = float(
    os.environ.get("CONVERSATION_WORKER_AUTH_REFRESH_INTERVAL_SECONDS", 60)
)
# Upper bound on how long a silently-dead realtime WebSocket can go undetected.
# The realtime library can leave a stale connection in place when the server
# closes the socket cleanly (ConnectionClosedOK) — _listen_task exits, no
# auto-reconnect fires, and is_connected still reports True. We re-evaluate
# liveness every tick and trigger a full reconnect on any failure signal.
CONVERSATION_WORKER_REALTIME_HEALTH_TICK_SECONDS = float(
    os.environ.get("CONVERSATION_WORKER_REALTIME_HEALTH_TICK_SECONDS", 5)
)
# When True (default), Holmes subscribes to a Broadcast channel
# (holmes:submit:{account_id}:{cluster_id}) to detect new pending
# conversations — the initiator (Frontend/Relay) must send a broadcast
# after creating the conversation.  Avoids WAL replication overhead at scale.
# When False, Holmes subscribes to Postgres Changes on the
# Conversations table instead (no initiator action needed beyond the RPC).
CONVERSATION_WORKER_USE_REALTIME_BROADCAST = load_bool(
    "CONVERSATION_WORKER_USE_REALTIME_BROADCAST", True
)
# Initial backoff (seconds) when checking is_realtime_enabled() RPC fails
# due to connectivity issues. The verifier doubles this on each retry up
# to CONVERSATION_WORKER_REALTIME_VERIFY_MAX_BACKOFF_SECONDS.
CONVERSATION_WORKER_REALTIME_VERIFY_INITIAL_BACKOFF_SECONDS = float(
    os.environ.get(
        "CONVERSATION_WORKER_REALTIME_VERIFY_INITIAL_BACKOFF_SECONDS", 5.0
    )
)
CONVERSATION_WORKER_REALTIME_VERIFY_MAX_BACKOFF_SECONDS = float(
    os.environ.get("CONVERSATION_WORKER_REALTIME_VERIFY_MAX_BACKOFF_SECONDS", 120.0)
)
