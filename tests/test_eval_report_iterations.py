from tests.llm.utils.reporting.terminal_reporter import _count_iterations


def _result(model):
    return {
        "test_case_name": "01_how_many_pods",
        "test_type": "ask",
        "model": model,
        "env_config": "default",
    }


def test_two_models_run_once_is_one_iteration():
    assert _count_iterations([_result("model-a"), _result("model-b")]) == 1


def test_one_model_run_three_times_is_three_iterations():
    assert _count_iterations([_result("model-a")] * 3) == 3