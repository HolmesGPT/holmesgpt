"""Tests for opting a model into the two-phase health check path.

Some OpenAI-compatible lanes (e.g. NVIDIA NIM, see issue #2829) cannot emit
tool calls while a JSON-schema ``response_format`` is active, so a health
check returns an immediate schema-shaped verdict without investigating. Those
models can opt into the two-phase path with ``custom_args.checks_two_phase:
true`` on their model entry, or globally with ``CHECKS_FORCE_TWO_PHASE=true``.
"""

import json
from unittest.mock import MagicMock

from litellm.types.utils import Choices, Message, ModelResponse, Usage

from holmes.checks import checks as checks_module
from holmes.checks.checks import CHECK_RESPONSE_FORMAT, _execute_ai_check
from holmes.checks.models import Check, CheckMode
from holmes.core.tool_calling_llm import LLMResult


def _make_check() -> Check:
    return Check(
        name="test-check",
        query="Are all pods running in the default namespace?",
        timeout=30,
        mode=CheckMode.MONITOR,
        destinations=[],
    )


def _make_two_phase_ai(model: str, custom_args=None) -> MagicMock:
    """Build an ``ai`` double whose two phases both return valid responses."""
    ai = MagicMock()
    ai.llm.model = model
    ai.llm.custom_args = custom_args or {}
    ai.call.return_value = LLMResult(
        result="All pods in the default namespace are Running.",
        tool_calls=[],
        num_llm_calls=2,
        messages=[{"role": "assistant", "content": "..."}],
        finish_reason="tool_calls",
        total_tokens=100,
        prompt_tokens=80,
        completion_tokens=20,
    )
    coerce_json = json.dumps({"passed": True, "rationale": "All pods are Running."})
    ai.llm.completion.return_value = ModelResponse(
        choices=[
            Choices(
                message=Message(role="assistant", content=coerce_json),
                finish_reason="stop",
            )
        ],
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    return ai


def _assert_two_phase(ai: MagicMock, result) -> None:
    # Phase 1: investigation without response_format.
    ai.call.assert_called_once()
    _, call_kwargs = ai.call.call_args
    assert "response_format" not in call_kwargs

    # Phase 2: tools-free structured call carries the response_format.
    ai.llm.completion.assert_called_once()
    completion_kwargs = ai.llm.completion.call_args.kwargs
    assert completion_kwargs["tools"] is None
    assert completion_kwargs["response_format"] == CHECK_RESPONSE_FORMAT

    assert json.loads(result.result) == {
        "passed": True,
        "rationale": "All pods are Running.",
    }
    assert result.total_tokens == 115


def test_checks_two_phase_custom_arg_enables_two_phase_for_non_gemini_model():
    ai = _make_two_phase_ai(
        "nvidia_nim/nvidia/nemotron-3.5-lightning-30b-a3b",
        {"checks_two_phase": True},
    )

    result = _execute_ai_check(_make_check(), ai)

    _assert_two_phase(ai, result)


def test_checks_two_phase_custom_arg_false_keeps_single_call():
    ai = MagicMock()
    ai.llm.model = "nvidia_nim/nvidia/nemotron-3.5-lightning-30b-a3b"
    ai.llm.custom_args = {"checks_two_phase": False}
    single = LLMResult(
        result=json.dumps({"passed": True, "rationale": "Healthy."}),
        tool_calls=[],
    )
    ai.call.return_value = single

    result = _execute_ai_check(_make_check(), ai)

    assert result is single
    _, call_kwargs = ai.call.call_args
    assert call_kwargs["response_format"] == CHECK_RESPONSE_FORMAT
    ai.llm.completion.assert_not_called()


def test_checks_force_two_phase_env_var_enables_two_phase(monkeypatch):
    monkeypatch.setattr(checks_module, "CHECKS_FORCE_TWO_PHASE", True)
    ai = _make_two_phase_ai("openai/some-model", {})

    result = _execute_ai_check(_make_check(), ai)

    _assert_two_phase(ai, result)


def test_gemini_stays_two_phase_when_flag_is_false():
    ai = _make_two_phase_ai("vertex_ai/gemini-2.5-pro", {"checks_two_phase": False})

    result = _execute_ai_check(_make_check(), ai)

    _assert_two_phase(ai, result)
