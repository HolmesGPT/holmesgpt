"""helm_list runs through the real YAMLTool against a recording ``helm`` stub."""

import os
import stat
from pathlib import Path

import pytest

import holmes.plugins.toolsets as toolsets_pkg
from holmes.core.tools import StructuredToolResultStatus
from holmes.plugins.toolsets import load_toolsets_from_file
from tests.conftest import create_mock_tool_invoke_context

HELM_YAML = Path(toolsets_pkg.__file__).parent / "helm.yaml"


OPTS = "--deployed --failed --pending --superseded --uninstalled --uninstalling --max 0"


@pytest.fixture
def helm_list(tmp_path, monkeypatch):
    stub = tmp_path / "helm"
    stub.write_text(
        '#!/bin/bash\necho "$@"\n[[ -z "$DENY_CLUSTER_WIDE" || "$*" != *" -A" ]]\n'
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    (toolset,) = load_toolsets_from_file(str(HELM_YAML), strict_check=True)
    return next(t for t in toolset.tools if t.name == "helm_list")


@pytest.mark.parametrize(
    "params, scope",
    [
        ({}, "-A"),
        ({"namespace": None}, "-A"),
        ({"namespace": ""}, "-A"),
        ({"namespace": "team-a"}, "-n team-a"),
    ],
)
def test_helm_list_covers_every_namespace_unless_one_is_given(
    helm_list, params, scope
):
    result = helm_list.invoke(params, create_mock_tool_invoke_context())
    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.data == f"list {OPTS} {scope}"


def test_helm_list_falls_back_to_the_current_namespace(helm_list, monkeypatch):
    monkeypatch.setenv("DENY_CLUSTER_WIDE", "1")
    result = helm_list.invoke({}, create_mock_tool_invoke_context())
    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.data == f"list {OPTS} -A\nlist {OPTS}"
