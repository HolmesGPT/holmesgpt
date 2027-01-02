"""``api_key_file``: a model's API key is read from a file for every request."""

from unittest.mock import MagicMock, patch

import httpx
import litellm
import pytest
import yaml
from litellm.types.utils import Choices, Message, ModelResponse

from holmes.config import Config
from holmes.core import llm as llm_module
from holmes.core import llm_rate_limit
from holmes.core.llm import LLMModelRegistry, ModelEntry

MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "token"
    path.write_text("first-key\n")
    return path


@pytest.fixture
def llm(key_file, tmp_path, monkeypatch):
    """The LLM Holmes builds from a model list entry that has api_key_file."""
    # litellm's own fallback when no key is passed: it must never be used here.
    monkeypatch.setenv("OPENAI_API_KEY", "key-of-another-provider")
    model_list = tmp_path / "model_list.yaml"
    model_list.write_text(
        yaml.safe_dump(
            {
                "gateway": {
                    "model": "openai/my-model",
                    "api_base": "http://llm-gateway.example.svc/v1",
                    "api_key_file": str(key_file),
                }
            }
        )
    )
    monkeypatch.setattr(llm_module, "MODEL_LIST_FILE_LOCATION", str(model_list))
    config = Config(model="gateway")
    config._llm_model_registry = LLMModelRegistry(config, MagicMock(enabled=False))
    return config._get_llm("gateway")


@pytest.fixture
def completion():
    response = ModelResponse(
        choices=[Choices(message=Message(role="assistant", content="ok"))]
    )
    with patch("litellm.completion", return_value=response) as mock:
        yield mock


def test_replaced_key_is_used_by_the_next_request(llm, key_file, completion):
    llm.completion(messages=MESSAGES)
    key_file.write_text("second-key\n")
    llm.completion(messages=MESSAGES)

    sent = [call.kwargs["api_key"] for call in completion.call_args_list]
    assert sent == ["first-key", "second-key"]


def test_path_is_not_forwarded_to_the_provider(llm, key_file, completion):
    llm.completion(messages=MESSAGES)

    assert "api_key_file" not in completion.call_args.kwargs
    assert str(key_file) not in str(completion.call_args)


def test_api_key_and_api_key_file_together_are_rejected():
    with pytest.raises(ValueError, match="not both") as error:
        ModelEntry.load_from_dict(
            {
                "model": "openai/my-model",
                "api_key": "secret-key",
                "api_key_file": "/var/run/secrets/token",
            }
        )

    assert "secret-key" not in str(error.value)


def test_key_rotation_during_rate_limit_retry(llm, key_file, completion, monkeypatch):
    response = completion.return_value
    completion.side_effect = [
        litellm.RateLimitError(
            message="Rate limit reached",
            llm_provider="openai",
            model="my-model",
            response=httpx.Response(429, headers={"Retry-After": "1"}),
        ),
        response,
    ]
    sleeps = []

    def rotate_during_backoff(seconds):
        sleeps.append(seconds)
        key_file.write_text("second-key\n")

    monkeypatch.setattr(llm_rate_limit.time, "sleep", rotate_during_backoff)

    llm.completion(messages=MESSAGES)

    assert len(sleeps) == 1
    assert sleeps[0] > 0
    assert [call.kwargs["api_key"] for call in completion.call_args_list] == [
        "first-key",
        "second-key",
    ]


@pytest.mark.parametrize(
    "contents", ["key-without-newline", " \tkey-without-newline\r\n "]
)
def test_key_whitespace_is_trimmed(llm, key_file, completion, contents):
    key_file.write_text(contents)

    llm.completion(messages=MESSAGES)

    assert completion.call_args.kwargs["api_key"] == "key-without-newline"


@pytest.mark.parametrize(
    ("contents", "error"),
    [
        (None, "Could not read"),
        (b"", "is empty"),
        (b" \t\r\n", "is empty"),
        (b"synthetic-secret-\xff", "not valid UTF-8"),
    ],
    ids=["missing", "empty", "whitespace-only", "invalid-utf8"],
)
def test_invalid_key_file_does_not_fall_back_to_environment(
    llm, key_file, completion, contents, error
):
    if contents is None:
        key_file.unlink()
    else:
        key_file.write_bytes(contents)

    with pytest.raises(ValueError, match=error) as exc:
        llm.completion(messages=MESSAGES)

    completion.assert_not_called()
    assert "synthetic-secret" not in str(exc.value)
    assert "key-of-another-provider" not in str(exc.value)


def test_unreadable_key_file_does_not_call_provider(llm, completion):
    with patch("builtins.open", side_effect=PermissionError(13, "Permission denied")):
        with pytest.raises(ValueError, match="Could not read.*Permission denied"):
            llm.completion(messages=MESSAGES)

    completion.assert_not_called()


def test_missing_key_file_during_retry_stops_before_next_provider_call(
    llm, key_file, completion, monkeypatch
):
    completion.side_effect = litellm.RateLimitError(
        message="Rate limit reached",
        llm_provider="openai",
        model="my-model",
        response=httpx.Response(429, headers={"Retry-After": "1"}),
    )
    monkeypatch.setattr(llm_rate_limit.time, "sleep", lambda seconds: key_file.unlink())

    with pytest.raises(ValueError, match="Could not read"):
        llm.completion(messages=MESSAGES)

    completion.assert_called_once()
    assert completion.call_args.kwargs["api_key"] == "first-key"
