"""HolmesStatus heartbeat capability flags for the platform UI's internal
request kinds (oauth_callback / holmes_logs)."""

import json
import threading
from dataclasses import asdict
from unittest.mock import MagicMock, patch

import pytest

from holmes.core.llm import ModelLimits
from holmes.utils import holmes_status
from holmes.utils.holmes_status import (
    HolmesMetadata,
    refresh_holmes_status,
    update_holmes_status_in_db,
    update_holmes_status_on_startup,
)
from tests.core.test_holmes_key import PUBLIC_KEY


def _config():
    config = MagicMock()
    config.cluster_name = "c1"
    config.should_try_robusta_ai = False
    config.get_models_list.return_value = ["m"]
    config.llm_model_registry.reads_robusta_catalog.return_value = False
    return config


def _published_metadata(realtime_available):
    dal = MagicMock()
    with patch("holmes.utils.holmes_status.ENABLE_CONVERSATION_WORKER", True), patch(
        "holmes.utils.holmes_status._detect_runner_namespace", return_value="ns"
    ):
        update_holmes_status_in_db(dal, _config(), realtime_available=realtime_available)
    return json.loads(dal.upsert_holmes_status.call_args[0][0]["metadata"])


def test_flags_published_once_realtime_verified():
    metadata = _published_metadata(realtime_available=True)
    assert metadata["supports_realtime_conversations"] is True
    assert metadata["supports_oauth_via_realtime"] is True
    assert metadata["supports_holmes_logs"] is True


def test_flags_off_until_realtime_verified():
    # The worker serving these kinds runs only on the realtime path, so the
    # UI must not route to an agent that would never claim the row.
    metadata = _published_metadata(realtime_available=False)
    assert metadata["supports_oauth_via_realtime"] is False
    assert metadata["supports_holmes_logs"] is False


def test_flags_off_when_conversation_worker_disabled():
    dal = MagicMock()
    with patch("holmes.utils.holmes_status.ENABLE_CONVERSATION_WORKER", False), patch(
        "holmes.utils.holmes_status._detect_runner_namespace", return_value=None
    ):
        update_holmes_status_in_db(dal, _config(), realtime_available=True)
    metadata = json.loads(dal.upsert_holmes_status.call_args[0][0]["metadata"])
    assert metadata["supports_oauth_via_realtime"] is False
    assert metadata["supports_holmes_logs"] is False


def test_metadata_keys_are_additive():
    keys = set(asdict(HolmesMetadata(is_robusta_ai_enabled=False)))
    assert {
        "is_robusta_ai_enabled",
        "supports_additional_system_prompt",
        "supports_realtime_conversations",
        "requires_realtime_broadcast",
        "namespace",
        "honors_robusta_ai_disabled",
        "supports_oauth_via_realtime",
        "supports_holmes_logs",
        "holmes_public_key",
        "models_limits",
    } == keys


def test_models_limits_published_per_model():
    config = _config()
    config.llm_model_registry.get_models_limits.return_value = {
        "m": ModelLimits(
            context_window=200000,
            context_window_source="default",
            max_output_tokens=64000,
            max_output_tokens_source="default",
        )
    }
    dal = MagicMock()
    update_holmes_status_in_db(dal, config)
    metadata = json.loads(dal.upsert_holmes_status.call_args[0][0]["metadata"])
    assert metadata["models_limits"] == {
        "m": {
            "context_window": 200000,
            "context_window_source": "default",
            "max_output_tokens": 64000,
            "max_output_tokens_source": "default",
        }
    }


def test_models_limits_failure_does_not_stop_heartbeat():
    config = _config()
    config.llm_model_registry.get_models_limits.side_effect = RuntimeError("boom")
    dal = MagicMock()
    update_holmes_status_in_db(dal, config)
    metadata = json.loads(dal.upsert_holmes_status.call_args[0][0]["metadata"])
    assert metadata["models_limits"] is None


def test_public_key_published_from_the_signing_key():
    with patch(
        "holmes.config.Config.get_robusta_global_config_value",
        return_value="test-signing-key",
    ):
        metadata = _published_metadata(realtime_available=True)
    assert metadata["holmes_public_key"] == PUBLIC_KEY


def _startup_metadata(previous, realtime_worker_enabled=True):
    dal = MagicMock()
    dal.get_holmes_status_metadata.return_value = previous
    with patch("holmes.utils.holmes_status.ENABLE_CONVERSATION_WORKER", True), patch(
        "holmes.utils.holmes_status._detect_runner_namespace", return_value="ns"
    ):
        update_holmes_status_on_startup(
            dal, _config(), realtime_worker_enabled=realtime_worker_enabled
        )
    return dal, json.loads(dal.upsert_holmes_status.call_args[0][0]["metadata"])


def test_startup_keeps_the_realtime_support_the_previous_run_advertised():
    dal, metadata = _startup_metadata({"supports_realtime_conversations": True})
    dal.get_holmes_status_metadata.assert_called_once_with("c1")
    assert metadata["supports_realtime_conversations"] is True
    assert metadata["supports_oauth_via_realtime"] is True
    assert metadata["supports_holmes_logs"] is True


@pytest.mark.parametrize(
    "previous",
    [
        pytest.param(None, id="no-previous-row"),
        pytest.param({}, id="older-holmes"),
        pytest.param({"supports_realtime_conversations": False}, id="not-realtime"),
    ],
)
def test_startup_without_previous_realtime_support_starts_with_flags_off(previous):
    _, metadata = _startup_metadata(previous)
    assert metadata["supports_realtime_conversations"] is False
    assert metadata["supports_oauth_via_realtime"] is False


def test_startup_without_the_realtime_worker_does_not_read_the_previous_row():
    dal, metadata = _startup_metadata(
        {"supports_realtime_conversations": True}, realtime_worker_enabled=False
    )
    dal.get_holmes_status_metadata.assert_not_called()
    assert metadata["supports_realtime_conversations"] is False


def test_startup_without_cluster_name_fails_before_reading():
    dal = MagicMock()
    config = _config()
    config.cluster_name = None
    with pytest.raises(Exception, match="Cluster name is missing"):
        update_holmes_status_on_startup(dal, config, realtime_worker_enabled=True)
    dal.get_holmes_status_metadata.assert_not_called()
    dal.upsert_holmes_status.assert_not_called()


def test_heartbeat_after_startup_keeps_the_kept_flags():
    _startup_metadata({"supports_realtime_conversations": True})
    dal = MagicMock()
    try:
        with patch(
            "holmes.utils.holmes_status.ENABLE_CONVERSATION_WORKER", True
        ), patch(
            "holmes.utils.holmes_status._detect_runner_namespace", return_value=None
        ):
            refresh_holmes_status(dal, _config())
        metadata = json.loads(dal.upsert_holmes_status.call_args[0][0]["metadata"])
        assert metadata["supports_realtime_conversations"] is True
    finally:
        holmes_status._last_realtime_available = False


def test_heartbeat_does_not_restore_a_flag_cleared_while_it_runs():
    """The realtime check clears the flag between the heartbeat reading it and
    writing it: the last write must still be the cleared value."""
    holmes_status._last_realtime_available = True
    written = []
    dal = MagicMock()
    dal.upsert_holmes_status.side_effect = lambda row: written.append(
        json.loads(row["metadata"])["supports_realtime_conversations"]
    )
    real_update = holmes_status.update_holmes_status_in_db
    clear = threading.Thread(
        target=real_update, args=(dal, _config()), kwargs={"realtime_available": False}
    )

    def heartbeat_write(*args, **kwargs):
        clear.start()
        clear.join(timeout=0.5)
        real_update(*args, **kwargs)

    try:
        with patch(
            "holmes.utils.holmes_status.ENABLE_CONVERSATION_WORKER", True
        ), patch(
            "holmes.utils.holmes_status._detect_runner_namespace", return_value=None
        ), patch(
            "holmes.utils.holmes_status.update_holmes_status_in_db",
            side_effect=heartbeat_write,
        ):
            refresh_holmes_status(dal, _config())
            clear.join(timeout=5)
        assert written == [True, False]
        assert holmes_status._last_realtime_available is False
    finally:
        holmes_status._last_realtime_available = False
