"""Runtime configuration in YAML command and script templates (issue #2914)."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

import holmes.plugins.toolsets as toolsets_pkg
from holmes.core.tools import (
    ShellInjectionError,
    StructuredToolResultStatus,
    ToolParameter,
    ToolsetYamlFromConfig,
    YAMLTool,
    YAMLToolset,
)
from holmes.plugins.toolsets import load_toolsets_from_file
from tests.conftest import create_mock_tool_invoke_context

CILIUM_YAML = Path(toolsets_pkg.__file__).parent / "cilium.yaml"


@pytest.mark.parametrize(
    "toolset_name, tool_name, params, command",
    [
        (
            "cilium/core",
            "cilium_connectivity_test",
            {},
            "cilium connectivity test --test-concurrency 1",
        ),
        (
            "cilium/core",
            "cilium_connectivity_test_namespace",
            {"namespace": "payments"},
            "cilium connectivity test --test-namespace payments",
        ),
        (
            "hubble/observability",
            "hubble_observe_since",
            {"time_duration": "5m"},
            "hubble observe --since 5m",
        ),
    ],
)
def test_cilium_and_hubble_use_toolset_timeout(
    toolset_name, tool_name, params, command
):
    toolsets = load_toolsets_from_file(str(CILIUM_YAML))
    toolset = next(ts for ts in toolsets if ts.name == toolset_name)
    tool = next(t for t in toolset.tools if t.name == tool_name)
    assert set(tool.parameters) == set(params)
    schema = tool.get_openai_format()["function"]["parameters"]
    assert set(schema["properties"]) == set(params)
    assert "config" not in schema["required"]

    ctx = create_mock_tool_invoke_context()
    with patch.object(
        YAMLTool, "_YAMLTool__execute_subprocess", return_value=("ok", 0)
    ):
        assert tool.invoke(params, ctx).invocation == f"timeout 300 {command}"
        toolset.override_with(
            ToolsetYamlFromConfig(name=toolset_name, config={"timeout": 60})
        )
        assert tool.invoke(params, ctx).invocation == f"timeout 60 {command}"
        stale_params = {**params, "config": "default"}
        assert tool.invoke(stale_params, ctx).invocation == f"timeout 60 {command}"


def test_standalone_tool_uses_template_default():
    tool = YAMLTool(
        name="t", description="t", command="echo {{ config.foo | default('bar') }}"
    )
    assert tool.invoke({}, create_mock_tool_invoke_context()).data == "bar"


def test_replacing_tools_preserves_config_isolation():
    toolset = YAMLToolset(name="ts", description="ts", tools=[], config={"timeout": 60})
    tool = YAMLTool(name="t", description="t", script="echo {{ config.timeout }}")
    override = ToolsetYamlFromConfig(name="ts", tools=[tool])
    toolset.override_with(override)
    ctx = create_mock_tool_invoke_context()
    assert toolset.tools[0].invoke({}, ctx).data == "60"
    toolset.config = {"timeout": "90"}
    assert toolset.tools[0].invoke({}, ctx).data == "90"
    assert "timeout" not in tool._build_context({})["config"]


def test_only_read_config_values_are_checked():
    tool = YAMLTool(
        name="t",
        description="t",
        command=(
            "echo {{ config.timeout }} {{ config.options.enabled }} "
            "{{ config.args[0] }}"
        ),
    )
    toolset = YAMLToolset(
        name="ts",
        description="ts",
        tools=[tool],
        config={
            "timeout": 1.5,
            "options": {"enabled": True, "secret": "a$b"},
            "args": [60, "a$b"],
        },
    )
    assert tool.invoke({}, create_mock_tool_invoke_context()).data == "1.5 True 60"
    with pytest.raises(ShellInjectionError):
        tool._build_context({})["config"]["options"]["secret"]
    with pytest.raises(ShellInjectionError):
        tool._build_context({})["config"]["args"][1]
    assert toolset.config["options"]["secret"] == "a$b"
    assert toolset.config["args"][1] == "a$b"


def test_config_preserves_case_sensitive_and_non_string_keys():
    tool = YAMLTool(
        name="t",
        description="t",
        command="echo {{ config.timeout }} {{ config.TIMEOUT }} {{ config[200] }}",
    )
    YAMLToolset(
        name="ts",
        description="ts",
        tools=[tool],
        config={"timeout": 60, "TIMEOUT": 90, 200: "ok", 500: "a$b"},
    )
    assert tool.invoke({}, create_mock_tool_invoke_context()).data == "60 90 ok"

    unrelated_tool = YAMLTool(name="plain", description="plain", command="echo ok")
    YAMLToolset(
        name="ts_plain",
        description="ts_plain",
        tools=[unrelated_tool],
        config={200: "a$b", "$(id)": "ignored", "raw": b"$(id)", "tags": {"$(id)"}},
    )
    assert unrelated_tool.invoke({}, create_mock_tool_invoke_context()).data == "ok"


def test_sequence_equality_and_tojson_preserve_lazy_checks():
    eq_tool = YAMLTool(
        name="eq",
        description="eq",
        command=(
            "echo {{ config.args == [60, 90] }} "
            "{{ config.partial == [99, 90] }} "
            "{{ config.partial == [60] }}"
        ),
    )
    YAMLToolset(
        name="ts_eq",
        description="ts_eq",
        tools=[eq_tool],
        config={"args": [60, 90], "partial": [60, "a$b"]},
    )
    ctx = create_mock_tool_invoke_context()
    assert eq_tool.invoke({}, ctx).data == "True False False"

    json_tool = YAMLTool(
        name="json",
        description="json",
        command=(
            "echo '{{ request_context.roles | tojson }}' "
            "'{{ config.options | tojson }}'"
        ),
    )
    YAMLToolset(
        name="ts_json",
        description="ts_json",
        tools=[json_tool],
        config={
            "options": {
                "ports": [80, 443],
                200: "ok",
                True: "flag",
                "True": "text",
                None: "nil",
            },
            "unused": ["a$b"],
        },
    )
    ctx.request_context = {"roles": ["reader"]}
    result = json_tool.invoke({}, ctx)
    assert result.status == StructuredToolResultStatus.SUCCESS
    expected_options = (
        '{"200": "ok", "True": "text", "null": "nil", '
        '"ports": [80, 443], "true": "flag"}'
    )
    assert result.data == f'["reader"] {expected_options}'

    top_json_tool = YAMLTool(
        name="top_json",
        description="top_json",
        command="echo '{{ config | tojson }}'",
    )
    YAMLToolset(
        name="ts_top_json",
        description="ts_top_json",
        tools=[top_json_tool],
        config={True: "flag", "True": "text", None: "nil"},
    )
    assert top_json_tool.get_parameterized_one_liner({"config": "stale"}) == "top_json"
    top_result = top_json_tool.invoke({}, ctx)
    assert top_result.status == StructuredToolResultStatus.SUCCESS
    assert top_result.data == '{"True": "text", "null": "nil", "true": "flag"}'

    raw_collision = {True: "flag", "true": "text"}
    ts_collision = YAMLToolset(
        name="ts_collision",
        description="ts_collision",
        tools=[top_json_tool],
        config=raw_collision,
    )
    collision_result = ts_collision.tools[0].invoke({}, ctx)
    assert collision_result.status == StructuredToolResultStatus.SUCCESS
    assert json.loads(collision_result.data) == json.loads(json.dumps(raw_collision))


@pytest.mark.parametrize(
    "command, config",
    [
        ("echo {{ config.timeout }}", {"timeout": "60; whoami"}),
        ("echo {{ config.options.timeout }}", {"options": {"timeout": "$(id)"}}),
        ("echo {{ config.args[0] }}", {"args": ["60; whoami"]}),
        ("echo {% for k in config %}{{ k }}{% endfor %}", {"$(id)": "ok"}),
        ("echo '{{ config.args | tojson }}'", {"args": ["$(id)"]}),
        ("echo {{ config.args == [60, '$(id)'] }}", {"args": [60, "$(id)"]}),
        ('printf "%s" "{{ config.value }}"', {"value": b"$(printf PROBE)"}),
        ('printf "%s" "{{ config.value }}"', {"value": {"$(printf PROBE)"}}),
    ],
)
def test_unsafe_config_is_rejected_before_execution(command, config):
    tool = YAMLTool(name="t", description="t", command=command)
    toolset = ToolsetYamlFromConfig(name="ts", tools=[tool], config=config)
    assert toolset.tools
    with patch.object(YAMLTool, "_YAMLTool__execute_subprocess") as execute:
        result = toolset.tools[0].invoke({}, create_mock_tool_invoke_context())
        execute.assert_not_called()
    assert result.status == StructuredToolResultStatus.ERROR
    assert "metacharacter" in (result.error or "")


def test_runtime_values_are_not_parameters_or_displayed(monkeypatch):
    monkeypatch.setenv("TEST_TOKEN", "env-secret")
    tool = YAMLTool(
        name="t",
        description="t",
        command=(
            "echo {{ config.token }} {{ env.TEST_TOKEN }} "
            "{{ request_context.headers.token }}"
        ),
    )
    toolset = YAMLToolset(
        name="ts", description="ts", tools=[tool], config={"token": "config-secret"}
    )
    assert not toolset.tools[0].parameters
    params = {"config": "stale", "env": "stale", "request_context": "stale"}
    display = tool.get_parameterized_one_liner(params)
    assert "secret" not in display
    assert "stale" not in display
    ctx = create_mock_tool_invoke_context()
    ctx.request_context = {"headers": {"token": "header-secret"}}
    assert tool.invoke(params, ctx).data == "config-secret env-secret header-secret"
    assert "config-secret" not in tool.model_dump_json()


def test_explicit_config_parameter_is_preserved():
    tool = YAMLTool(
        name="t",
        description="t",
        parameters={"config": ToolParameter(description="Explicit parameter")},
        command="echo {{ config }}",
        user_description="Inspect {{ namespace }} {{ config }}",
    )
    YAMLToolset(name="ts", description="ts", tools=[tool], config={"timeout": 60})
    assert tool.parameters["config"].description == "Explicit parameter"
    display = tool.get_parameterized_one_liner({"namespace": "test", "config": "stale"})
    assert display.strip() == "Inspect test"
    result = tool.invoke({"config": "production"}, create_mock_tool_invoke_context())
    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == "echo production"
    assert result.data == "production"
