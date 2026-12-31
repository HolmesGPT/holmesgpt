"""The eval workflows check report files before anything is posted or uploaded.

Runs the check script from each workflow file against made-up data.
"""

import base64
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"
COLLECT = ("eval-benchmarks", "Collect reports from this run")
CHECK = ("eval-regression", "Check the evaluation report")
STEPS = [COLLECT, CHECK]
ALL_COPIES = [COLLECT, CHECK, ("eval-benchmarks", "Place reports in the checkout")]

VALUE = "Zq9mVx7TtLp2RwYc8HnB4kJd"
MODEL_LIST = f"""
models:
  first:
    api_base: https://user:e@host.example/v1?sig=made-up-part-one%0Amade-up-part-two&x=1
  second:
    api_base: http://[not-a-host/v1
  third:
    api_base: https://user:made-up-long-word@host.example/v1
  fourth:
    api_key: {VALUE}
"""
ENV_VALUE = "made-up-value-from-the-step-env-42"
ENV_URL = "https://made-up-host.example.com:9243/"


def _steps(workflow: str, name: str):
    jobs = yaml.safe_load((WORKFLOWS / f"{workflow}.yaml").read_text())["jobs"]
    return [step for job in jobs.values() for step in job["steps"] if step.get("name") == name]


def _script(workflow: str, name: str) -> str:
    (step,) = _steps(workflow, name)
    return step["run"]


def _parse_outputs(text: str) -> dict:
    """The step outputs as GitHub reads them: name=value lines and name<<MARK blocks."""
    lines = text.split("\n")
    values, index = {}, 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if "<<" in line.split("=")[0]:
            name, mark = line.split("<<", 1)
            block = []
            while lines[index] != mark:
                block.append(lines[index])
                index += 1
            index += 1
            values[name] = "\n".join(block)
        elif "=" in line:
            name, value = line.split("=", 1)
            values[name] = value
    return values


def _run(workflow: str, name: str, cwd: Path, *files: str, env=None):
    # The step's script is a heredoc; pass the wanted files in place of the step's own argument.
    script = _script(workflow, name).replace("python3 -I - code/evals_report.md <<", "python3 -I - <<")
    assert script.count("python3 -I - <<") == 1
    script = script.replace("python3 -I - <<", f"python3 -I - {' '.join(files)} <<")
    output = cwd / "step-output"
    output.write_text("")
    temp = cwd / "runner-temp"
    temp.mkdir(exist_ok=True)
    step_env = {
        # python3 is the interpreter running the tests, which has PyYAML.
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(temp),
        "MODEL_LIST_YAML": MODEL_LIST,
        "FIRST_VALUE": ENV_VALUE,
        "SECOND_VALUE": ENV_URL,
        "UNLISTED_VALUE": "made-up-value-not-in-the-list",
        "CHECKED_ENV": "FIRST_VALUE SECOND_VALUE",
        **(env or {}),
    }
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", script],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=step_env,
        stdin=subprocess.DEVNULL,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return _parse_outputs(output.read_text(encoding="utf-8")), temp


def _check(tmp_path: Path, text: str, env=None) -> bool:
    """Whether the check passes a report holding the text; both workflows must agree."""
    report = tmp_path / "report.md"
    report.write_text(f"| test | model |\n|---|---|\n| {text} | passed |\n", encoding="utf-8")
    outputs, _ = _run(*CHECK, tmp_path, "report.md", env=env)
    clean = outputs["clean"] == "true"
    assert (text in report.read_text(encoding="utf-8")) == clean
    return clean


def test_both_workflows_run_the_same_script():
    bodies = {_script(*step).split("<< 'PY'\n", 1)[1].split("\nPY\n", 1)[0] for step in ALL_COPIES}

    assert len(bodies) == 1


def test_the_script_runs_apart_from_the_working_folder():
    for step in ALL_COPIES:
        assert "python3 -I - " in _script(*step)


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


@pytest.mark.parametrize(
    "text",
    [
        "| disk-pressure-eviction-kubelet-check | pass |",
        "task-runner-deployment-readiness-check",
        "risk-analyzer-7d9f8b6c5d-x2x4zabcd",
        "ask-holmes-investigation-flow-test",
        "[Src](https://github.com/o/r/tree/fix/disk-pressure-eval-timeout-handling/tests)",
        "the Bearer authentication_header_was_missing",
        "bearer token-based-authentication-flow",
        "basic troubleshooting-of-containerization",
        "max_tokens: 1234567890123456",
        "https://host.example:8080/path?user=a@b",
        "https://github.com/o/r/commit/8b4a82dc1d4572c591f48543806b1a92c4632294",
    ],
)
def test_ordinary_text_passes(text, tmp_path):
    assert _check(tmp_path, text)


@pytest.mark.parametrize(
    "text",
    [
        VALUE,
        VALUE.lower(),
        VALUE[::-1],
        VALUE[:12] + " " + VALUE[12:],
        VALUE[:12] + " |\n| " + VALUE[12:],
        "**" + VALUE[:12] + "**" + VALUE[12:],
        VALUE[:12] + "\u200b" + VALUE[12:],
        VALUE[:5] + f"&#{ord(VALUE[5])};" + VALUE[6:],
        VALUE[:5] + f"%{ord(VALUE[5]):x}" + VALUE[6:],
        VALUE[:12] + "<BR/>" + VALUE[12:],
        VALUE[:12] + "<wbr>" + VALUE[12:],
        VALUE[2:23],
        base64.b64encode(VALUE.encode()).decode(),
        base64.b64encode(f"x:{VALUE}:y".encode()).decode(),
        VALUE.encode().hex(),
        ENV_VALUE,
        ENV_URL.rstrip("/"),
    ],
)
def test_a_known_value_in_another_form_is_found(text, tmp_path):
    assert not _check(tmp_path, text)


def test_only_listed_step_values_are_compared(tmp_path):
    assert _check(tmp_path, "made-up-value-not-in-the-list")


@pytest.mark.parametrize(
    "text",
    [
        "sk-" + "aB3d" * 6,
        "sk_live_" + "aB3d" * 6,
        "gsk_" + "aB3" * 17,
        "hf_" + "aBcD" * 9,
        "glpat-" + "aB3d" * 5,
        "npm_" + "aB3d" * 9,
        "cxup_" + "aB3d" * 6,
        "Authorization: Basic dXNlcjpwYXNzd29yZG1hZGV1cA==",
        "authorization: bearer abcdefghijklmnopqrstuvwx",
        "bearer abcdefghij0123456789abcd",
        "-----begin private key-----",
        "postgres://admin:MadeUpWord99@db.example:5432/x",
        "ApiKey VnVhQ2ZHY0JDZGJrUW0tZTVhT3g6dWkybHAyYXhUTm1zeWFrdzl0dk5udw==",
        "api-key=0123456789abcdef0123456789abcdef",
        "password: MadeUpWord99MadeUp",
        '"secret": "MadeUpWord99MadeUp"',
    ],
)
def test_a_key_shaped_text_is_found(text, tmp_path):
    assert not _check(tmp_path, text)


@pytest.mark.parametrize("workflow,name", STEPS)
def test_a_check_that_cannot_finish_is_not_clean(workflow, name, tmp_path):
    report = tmp_path / "report.md"
    report.write_text("nothing here\n")

    outputs, _ = _run(workflow, name, tmp_path, "report.md", env={"MODEL_LIST_YAML": "models: [unclosed"})

    assert outputs["clean"] == "false"


def test_the_model_list_is_read_with_the_yaml_library_only():
    for step in STEPS:
        script = _script(*step)
        assert "yaml.safe_load" in script
        assert "from_lines" not in script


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

    outputs, _ = _run(*COLLECT, tmp_path)

    assert (outputs["clean"], outputs["empty"]) == ("false", "true")


def test_a_changed_report_is_collected(tmp_path):
    reports = _repo(tmp_path)
    (reports / "latest-results.md").write_text("new\n")

    outputs, temp = _run(*COLLECT, tmp_path)

    assert (outputs["clean"], outputs["empty"]) == ("true", "false")
    assert (temp / "eval-reports" / "docs/development/evaluations/latest-results.md").read_text() == "new\n"


def test_a_changed_file_that_is_not_markdown_holds_the_collection_back(tmp_path):
    reports = _repo(tmp_path)
    (reports / "latest-results.md").write_text("new\n")
    (reports / "results.json").write_text("{}\n")

    outputs, temp = _run(*COLLECT, tmp_path)

    assert outputs == {"clean": "false", "empty": "false", "count": "0"}
    assert not list((temp / "eval-reports").rglob("*.*"))


PLACE = ("eval-benchmarks", "Place reports in the checkout")


def _place(tmp_path: Path, files: dict) -> subprocess.CompletedProcess:
    """Run the step of the publishing job that checks the received files and copies them in."""
    temp = tmp_path / "runner-temp"
    for name, text in files.items():
        target = temp / "eval-reports" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    output = tmp_path / "step-output"
    output.write_text("")
    (tmp_path / "docs" / "development" / "evaluations").mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", _script(*PLACE)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "RUNNER_TEMP": str(temp),
        },
        stdin=subprocess.DEVNULL,
        timeout=60,
    )


def test_the_publishing_job_takes_received_reports_that_pass(tmp_path):
    result = _place(tmp_path, {"docs/development/evaluations/latest-results.md": "new\n"})

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "docs/development/evaluations/latest-results.md").read_text() == "new\n"
    listed = (tmp_path / "runner-temp" / "eval-reports-paths").read_bytes().split(b"\0")
    assert listed == [b"docs/development/evaluations/latest-results.md", b""]


@pytest.mark.parametrize(
    "files",
    [
        {"docs/development/evaluations/latest-results.md": "sk-" + "aB3d" * 6 + "\n"},
        {"docs/development/evaluations/latest-results.md": "new\n", "docs/development/evaluations/results.json": "{}\n"},
    ],
)
def test_the_publishing_job_stops_on_a_received_file_that_does_not_pass(files, tmp_path):
    result = _place(tmp_path, files)

    assert result.returncode != 0
    assert not (tmp_path / "docs/development/evaluations/latest-results.md").exists()


def test_the_publishing_job_stages_the_listed_paths_literally():
    (step,) = _steps("eval-benchmarks", "Create PR with benchmark results")

    assert 'git --literal-pathspecs add --pathspec-from-file="$RUNNER_TEMP/eval-reports-paths" --pathspec-file-nul' in step["run"]
    assert "git add" not in step["run"].replace("git --literal-pathspecs add", "")


def test_the_publishing_job_gets_no_benchmark_values():
    jobs = yaml.safe_load((WORKFLOWS / "eval-benchmarks.yaml").read_text())["jobs"]
    given = {name for step in jobs["publish-results"]["steps"] for name in step.get("env", {})}

    assert given <= {"GH_TOKEN", "SLACK_TOKEN", "BENCHMARK_TYPE_OUT", "COMMAND_DISPLAY"}


def test_reports_are_published_only_after_a_finished_clean_collection():
    (upload,) = _steps("eval-benchmarks", "Upload eval results")
    assert "steps.collect-reports.outcome == 'success'" in upload["if"]
    assert "steps.collect-reports.outputs.clean == 'true'" in upload["if"]
    for name in ("Place reports in the checkout", "Create PR with benchmark results"):
        (step,) = _steps("eval-benchmarks", name)
        assert "needs.run-benchmarks.outputs.reports_uploaded == 'success'" in step["if"]
        assert "needs.run-benchmarks.outputs.reports_clean == 'true'" in step["if"]
    (fail,) = _steps("eval-benchmarks", "Fail when no report was published")
    assert fail["if"] == "always() && steps.collect-reports.outputs.clean != 'true'"
    assert "exit 1" in fail["run"]
    (notice,) = _steps("eval-benchmarks", "Notify Slack on failure or cancellation")
    assert "needs.run-benchmarks.outputs.reports_collected != 'success'" in notice["if"]
    (success,) = _steps("eval-benchmarks", "Notify Slack on success")
    assert "needs.run-benchmarks.outputs.reports_collected == 'success'" in success["if"]


def test_the_regression_comment_takes_the_report_only_from_a_finished_clean_check():
    (check,) = _steps("eval-regression", "Check the evaluation report")
    (post,) = _steps("eval-regression", "Post evaluation results")
    script = post["with"]["script"]

    assert check["id"] == "check-report"
    assert "steps.check-report.outcome) }} === 'success'" in script
    assert "steps.check-report.outputs.clean) }} === 'true'" in script
    assert "? (${{ toJSON(steps.check-report.outputs.report) }} || '')" in script
    # The step reads no file: the text comes from the check step.
    assert "require('fs')" not in script
    assert "readFileSync" not in script
    assert "evals_report.md" not in script


def test_publishing_waits_for_the_upload_of_this_attempt():
    jobs = yaml.safe_load((WORKFLOWS / "eval-benchmarks.yaml").read_text())["jobs"]
    (upload,) = _steps("eval-benchmarks", "Upload eval results")
    (create_pr,) = _steps("eval-benchmarks", "Create PR with benchmark results")
    (notify,) = _steps("eval-benchmarks", "Notify Slack on success")

    assert jobs["run-benchmarks"]["outputs"]["reports_uploaded"] == f"${{{{ steps.{upload['id']}.outcome }}}}"
    assert "needs.run-benchmarks.outputs.reports_uploaded == 'success'" in create_pr["if"]
    assert 'reports_uploaded }}" != "success"' in notify["run"]


def test_the_regression_comment_uses_the_failure_count_only_when_it_is_a_number():
    (check,) = _steps("eval-regression", "Check the evaluation report")
    (post,) = _steps("eval-regression", "Post evaluation results")
    script = post["with"]["script"]

    assert check["env"]["COUNT_FILE"] == "code/regressions.txt"
    assert "const failuresText = ${{ toJSON(steps.check-report.outputs.failures) }} || '';" in script
    assert "const failures = /^\\d+$/.test(failuresText) ? failuresText : '';" in script
    assert "regressions.txt" not in script


def _outputs(tmp_path):
    return _parse_outputs((tmp_path / "step-output").read_text(encoding="utf-8"))


def test_the_check_hands_on_the_text_it_read(tmp_path):
    text = "# Made-up report\n\n| a | b |\n|---|---|\n| END_0 | name<<x |\n\nlast line\n"
    (tmp_path / "report.md").write_text(text)
    (tmp_path / "count.txt").write_text(" 12\n")
    _run("eval-regression", "Check the evaluation report", tmp_path, "report.md", env={"COUNT_FILE": "count.txt"})
    values = _outputs(tmp_path)
    assert values["clean"] == "true"
    assert values["report"] == text
    assert values["failures"] == "12"


@pytest.mark.parametrize("count", ["", "1 2", "12; made-up text", "-3", "1" * 12, "١٢"])
def test_a_count_that_is_not_a_plain_number_is_left_out(count, tmp_path):
    (tmp_path / "report.md").write_text("made-up report\n")
    (tmp_path / "count.txt").write_text(count)
    _run("eval-regression", "Check the evaluation report", tmp_path, "report.md", env={"COUNT_FILE": "count.txt"})
    values = _outputs(tmp_path)
    assert values["failures"] == ""
    assert values["report"] == "made-up report\n"


def test_a_report_that_does_not_pass_is_handed_on_as_the_note(tmp_path):
    (tmp_path / "report.md").write_text(f"made-up report with {ENV_VALUE}\n")
    _run("eval-regression", "Check the evaluation report", tmp_path, "report.md")
    values = _outputs(tmp_path)
    assert values["clean"] == "false"
    assert ENV_VALUE not in (tmp_path / "step-output").read_text()
    assert values["report"].startswith("The report for this run was held back")


def test_a_report_too_long_for_one_comment_is_handed_on_as_the_note(tmp_path):
    (tmp_path / "report.md").write_text("made-up line\n" * 5000)
    _run("eval-regression", "Check the evaluation report", tmp_path, "report.md")
    values = _outputs(tmp_path)
    assert values["clean"] == "false"
    assert values["report"].startswith("The report for this run was held back")


def test_a_run_without_a_report_hands_on_no_text(tmp_path):
    _run("eval-regression", "Check the evaluation report", tmp_path, "report.md")
    values = _outputs(tmp_path)
    assert values["clean"] == "true"
    assert values["report"] == ""
    assert values["failures"] == ""
