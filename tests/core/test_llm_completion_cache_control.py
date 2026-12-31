import json
from unittest.mock import patch

import httpx
import pytest
from litellm.types.utils import Choices, Message, ModelResponse, Usage

from holmes.core.llm import DefaultLLM


def _mock_model_response() -> ModelResponse:
    return ModelResponse(
        id="chatcmpl-test",
        choices=[
            Choices(
                index=0,
                message=Message(role="assistant", content="ok", tool_calls=None),
                finish_reason="stop",
            )
        ],
        model="test-model",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


def _make_llm(model: str) -> DefaultLLM:
    """Build a DefaultLLM bypassing __init__/check_llm so we can control self.model."""
    llm = DefaultLLM.__new__(DefaultLLM)
    llm.model = model
    llm.api_key = None
    llm.api_base = None
    llm.api_version = None
    llm.args = {}
    llm.tracer = None
    llm.name = None
    llm.is_robusta_model = False
    llm.max_context_size = None
    return llm


@pytest.fixture
def mock_completion():
    with patch("holmes.core.llm.litellm.completion") as mock:
        mock.return_value = _mock_model_response()
        yield mock


class TestCacheControlInjectionPoints:
    """Gemini rejects GenerateContent requests that combine CachedContent with
    system_instruction/tools/tool_config (the exact shape produced by litellm's
    cache_control_injection_points hook). The completion() helper must therefore
    skip that kwarg for Gemini and Vertex-AI Gemini routes while keeping it for
    every other provider that benefits from prompt caching (Anthropic, OpenAI,
    Bedrock, Azure, etc.).
    """

    @pytest.mark.parametrize(
        "model",
        [
            "gemini/gemini-3.1-pro-preview",
            "gemini/gemini-1.5-pro",
            "vertex_ai/gemini-2.0-flash",
            "vertex_ai_beta/gemini-2.5-pro",
        ],
    )
    def test_gemini_models_skip_cache_control(self, mock_completion, model):
        llm = _make_llm(model)
        llm.completion(messages=[{"role": "user", "content": "hi"}])
        kwargs = mock_completion.call_args.kwargs
        assert "cache_control_injection_points" not in kwargs, (
            f"cache_control_injection_points must not be sent to {model}; "
            "Gemini rejects CachedContent + system_instruction/tools/tool_config."
        )

    @pytest.mark.parametrize(
        "model",
        [
            "anthropic/claude-sonnet-4-5",
            "gpt-5.4",
            "openai/gpt-4o",
            "azure/gpt-4.1",
            "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
            "vertex_ai/claude-3-5-sonnet",
        ],
    )
    def test_non_gemini_models_keep_cache_control(self, mock_completion, model):
        llm = _make_llm(model)
        llm.completion(messages=[{"role": "user", "content": "hi"}])
        kwargs = mock_completion.call_args.kwargs
        assert kwargs.get("cache_control_injection_points") == [
            {"location": "message", "index": -1}
        ], f"cache_control_injection_points must be forwarded for {model}"

    def test_gemini_completion_still_forwards_messages_and_model(self, mock_completion):
        """Skipping the cache hint must not drop anything else from the call."""
        llm = _make_llm("gemini/gemini-3.1-pro-preview")
        messages = [{"role": "user", "content": "hello"}]
        llm.completion(messages=messages, temperature=0.3)
        kwargs = mock_completion.call_args.kwargs
        assert kwargs["model"] == "gemini/gemini-3.1-pro-preview"
        assert kwargs["messages"] == messages
        assert kwargs["temperature"] == 0.3


BASH_TOOL = {
    "type": "function",
    "function": {
        "name": "bash",
        "description": "Run a command",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
        },
    },
}


class TestOpenAIPromptCacheOptions:
    """litellm switches OpenAI's automatic prompt caching off when it gets a cache
    injection point for GPT-5.6 and later, so completion() asks for it explicitly."""

    @pytest.fixture(autouse=True)
    def no_custom_openai_endpoint(self, monkeypatch):
        for name in ("OPENAI_BASE_URL", "OPENAI_API_BASE"):
            monkeypatch.delenv(name, raising=False)

    @pytest.mark.parametrize("model", ["openai/gpt-6.1-terra", "gpt-6-luna"])
    def test_automatic_caching_is_requested(self, mock_completion, model):
        _make_llm(model).completion(messages=[{"role": "user", "content": "hi"}])
        assert mock_completion.call_args.kwargs["prompt_cache_options"] == {
            "mode": "implicit"
        }

    @pytest.mark.parametrize(
        "model",
        [
            "openai/gpt-5.4",
            "azure/gpt-6.1-terra",
            "anthropic/claude-sonnet-4-5",
            "gemini/gemini-3.1-pro-preview",
        ],
    )
    def test_not_sent_to_other_models(self, mock_completion, model):
        _make_llm(model).completion(messages=[{"role": "user", "content": "hi"}])
        assert "prompt_cache_options" not in mock_completion.call_args.kwargs

    def test_not_sent_to_openai_compatible_endpoints(self, mock_completion):
        llm = _make_llm("openai/gpt-6.1-terra")
        llm.api_base = "https://llm.example.com/v1"
        llm.completion(messages=[{"role": "user", "content": "hi"}])
        assert "prompt_cache_options" not in mock_completion.call_args.kwargs

    def test_model_args_take_precedence(self, mock_completion):
        llm = _make_llm("openai/gpt-6.1-terra")
        llm.args = {"prompt_cache_options": {"mode": "implicit", "ttl": "12h"}}
        llm.completion(messages=[{"role": "user", "content": "hi"}])
        assert mock_completion.call_args.kwargs["prompt_cache_options"] == {
            "mode": "implicit",
            "ttl": "12h",
        }

    def test_request_with_tools_reaches_openai_with_automatic_caching(
        self, monkeypatch
    ):
        """Checks the request on the wire, because litellm rewrites the parameters."""
        sent = []

        def send(_client, request, **_kwargs):
            sent.append(json.loads(request.content))
            body = {
                "id": "resp_1",
                "object": "response",
                "created_at": 1,
                "status": "completed",
                "model": "gpt-6.1-terra",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_1",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": "ok", "annotations": []}
                        ],
                    }
                ],
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
                "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
            }
            return httpx.Response(200, json=body, request=request)

        monkeypatch.setattr(httpx.Client, "send", send)
        llm = _make_llm("openai/gpt-6.1-terra")
        llm.api_key = "test-key"

        llm.completion(
            messages=[{"role": "user", "content": "hi"}],
            tools=[BASH_TOOL],
            tool_choice="auto",
            drop_params=True,
        )

        assert sent[0]["tools"]
        assert sent[0]["prompt_cache_options"] == {"mode": "implicit"}
