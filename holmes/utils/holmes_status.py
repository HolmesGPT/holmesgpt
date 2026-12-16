import json
import logging
import os
import threading
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from holmes import get_version  # type: ignore
from holmes.common.env_vars import (
    ENABLE_CONVERSATION_WORKER,
    CONVERSATION_WORKER_USE_REALTIME_BROADCAST,
)
from holmes.config import Config
from holmes.core.holmes_key import get_public_key
from holmes.core.supabase_dal import SupabaseDal

# Default in-pod path mounted by Kubernetes for every Pod with a service
# account token (the default). Used as the fallback when POD_NAMESPACE
# isn't wired up via the downward API.
_SERVICEACCOUNT_NAMESPACE_FILE = Path(
    "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
)


@lru_cache(maxsize=1)
def _detect_runner_namespace() -> Optional[str]:
    """Best-effort detection of the namespace the Holmes runner Pod is in.

    Order of preference:
        1. ``POD_NAMESPACE`` env var (set via the Kubernetes downward API:
           ``valueFrom.fieldRef.fieldPath: metadata.namespace``). Preferred
           because it's explicit and easy to override in tests.
        2. The service-account namespace file mounted by default into every
           Pod that has a service account token,
           ``/var/run/secrets/kubernetes.io/serviceaccount/namespace``.

    Returns ``None`` when neither is available — i.e. when Holmes runs
    outside Kubernetes (CLI / local dev). The caller should leave the
    field unset / ``None`` in that case rather than fabricate a value.

    Cached because the namespace is invariant for the lifetime of the
    process.
    """
    env_val = os.environ.get("POD_NAMESPACE")
    if env_val and env_val.strip():
        return env_val.strip()
    try:
        if _SERVICEACCOUNT_NAMESPACE_FILE.is_file():
            content = _SERVICEACCOUNT_NAMESPACE_FILE.read_text(encoding="utf-8").strip()
            if content:
                return content
    except OSError as exc:
        logging.debug(f"Failed to read service-account namespace file: {exc}")
    return None


@dataclass
class HolmesMetadata:
    is_robusta_ai_enabled: bool
    supports_additional_system_prompt: bool = True
    supports_realtime_conversations: bool = False
    requires_realtime_broadcast: bool = False
    namespace: Optional[str] = None
    # This agent reads `robusta_ai_disabled` from the platform's model catalog
    # and drops its Robusta-hosted models when the account has opted out. The
    # platform's settings page lists the agents whose heartbeat does not carry
    # a true value as the ones that cannot answer while the opt-out is on: an
    # older agent has no such key, and an agent that never reads the catalog
    # (see LLMModelRegistry.reads_robusta_catalog) says so with False.
    honors_robusta_ai_disabled: bool = False
    # The tool-call worker serves the platform UI's internal request kinds
    # "oauth_callback" and "holmes_logs". Older agents reject them as unknown
    # tools, so the UI checks these first. They follow
    # supports_realtime_conversations: the worker runs only on that path.
    supports_oauth_via_realtime: bool = False
    supports_holmes_logs: bool = False
    # X25519 public key (base64) the platform encrypts data for this Holmes with.
    holmes_public_key: Optional[str] = None
    # Per model (keyed like the `model` column): the context window and max
    # output Holmes runs it with, and where each came from (ModelLimits). A
    # "default" source means litellm's model map didn't know the model and the
    # config set no override, so Holmes is guessing. Older agents have no such
    # key, so the platform must read its absence as "unknown", not "ok".
    models_limits: Optional[Dict[str, Dict[str, Any]]] = None


def _get_models_limits(config: Config) -> Optional[Dict[str, Dict[str, Any]]]:
    """Best effort: a failed lookup must not stop the heartbeat, which also
    serves as the agent's liveness signal."""
    if not config.llm_model_registry:
        return None
    try:
        return {
            model_key: limits.model_dump()
            for model_key, limits in config.llm_model_registry.get_models_limits().items()
        }
    except Exception:
        logging.exception("Failed to resolve model limits for the Holmes status")
        return None


# Last realtime_available value passed to update_holmes_status_in_db. The
# periodic heartbeat (refresh_holmes_status) re-upserts with this value so it
# never clobbers supports_realtime_conversations after the worker verified it.
_last_realtime_available: bool = False
# Held from reading the flag to the upsert, so a heartbeat can't write back a
# value the realtime check replaced meanwhile.
_status_lock = threading.RLock()


def refresh_holmes_status(dal: SupabaseDal, config: Config) -> None:
    """Periodic heartbeat: re-upsert HolmesStatus so updated_at acts as a
    liveness signal (platform-mcp filters clusters on updated_at recency),
    preserving the last verified realtime flag."""
    with _status_lock:
        update_holmes_status_in_db(
            dal, config, realtime_available=_last_realtime_available
        )


def update_holmes_status_on_startup(
    dal: SupabaseDal, config: Config, realtime_worker_enabled: bool
) -> None:
    """First status write of a starting Holmes. Until its realtime check
    confirms or clears it, it keeps the realtime support the previous run
    advertised, so the platform keeps routing chats to it while it starts."""
    previous = (
        dal.get_holmes_status_metadata(config.cluster_name)
        if realtime_worker_enabled and config.cluster_name
        else None
    )
    update_holmes_status_in_db(
        dal,
        config,
        realtime_available=bool(
            previous and previous.get("supports_realtime_conversations")
        ),
    )


def update_holmes_status_in_db(
    dal: SupabaseDal,
    config: Config,
    realtime_available: bool = False,
):
    """
    Upsert the Holmes status row.

    The conversation-related metadata fields are ``False`` unless
    ``realtime_available`` is set: Supabase confirmed Realtime is enabled, or
    (at startup, see update_holmes_status_on_startup) the previous run did.
    """
    with _status_lock:
        _write_holmes_status(dal, config, realtime_available)


def _write_holmes_status(
    dal: SupabaseDal, config: Config, realtime_available: bool
) -> None:
    global _last_realtime_available
    _last_realtime_available = realtime_available

    logging.debug("Updating status of holmes")

    if not config.cluster_name:
        raise Exception(
            "Cluster name is missing in the configuration. Please ensure 'CLUSTER_NAME' is defined in the environment variables, "
            "or verify that a cluster name is provided in the Robusta configuration file."
        )

    if realtime_available:
        supports_realtime = bool(ENABLE_CONVERSATION_WORKER)
        requires_broadcast = bool(CONVERSATION_WORKER_USE_REALTIME_BROADCAST)
    else:
        supports_realtime = False
        requires_broadcast = False

    metadata = HolmesMetadata(
        is_robusta_ai_enabled=config.should_try_robusta_ai,
        supports_realtime_conversations=supports_realtime,
        requires_realtime_broadcast=requires_broadcast,
        namespace=_detect_runner_namespace(),
        honors_robusta_ai_disabled=config.llm_model_registry.reads_robusta_catalog(),
        supports_oauth_via_realtime=supports_realtime,
        supports_holmes_logs=supports_realtime,
        holmes_public_key=get_public_key(),
        models_limits=_get_models_limits(config),
    )

    dal.upsert_holmes_status(
        {
            "cluster_id": config.cluster_name,
            "model": json.dumps(config.get_models_list()),
            "version": get_version(),
            "metadata": json.dumps(asdict(metadata)),
        }
    )
