"""The eval workflows check report files before anything is posted or uploaded.

Runs the check script from each workflow file against made-up data.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"
STEPS = [
    ("eval-benchmarks", "Collect reports from this run"),
    ("eval-regression", "Check the evaluation report"),
]

MODEL_LIST = """
models:
  first:
    api_base: https://user:e@host.example/v1?sig=made-up-part-one%0Amade-up-part-two&x=1
  second:
    api_base: http://[not-a-host/v1
  third:
    api_base: https://user:made-up-long-word@host.example/v1
"""


def _steps(workflow: str, name: str):
    jobs = yaml.safe_load((WORKFLOWS / f"{workflow}.yaml").read_text())["jobs"]
    return [step for job in jobs.values() for step in job["steps"] if step.get("name") == name]


def _run(workflow: str, name: str, cwd: Path, *files: str):
    (step,) = _steps(workflow, name)
    # The step's script is a heredoc; pass the wanted files in place of the step's own argument.
    script = step["run"].replace("python3 - code/evals_report.md <<", "python3 - <<")
    script = script.replace("python3 - <<", f"python3 - {' '.join(files)} <<", 1)
    output = cwd / "step-output"
    output.write_text("")
    temp = cwd / "runner-temp"
    temp.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(temp),
        "MODEL_LIST_YAML": MODEL_LIST,
    }
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in output.read_text().splitlines()), temp


@pytest.mark.parametrize("workflow,name", STEPS)
def test_short_and_malformed_url_parts_do_not_hold_a_report_back(workflow, name, tmp_path):
    report = tmp_path / "report.md"
    report.write_text("| test | model |\n|---|---|\n| every letter here | passed |\n")

    outputs, _ = _run(workflow, name, tmp_path, "report.md")

    assert outputs["clean"] == "true"
    assert "every letter here" in report.read_text()


@pytest.mark.parametrize("workflow,name", STEPS)
@pytest.mark.parametrize("value", ["made-up-part-one", "made-up-part-two", "made-up-long-word"])
def test_a_report_holding_a_url_part_is_replaced(workflow, name, value, tmp_path):
    report = tmp_path / "report.md"
    report.write_text(f"output: {value}\n")

    outputs, _ = _run(workflow, name, tmp_path, "report.md")

    assert outputs["clean"] == "false"
    assert value not in report.read_text()


def _repo(tmp_path: Path) -> Path:
    reports = tmp_path / "docs" / "development" / "evaluations"
    reports.mkdir(parents=True)
    (reports / "latest-results.md").write_text("old\n")
    for command in (
        ["git", "init", "-q"],
        ["git", "add", "."],
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", "start"],
    ):
        subprocess.run(command, cwd=tmp_path, check=True)
    return reports


def test_a_run_that_wrote_no_report_is_not_a_clean_collection(tmp_path):
    _repo(tmp_path)

    outputs, _ = _run("eval-benchmarks", "Collect reports from this run", tmp_path)

    assert (outputs["clean"], outputs["empty"]) == ("false", "true")


def test_a_changed_report_is_collected(tmp_path):
    reports = _repo(tmp_path)
    (reports / "latest-results.md").write_text("new\n")

    outputs, temp = _run("eval-benchmarks", "Collect reports from this run", tmp_path)

    assert (outputs["clean"], outputs["empty"]) == ("true", "false")
    assert (temp / "eval-reports" / "docs/development/evaluations/latest-results.md").read_text() == "new\n"


def test_the_regression_comment_takes_the_report_only_from_a_finished_clean_check():
    (check,) = _steps("eval-regression", "Check the evaluation report")
    (post,) = _steps("eval-regression", "Post evaluation results")
    script = post["with"]["script"]

    assert check["id"] == "check-report"
    assert "steps.check-report.outcome) }} === 'success'" in script
    assert "steps.check-report.outputs.clean) }} === 'true'" in script
    assert script.count("readFileSync('code/evals_report.md'") == 1
    assert "reportChecked\n" in script.split("readFileSync('code/evals_report.md'")[0][-40:]


def test_publishing_waits_for_the_upload_of_this_attempt():
    jobs = yaml.safe_load((WORKFLOWS / "eval-benchmarks.yaml").read_text())["jobs"]
    (upload,) = _steps("eval-benchmarks", "Upload eval results")
    (create_pr,) = _steps("eval-benchmarks", "Create PR with benchmark results")
    (notify,) = _steps("eval-benchmarks", "Notify Slack on success")

    assert jobs["run-benchmarks"]["outputs"]["reports_uploaded"] == f"${{{{ steps.{upload['id']}.outcome }}}}"
    assert "needs.run-benchmarks.outputs.reports_uploaded == 'success'" in create_pr["if"]
    assert 'reports_uploaded }}" != "success"' in notify["run"]
