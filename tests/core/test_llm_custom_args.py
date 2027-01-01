from unittest.mock import patch

from holmes.core.llm import DefaultLLM


def test_custom_args_are_kept_on_the_llm_and_removed_from_litellm_args():
    """custom_args must not reach litellm completion(), but the opt-in flags
    inside it (e.g. checks_two_phase) stay readable on the LLM instance."""
    with patch.object(DefaultLLM, "check_llm"):
        llm = DefaultLLM(
            model="openai/gpt-4o",
            api_key="test-key",
            args={
                "custom_args": {
                    "checks_two_phase": True,
                    "max_context_size": 128000,
                }
            },
        )

    assert llm.custom_args == {"checks_two_phase": True, "max_context_size": 128000}
    assert llm.max_context_size == 128000
    assert "custom_args" not in llm.args


def test_custom_args_defaults_to_an_empty_dict():
    with patch.object(DefaultLLM, "check_llm"):
        llm = DefaultLLM(model="openai/gpt-4o", api_key="test-key")

    assert llm.custom_args == {}
    assert llm.max_context_size is None
