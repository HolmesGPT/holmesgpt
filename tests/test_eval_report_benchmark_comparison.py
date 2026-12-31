"""The eval report compares a run with the weekly benchmark."""

from tests.llm.utils import braintrust_history
from tests.llm.utils.braintrust_history import (
    BenchmarkMetrics,
    HistoricalComparisonDetails,
)
from tests.llm.utils.reporting.github_reporter import (
    _generate_comparison_tables,
    _generate_historical_details_section,
)

RESULTS = [
    {"test_case_name": "a", "model": "m1", "holmes_duration": 12.0, "cost": 0.02},
    {"test_case_name": "b", "model": "m1", "holmes_duration": 30.0, "cost": 0.05},
]
BENCHMARK = {
    "a:m1": BenchmarkMetrics(
        test_id="a", model="m1", passed=True, duration=10.0, cost=0.01
    ),
}


def test_comparison_tables_have_benchmark_columns_only():
    tables = _generate_comparison_tables(RESULTS, BENCHMARK, benchmark_age="3d ago")

    assert "| Test case | This branch | benchmark (3d ago) | Δ vs benchmark |" in tables
    assert "| a (m1) | 12.0s | 10.0s |" in tables
    assert "| b (m1) | 30.0s | — | — |" in tables
    assert "**Comparable (n=1)**" in tables
    assert "**Total (all, n=2)**" in tables
    assert "master" not in tables


def test_no_tables_without_benchmark_data():
    tables = _generate_comparison_tables(RESULTS, {})

    assert "No baseline data available for comparison" in tables
    assert "| Test case |" not in tables


def test_details_section_lists_the_benchmark_baseline_only():
    details = HistoricalComparisonDetails(
        filter_description="latest ci-benchmark experiment on master",
        metrics_count=1,
    )

    section = _generate_historical_details_section(
        details, sorted_results=RESULTS, benchmark=BENCHMARK
    )

    assert "**Benchmark baseline:**" in section
    assert "Master baseline" not in section
    assert "Δ vs benchmark" in section


def test_benchmark_run_ids_come_from_the_environment_when_set(monkeypatch):
    def no_lookup(*args, **kwargs):
        raise AssertionError("the GitHub lookup should not run")

    monkeypatch.setattr(braintrust_history, "_find_recent_workflow_run_ids", no_lookup)
    monkeypatch.setenv("BENCHMARK_RUN_IDS", "300, 200,100")

    assert braintrust_history._find_recent_benchmark_run_ids() == [300, 200, 100]
    assert braintrust_history._find_recent_benchmark_run_ids(limit=2) == [300, 200]


def test_benchmark_run_ids_are_looked_up_only_when_unset(monkeypatch):
    monkeypatch.setattr(
        braintrust_history,
        "_find_recent_workflow_run_ids",
        lambda workflow, limit: [7, 6],
    )
    monkeypatch.delenv("BENCHMARK_RUN_IDS", raising=False)
    assert braintrust_history._find_recent_benchmark_run_ids() == [7, 6]


def test_empty_benchmark_run_ids_mean_no_runs(monkeypatch):
    def no_lookup(*args, **kwargs):
        raise AssertionError("the GitHub lookup should not run")

    monkeypatch.setattr(braintrust_history, "_find_recent_workflow_run_ids", no_lookup)
    for value in ("", " ", "not-a-number"):
        monkeypatch.setenv("BENCHMARK_RUN_IDS", value)
        assert braintrust_history._find_recent_benchmark_run_ids() == []
