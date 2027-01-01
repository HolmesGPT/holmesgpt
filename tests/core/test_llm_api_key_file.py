"""``api_key_file``: a model's API key is read from a file for every request."""

from unittest.mock import MagicMock, patch

import pytest
import yaml
from litellm.types.utils import Choices, Message, ModelResponse

from holmes.config import Config
from holmes.core import llm as llm_module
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
