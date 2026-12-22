import json
import logging
import uuid
import warnings
from io import StringIO

import httpx
import litellm
import openai
import pytest
from urllib3.exceptions import InsecureRequestWarning

from holmes.utils.log import (
    QUIET_LOGGER_LEVELS,
    EndpointFilter,
    build_json_formatter,
    suppress_noisy_third_party_logs,
)


def test_build_json_formatter_emits_valid_json():
    buffer = StringIO()
    handler = logging.StreamHandler(buffer)
    handler.setFormatter(build_json_formatter())

    logger = logging.getLogger("holmes.test.json")
    logger.propagate = False
    logger.setLevel(logging.INFO)
    logger.handlers = [handler]

    logger.info("hello json")

    line = buffer.getvalue().strip().splitlines()[-1]
    payload = json.loads(line)
    assert payload["message"] == "hello json"
    # levelname is renamed to severity to match the other Robusta services.
    assert payload["severity"] == "INFO"
    assert payload["name"] == "holmes.test.json"


def test_endpoint_filter_drops_matching_path():
    filt = EndpointFilter(path="/healthz")
    healthz = logging.LogRecord("x", logging.INFO, "x", 0, "GET /healthz 200", None, None)
    other = logging.LogRecord("x", logging.INFO, "x", 0, "GET /api/chat 200", None, None)
    assert filt.filter(healthz) is False
    assert filt.filter(other) is True


@pytest.fixture
def quiet_loggers_restored():
    """Restore the logger levels and warning filters suppress_noisy_third_party_logs changes."""
    loggers = [logging.getLogger(name) for name in QUIET_LOGGER_LEVELS]
    saved_levels = [lg.level for lg in loggers]
    with warnings.catch_warnings():
        yield loggers
    for lg, level in zip(loggers, saved_levels):
        lg.setLevel(level)


def test_suppress_noisy_third_party_logs_quiets_mcp_client_info(quiet_loggers_restored):
    suppress_noisy_third_party_logs()

    # "Received session ID" / "Negotiated protocol version" are INFO on this logger.
    streamable_http = logging.getLogger("mcp.client.streamable_http")
    assert streamable_http.getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("httpx").level == logging.WARNING


def test_suppress_noisy_third_party_logs_keeps_a_stricter_root_level(
    caplog, quiet_loggers_restored
):
    caplog.set_level(logging.ERROR)
    suppress_noisy_third_party_logs()
    assert {lg.level for lg in quiet_loggers_restored} == {logging.ERROR}


def test_suppress_noisy_third_party_logs_warns_once_per_insecure_host(
    quiet_loggers_restored,
):
    # Python's "once" registry is process-wide, so use hosts no other test warned about.
    host_a, host_b = f"a-{uuid.uuid4().hex}.example", f"b-{uuid.uuid4().hex}.example"

    with warnings.catch_warnings(record=True) as caught:
        # urllib3 registers an "always" filter for these on import.
        warnings.simplefilter("always", InsecureRequestWarning)
        suppress_noisy_third_party_logs()
        for host in [host_a, host_a, host_b, host_a, host_b]:
            warnings.warn(
                f"Unverified HTTPS request is being made to host '{host}'.",
                InsecureRequestWarning,
            )

    assert [str(w.message) for w in caught] == [
        f"Unverified HTTPS request is being made to host '{host_a}'.",
        f"Unverified HTTPS request is being made to host '{host_b}'.",
    ]


@pytest.fixture
def debug_logging(caplog, quiet_loggers_restored):
    """Root logging at DEBUG, as LOG_LEVEL=DEBUG gives the server, with the loggers
    suppress_noisy_third_party_logs sets unset as in a fresh process."""
    for lg in quiet_loggers_restored:
        lg.setLevel(logging.NOTSET)
    caplog.set_level(logging.DEBUG)
    return caplog


def _litellm_completion() -> None:
    litellm.completion(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "prompt-marker-litellm"}],
        mock_response="ok",
    )


def _openai_completion() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "x",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    client = openai.OpenAI(
        api_key="test",
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
    )
    client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": "prompt-marker-openai"}],
    )


@pytest.mark.parametrize(
    "call, marker",
    [
        (_litellm_completion, "prompt-marker-litellm"),
        (_openai_completion, "prompt-marker-openai"),
    ],
)
def test_debug_logging_leaves_out_llm_request_bodies(debug_logging, call, marker):
    suppress_noisy_third_party_logs()
    call()
    assert marker not in debug_logging.text


def test_debug_logging_keeps_the_litellm_model_line(debug_logging):
    suppress_noisy_third_party_logs()
    _litellm_completion()
    assert "LiteLLM completion() model= gpt-4o-mini" in debug_logging.text
