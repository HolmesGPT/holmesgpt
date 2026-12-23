"""The eval workflows register the model list's string values with the log filter.

Runs the step's script from each workflow file against a made-up model list.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

STEP = "Register model list values with the log filter"
WORKFLOW_DIR = Path(__file__).parent.parent / ".github" / "workflows"
# Every workflow that writes the model list file has the step.
WORKFLOWS = sorted(p.stem for p in WORKFLOW_DIR.glob("*.yaml") if "/tmp/model_list.yaml" in p.read_text())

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


def _step_script(workflow: str) -> str:
    path = WORKFLOW_DIR / f"{workflow}.yaml"
    jobs = yaml.safe_load(path.read_text())["jobs"]
    scripts = [
        step["run"]
        for job in jobs.values()
        for step in job["steps"]
        if step.get("name") == STEP
    ]
    assert len(scripts) == 1
    return scripts[0]


@pytest.mark.parametrize("workflow", WORKFLOWS)
def test_step_registers_string_values_only(workflow, tmp_path):
    model_list = tmp_path / "model_list.yaml"
    model_list.write_text(MODEL_LIST)

    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", _step_script(workflow)],
        capture_output=True,
        text=True,
        env={**os.environ, "MODEL_LIST_FILE": str(model_list)},
        stdin=subprocess.DEVNULL,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines and all(line.startswith("::add-mask::") for line in lines)
    values = {line[len("::add-mask::") :] for line in lines}
    for expected in REGISTERED:
        assert expected in values
    for unexpected in NOT_REGISTERED:
        assert unexpected not in values


def test_all_workflows_use_the_same_script():
    assert len(WORKFLOWS) >= 3
    assert len({_step_script(workflow) for workflow in WORKFLOWS}) == 1
