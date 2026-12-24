"""The eval workflows register the model list's string values with the log filter.

Runs the step's script from each workflow file against a made-up model list.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

STEP = "Register model list values with the log filter"
WORKFLOW_DIR = Path(__file__).parent.parent / ".github" / "workflows"
# Every workflow that writes the model list file has the step: these by name, and any other found by its text.
REQUIRED_WORKFLOWS = {"eval-benchmarks", "eval-regression", "verify-models"}
WORKFLOWS = sorted(
    REQUIRED_WORKFLOWS
    | {p.stem for p in WORKFLOW_DIR.glob("*.yaml") if "model_list.yaml" in p.read_text() or "MODEL_LIST_YAML" in p.read_text()}
)

MODEL_LIST = """
defaults: &defaults
  api_key: &anchored value-under-anchor-0001
  input_cost_per_token: 0.000003
  max_tokens: 16000000
models:
  first:
    model: bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0
    api_key: !!str value-under-tag-0002
    aws_region_name: us-east-1
    custom_llm_provider: anthropic
    api_base: https://user:value-in-url-0003@host.example/v1?sig=value-in-query-0004&x=1
    extra: "value with # hash and spaces 0005"
    vertex_credentials: '{"private_key": "value-in-json-0006", "client_email": "svc@x.example"}'
    headers: {Authorization: Bearer value-in-inline-map-0007}
    block: |
      value-block-line-one-0008
      value-block-line-two-0009
    custom_header: value-under-unexpected-name-0010
    placeholder: "{{ env.OPENAI_API_KEY }}"
    api_version: 2024-02-01
    short_in_url: https://user:e@host.example/v1
    lines_in_url: https://host.example/v1?sig=value-url-line-one-0011%0Avalue-url-line-two-0012
    odd_url: http://[not-a-host/v1?sig=value-in-odd-url-0013
  second:
    <<: *defaults
    model: gpt-4o
"""

REGISTERED = [
    "value-under-anchor-0001",
    "value-under-tag-0002",
    "value-in-url-0003",
    "value-in-query-0004",
    "value with # hash and spaces 0005",
    "value-in-json-0006",
    "Bearer value-in-inline-map-0007",
    "value-block-line-one-0008",
    "value-block-line-two-0009",
    "value-under-unexpected-name-0010",
    "value-url-line-one-0011",
    "value-url-line-two-0012",
]
NOT_REGISTERED = [
    "0.000003",
    "16000000",
    "bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "us-east-1",
    "anthropic",
    "gpt-4o",
    "2024-02-01",
    "{{ env.OPENAI_API_KEY }}",
    "e",
]


def _steps(workflow: str):
    jobs = yaml.safe_load((WORKFLOW_DIR / f"{workflow}.yaml").read_text())["jobs"]
    return [(job_name, step) for job_name, job in jobs.items() for step in job["steps"]]


def _step_script(workflow: str) -> str:
    scripts = [step["run"] for _, step in _steps(workflow) if step.get("name") == STEP]
    assert len(scripts) == 1
    return scripts[0]


def _run(workflow: str, model_list: Path):
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", _step_script(workflow)],
        capture_output=True,
        text=True,
        env={
            # python3 is the interpreter running the tests, which has PyYAML.
            "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
            "MODEL_LIST_FILE": str(model_list),
        },
        stdin=subprocess.DEVNULL,
        timeout=60,
    )


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_step_registers_string_values_only(workflow, tmp_path):
    model_list = tmp_path / "model_list.yaml"
    model_list.write_text(MODEL_LIST)

    result = _run(workflow, model_list)

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines and all(line.startswith("::add-mask::") for line in lines)
    values = {line[len("::add-mask::") :] for line in lines}
    for expected in REGISTERED:
        assert expected in values
    for unexpected in NOT_REGISTERED:
        assert unexpected not in values


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_step_stops_the_job_when_the_list_cannot_be_read(workflow, tmp_path):
    model_list = tmp_path / "model_list.yaml"
    model_list.write_text("models:\n  first: [value-in-unclosed-list-0014\n")

    result = _run(workflow, model_list)

    assert result.returncode != 0
    assert "value-in-unclosed-list-0014" not in result.stdout + result.stderr


def test_all_workflows_use_the_same_script():
    assert REQUIRED_WORKFLOWS <= set(WORKFLOWS)
    assert len({_step_script(workflow) for workflow in WORKFLOWS}) == 1
    assert "python3 -I - " in _step_script(WORKFLOWS[0])


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_step_comes_before_any_other_step_that_gets_the_model_list(workflow):
    """Only the step that writes the file may come before the registration step."""
    by_job = {}
    for job_name, step in _steps(workflow):
        by_job.setdefault(job_name, []).append(step)
    checked = 0
    for steps in by_job.values():
        names = [step.get("name") for step in steps]
        if STEP not in names:
            assert not any("model_list" in str(step).lower() for step in steps)
            continue
        position = names.index(STEP)
        earlier = [step for step in steps[:position] if "model_list" in str(step).lower()]
        assert [step.get("name") for step in earlier] == ["Create model list file"]
        assert names[position - 1] == "Create model list file"
        checked += 1
    assert checked == 1
