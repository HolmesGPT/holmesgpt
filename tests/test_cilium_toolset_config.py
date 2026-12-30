"""Regression tests for Cilium/Hubble timeout configuration (issue #2914).

The YAML toolsets define a toolset-level default of 300 seconds while the
command templates also contain Jinja fallbacks (600 seconds for connectivity
tests and 30 seconds for hubble observe).  A user override such as timeout=60
must reach the rendered shell command without becoming a model-visible tool
parameter.

``get_parameterized_one_liner`` is a display path, not the shell render path;
returning the safe tool name is acceptable for tools whose template reads
runtime toolset config.
"""

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from jinja2.exceptions import TemplateSyntaxError

from holmes.core.tools import (
    StructuredToolResultStatus,
    ToolParameter,
    YAMLTool,
)
from holmes.plugins.toolsets import (
    load_toolsets_from_config,
    load_toolsets_from_file,
)
from tests.conftest import create_mock_tool_invoke_context

CILIUM_YAML = (
    Path(__file__).resolve().parents[1]
    / "holmes"
    / "plugins"
    / "toolsets"
    / "cilium.yaml"
)
_UNSET = object()


@dataclass(frozen=True)
class CiliumCase:
    toolset: str
    tool: str
    params: dict
    declared_params: tuple
    expected_command: str
    fallback_timeout: int


CASES = [
    CiliumCase(
        toolset="cilium/core",
        tool="cilium_connectivity_test",
        params={},
        declared_params=(),
        expected_command="timeout 60 cilium connectivity test --test-concurrency 1",
        fallback_timeout=600,
    ),
    CiliumCase(
        toolset="cilium/core",
        tool="cilium_connectivity_test_namespace",
        params={"namespace": "default"},
        declared_params=("namespace",),
        expected_command=(
            "timeout 60 cilium connectivity test --test-namespace default"
        ),
        fallback_timeout=600,
    ),
    CiliumCase(
        toolset="hubble/observability",
        tool="hubble_observe_since",
        params={"time_duration": "5m"},
        declared_params=("time_duration",),
        expected_command="timeout 60 hubble observe --since 5m",
        fallback_timeout=30,
    ),
]


def _load_tool(case: CiliumCase, config=_UNSET):
    toolsets = load_toolsets_from_file(str(CILIUM_YAML))
    toolset = next(ts for ts in toolsets if ts.name == case.toolset)
    if config is not _UNSET:
        override = load_toolsets_from_config(
            {case.toolset: {"enabled": True, "config": config}},
            strict_check=False,
        )[0]
        toolset.override_with(override)
    tool = next(tool for tool in toolset.tools if tool.name == case.tool)
    return toolset, tool


def _expected_command(case: CiliumCase, timeout: int) -> str:
    prefix = "timeout 60 "
    assert case.expected_command.startswith(prefix)
    return f"timeout {timeout} " + case.expected_command[len(prefix) :]


def _invoke(tool, case: CiliumCase, extra_params=None):
    context = create_mock_tool_invoke_context(tool_name=case.tool)
    params = dict(case.params)
    if extra_params:
        params.update(extra_params)
    mock_result = SimpleNamespace(stdout="mock result", returncode=0)
    with patch(
        "holmes.core.tools.subprocess.run", return_value=mock_result
    ) as mock_run:
        result = tool.invoke(params, context)
    return result, mock_run


def _load_custom_toolset(tmp_path, name, toolset_config):
    config_path = tmp_path / "custom.yaml"
    config_path.write_text(yaml.safe_dump({"toolsets": {name: toolset_config}}))
    toolset = load_toolsets_from_file(str(config_path))[0]
    if "config" in toolset_config:
        override = load_toolsets_from_config(
            {name: {"enabled": True, "config": toolset_config["config"]}},
            strict_check=False,
        )[0]
        toolset.override_with(override)
    return toolset


def _invoke_custom_tool(tool, params):
    context = create_mock_tool_invoke_context(tool_name=tool.name)
    mock_result = SimpleNamespace(stdout="mock result", returncode=0)
    with patch(
        "holmes.core.tools.subprocess.run", return_value=mock_result
    ) as mock_run:
        result = tool.invoke(dict(params), context)
    return result, mock_run


def test_yaml_default_config_and_template_fallbacks_are_distinct():
    toolsets = {ts.name: ts for ts in load_toolsets_from_file(str(CILIUM_YAML))}

    assert toolsets["cilium/core"].config == {"timeout": 300}
    assert toolsets["hubble/observability"].config == {"timeout": 300}

    for case in CASES:
        tool = next(
            tool for tool in toolsets[case.toolset].tools if tool.name == case.tool
        )
        assert f"default({case.fallback_timeout})" in tool.command


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
def test_openai_schema_hides_config_and_preserves_declared_args(case):
    secret = "secret-config-value"
    _, tool = _load_tool(case, {"timeout": 60, "api_token": secret})

    function_schema = tool.get_openai_format()["function"]
    properties = function_schema.get("parameters", {}).get("properties", {})

    for param in case.declared_params:
        assert param in properties

    assert "config" not in properties
    assert set(properties) == set(case.declared_params)
    assert "api_token" not in properties
    assert secret not in str(function_schema)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
@pytest.mark.parametrize(
    ("timeout", "seconds"),
    [(60, 60), ("60", 60), ("0060", 60), ("0", 0)],
    ids=["integer", "quoted", "leading-zeros", "quoted-zero"],
)
def test_tool_invoke_uses_configured_timeout(case, timeout, seconds):
    secret = "secret-config-value"
    toolset, tool = _load_tool(case, {"timeout": timeout, "api_token": secret})
    assert tool._build_context(dict(case.params))["config"] == {"timeout": seconds}
    assert toolset.config == {"timeout": timeout, "api_token": secret}

    result, mock_run = _invoke(tool, case)

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.return_code == 0
    assert result.invocation == _expected_command(case, seconds)
    mock_run.assert_called_once()
    rendered_command = mock_run.call_args.args[0]
    assert secret not in rendered_command
    assert "api_token" not in rendered_command


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
def test_tool_invoke_without_override_uses_yaml_default_timeout(case):
    toolset, tool = _load_tool(case)
    assert toolset.config == {"timeout": 300}

    result, mock_run = _invoke(tool, case)

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == _expected_command(case, 300)
    mock_run.assert_called_once()


@pytest.mark.parametrize(
    "missing_config",
    [None, {}, {"unrelated": "ignored"}],
    ids=["none", "empty", "without_timeout"],
)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
def test_missing_timeout_uses_template_fallback(case, missing_config):
    toolset, tool = _load_tool(case)
    toolset.config = missing_config

    result, mock_run = _invoke(tool, case)

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == _expected_command(case, case.fallback_timeout)
    mock_run.assert_called_once()


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
def test_model_supplied_config_cannot_override_toolset_timeout(case):
    _, tool = _load_tool(case, {"timeout": 60})

    result, mock_run = _invoke(tool, case, extra_params={"config": "default"})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == _expected_command(case, 60)
    mock_run.assert_called_once()
    assert "config" not in result.invocation


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
def test_render_context_exposes_only_validated_timeout(case):
    secret = "secret-config-value"
    _, tool = _load_tool(
        case,
        {
            "timeout": 60,
            "api_token": secret,
            "nested": {"token": secret},
        },
    )

    context = tool._build_context(
        {**case.params, "config": {"timeout": 999, "api_token": secret}}
    )

    assert context["config"] == {"timeout": 60}
    assert secret not in str(context["config"])
    assert "api_token" not in context["config"]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
def test_parameterized_one_liner_is_safe(case):
    secret = "secret-config-value"
    _, tool = _load_tool(case, {"timeout": 60, "api_token": secret})

    one_liner = tool.get_parameterized_one_liner(dict(case.params))

    assert one_liner
    assert one_liner in {tool.name, _expected_command(case, 60)}
    assert "secret-config-value" not in one_liner
    assert "api_token" not in one_liner
    assert "config" not in one_liner


@pytest.mark.parametrize(
    "bad_timeout",
    [
        pytest.param(True, id="true"),
        pytest.param(False, id="false"),
        pytest.param(-1, id="negative"),
        pytest.param(1.5, id="float"),
        pytest.param(None, id="none"),
        pytest.param([], id="list"),
        pytest.param({}, id="dict"),
        pytest.param("", id="empty"),
        pytest.param("-1", id="quoted-negative"),
        pytest.param("+60", id="plus-sign"),
        pytest.param(" 60", id="leading-space"),
        pytest.param("60 ", id="trailing-space"),
        pytest.param("60\n", id="trailing-newline"),
        pytest.param("60.0", id="quoted-float"),
        pytest.param("6_0", id="underscore"),
        pytest.param("\uff16\uff10", id="non-ascii-digits"),
        pytest.param("60; echo unsafe", id="shell-command"),
    ],
)
def test_invalid_timeout_is_rejected_before_subprocess(bad_timeout):
    case = CASES[0]
    _, tool = _load_tool(case, {"timeout": bad_timeout})
    context = create_mock_tool_invoke_context(tool_name=case.tool)

    with patch("holmes.core.tools.subprocess.run") as mock_run:
        with pytest.raises(ValueError, match="timeout"):
            tool.invoke(dict(case.params), context)

    mock_run.assert_not_called()


@pytest.mark.parametrize(
    "timeout",
    [0, 86401, 1_000_000_000],
    ids=["zero_disables_timeout", "above_old_cap", "large_integer"],
)
@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
def test_non_negative_integer_timeouts_are_passed_through(case, timeout):
    _, tool = _load_tool(case, {"timeout": timeout})

    result, mock_run = _invoke(tool, case)

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == _expected_command(case, timeout)
    mock_run.assert_called_once()


def test_non_mapping_toolset_config_is_rejected_before_subprocess():
    case = CASES[0]
    toolset, tool = _load_tool(case)
    toolset.config = "not-a-mapping"
    context = create_mock_tool_invoke_context(tool_name=case.tool)

    with patch("holmes.core.tools.subprocess.run") as mock_run:
        with pytest.raises(ValueError, match="mapping"):
            tool.invoke(dict(case.params), context)

    mock_run.assert_not_called()


def test_unaffected_cilium_tool_does_not_receive_runtime_config():
    toolsets = {ts.name: ts for ts in load_toolsets_from_file(str(CILIUM_YAML))}
    cilium_status = next(
        tool for tool in toolsets["cilium/core"].tools if tool.name == "cilium_status"
    )

    assert "config" not in cilium_status._build_context({})


def test_other_yaml_tools_keep_config_parameter():
    explicit = YAMLTool(
        name="custom_config_tool",
        description="uses an ordinary config parameter",
        command="echo {{ config }}",
        parameters={"config": ToolParameter(description="ordinary argument")},
    )

    assert "config" in explicit.parameters
    assert (
        "config" in explicit.get_openai_format()["function"]["parameters"]["properties"]
    )
    assert "value" in explicit.get_parameterized_one_liner({"config": "value"})

    inferred = YAMLTool(
        name="inferred_config_tool",
        description="uses an inferred ordinary config parameter",
        command="echo {{ config }}",
    )
    assert "config" in inferred.parameters


def test_literal_config_timeout_text_through_yaml_keeps_ordinary_config_parameter(
    tmp_path,
):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/literal",
        {
            "description": "literal config.timeout compatibility",
            "enabled": True,
            "config": {"timeout": 60, "api_token": "secret-config-value"},
            "tools": [
                {
                    "name": "ordinary_config_tool",
                    "description": "uses an ordinary config parameter",
                    "command": "echo config.timeout {{ config }}",
                }
            ],
        },
    )
    tool = toolset.tools[0]

    assert "config" in tool.parameters
    properties = tool.get_openai_format()["function"]["parameters"]["properties"]
    assert "config" in properties
    assert "api_token" not in properties
    assert tool.get_parameterized_one_liner({"config": "user-value"}) == (
        "echo config.timeout user-value"
    )

    result, mock_run = _invoke_custom_tool(tool, {"config": "user-value"})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == "echo config.timeout user-value"
    mock_run.assert_called_once()


@pytest.mark.parametrize(
    ("command", "expected_invocation"),
    [
        ("echo config.timeout {{ config }}", "echo config.timeout user-value"),
        ("echo {# config.timeout #}{{ config }}", "echo user-value"),
        (
            'echo {{ "config.timeout" }} {{ config }}',
            "echo config.timeout user-value",
        ),
        ("# config.timeout\necho {{ config }}", "# config.timeout\necho user-value"),
        (
            "#} {{ config.timeout | default(30) }}\necho {{ config }}",
            "#} 30\necho user-value",
        ),
    ],
    ids=[
        "literal-text",
        "jinja-comment",
        "jinja-string",
        "shell-comment",
        "shell-comment-with-literal-closer",
    ],
)
def test_config_timeout_in_non_expression_context_does_not_bind_runtime_config(
    command, expected_invocation
):
    tool = YAMLTool(
        name="ordinary_config_tool",
        description="uses an ordinary config parameter",
        command=command,
    )

    assert "config" in tool.parameters
    assert "config" in tool.get_openai_format()["function"]["parameters"]["properties"]
    assert tool.get_parameterized_one_liner({"config": "user-value"}) == (
        expected_invocation
    )
    assert tool._build_context({"config": "user-value"})["config"] == "user-value"

    result, mock_run = _invoke_custom_tool(tool, {"config": "user-value"})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == expected_invocation
    mock_run.assert_called_once()


def test_explicit_config_parameter_keeps_schema_and_runtime_value(tmp_path):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/explicit-string-config",
        {
            "description": "explicit string config compatibility",
            "enabled": True,
            "config": {"timeout": 60},
            "tools": [
                {
                    "name": "explicit_config_tool",
                    "description": "uses an explicitly declared config parameter",
                    "command": "echo config.timeout {{ config }}",
                    "parameters": {
                        "config": {
                            "type": "string",
                            "description": "Caller supplied config label",
                            "required": True,
                        }
                    },
                }
            ],
        },
    )
    tool = toolset.tools[0]

    assert "config" in tool.parameters
    assert "config" in tool.get_openai_format()["function"]["parameters"]["properties"]

    result, mock_run = _invoke_custom_tool(tool, {"config": "user-value"})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == "echo config.timeout user-value"
    mock_run.assert_called_once()


def test_explicit_config_parameter_takes_priority_for_config_timeout_attribute(
    tmp_path,
):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/explicit-string-config-attribute",
        {
            "description": "explicit string config compatibility",
            "enabled": True,
            "config": {"timeout": 60},
            "tools": [
                {
                    "name": "explicit_config_attribute_tool",
                    "description": "uses an explicitly declared config parameter",
                    "command": 'echo {{ config.timeout | default("caller-fallback") }}',
                    "parameters": {
                        "config": {
                            "type": "string",
                            "description": "Caller supplied config label",
                            "required": True,
                        }
                    },
                }
            ],
        },
    )
    tool = toolset.tools[0]

    assert "config" in tool.parameters
    assert "config" in tool.get_openai_format()["function"]["parameters"]["properties"]

    result, mock_run = _invoke_custom_tool(tool, {"config": "user-value"})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == "echo caller-fallback"
    assert "60" not in result.invocation
    mock_run.assert_called_once()


def test_malformed_yaml_template_is_not_swallowed_by_one_liner(tmp_path):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/bad-template",
        {
            "description": "malformed template compatibility",
            "enabled": True,
            "tools": [
                {
                    "name": "bad_template_tool",
                    "description": "contains malformed Jinja",
                    "command": "echo {{ unclosed",
                }
            ],
        },
    )
    tool = toolset.tools[0]

    with pytest.raises(TemplateSyntaxError):
        tool.get_parameterized_one_liner({})


def test_runtime_config_one_liner_hides_generic_config_reference(tmp_path):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/runtime-config-description",
        {
            "description": "runtime config one-liner",
            "enabled": True,
            "config": {"timeout": 60},
            "tools": [
                {
                    "name": "runtime_config_tool",
                    "description": "uses runtime config in one-liner",
                    "command": "timeout {{ config.timeout }} echo ok",
                    "user_description": "Running with {{ config }}",
                }
            ],
        },
    )
    tool = toolset.tools[0]

    assert tool._uses_toolset_timeout()
    assert tool.get_parameterized_one_liner({}) == tool.name


def test_command_and_script_inspect_only_active_command_template(tmp_path):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/dual-command-and-script",
        {
            "description": "dual template command priority",
            "enabled": True,
            "config": {"timeout": 60},
            "tools": [
                {
                    "name": "dual_template_tool",
                    "description": "command and script are both declared",
                    "command": "echo {{ config }}",
                    "script": (
                        "timeout {{ config.timeout | default(30) }} echo inactive"
                    ),
                }
            ],
        },
    )
    tool = toolset.tools[0]

    assert not tool._uses_toolset_timeout()
    assert "config" in tool.parameters
    properties = tool.get_openai_format()["function"]["parameters"]["properties"]
    assert "config" in properties
    assert tool.get_parameterized_one_liner({"config": "user-value"}) == (
        "echo user-value"
    )

    result, mock_run = _invoke_custom_tool(tool, {"config": "user-value"})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == "echo user-value"
    mock_run.assert_called_once()


def test_command_and_script_active_command_uses_runtime_timeout(tmp_path):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/dual-command-runtime-timeout",
        {
            "description": "dual template active command timeout",
            "enabled": True,
            "config": {"timeout": 60},
            "tools": [
                {
                    "name": "dual_runtime_timeout_tool",
                    "description": "active command uses toolset timeout",
                    "command": "timeout {{ config.timeout | default(30) }} echo active",
                    "script": "echo {{ config }}",
                }
            ],
        },
    )
    tool = toolset.tools[0]

    assert tool._uses_toolset_timeout()
    properties = tool.get_openai_format()["function"]["parameters"]["properties"]
    assert "config" not in properties
    assert tool.get_parameterized_one_liner({}) == tool.name

    result, mock_run = _invoke_custom_tool(tool, {})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == "timeout 60 echo active"
    mock_run.assert_called_once()


def test_script_only_runtime_timeout_is_injected_and_config_hidden(tmp_path):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/script-only-timeout",
        {
            "description": "script-only timeout tool",
            "enabled": True,
            "config": {"timeout": 60},
            "tools": [
                {
                    "name": "script_only_tool",
                    "description": "uses only a script template",
                    "script": "timeout {{ config.timeout | default(30) }} echo ok",
                }
            ],
        },
    )
    tool = toolset.tools[0]

    assert tool._uses_toolset_timeout()
    properties = tool.get_openai_format()["function"]["parameters"]["properties"]
    assert "config" not in properties
    assert tool.get_parameterized_one_liner({}) == tool.name

    result, mock_run = _invoke_custom_tool(tool, {})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == "timeout 60 echo ok"
    assert mock_run.call_count == 2


def test_script_only_without_timeout_override_uses_template_fallback(tmp_path):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/script-only-fallback",
        {
            "description": "script-only timeout fallback",
            "enabled": True,
            "config": {"timeout": 60},
            "tools": [
                {
                    "name": "script_fallback_tool",
                    "description": "uses only a script template",
                    "script": "timeout {{ config.timeout | default(30) }} echo ok",
                }
            ],
        },
    )
    override = load_toolsets_from_config(
        {
            "custom/script-only-fallback": {
                "enabled": True,
                "config": {"api_token": "secret-config-value"},
            }
        },
        strict_check=False,
    )[0]
    toolset.override_with(override)
    tool = toolset.tools[0]

    assert toolset.config == {"api_token": "secret-config-value"}

    result, mock_run = _invoke_custom_tool(tool, {})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == "timeout 30 echo ok"
    assert mock_run.call_count == 2


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.tool)
def test_override_without_timeout_replaces_config_and_uses_template_fallback(case):
    toolset, tool = _load_tool(case, {"api_token": "secret-config-value"})

    assert toolset.config == {"api_token": "secret-config-value"}

    result, mock_run = _invoke(tool, case)

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation == _expected_command(case, case.fallback_timeout)
    mock_run.assert_called_once()


@pytest.mark.parametrize(
    ("command", "expected_invocation"),
    [
        (
            "{# note\n#}\ntimeout {{ config.timeout | default(30) }} echo ok",
            "timeout 60 echo ok",
        ),
        (
            "{# note\n#}timeout {{ config.timeout | default(30) }} echo ok",
            "timeout 60 echo ok",
        ),
        (
            "{# note\n# x #}timeout {{ config.timeout | default(30) }} echo ok",
            "timeout 60 echo ok",
        ),
        (
            "\x0b# note\ntimeout {{ config.timeout | default(30) }} echo ok",
            "# note\ntimeout 60 echo ok",
        ),
    ],
    ids=[
        "closer-on-own-line",
        "expression-after-closer",
        "comment-text-before-closer",
        "vertical-tab-is-not-a-jinja-newline",
    ],
)
def test_comments_preserve_runtime_timeout(tmp_path, command, expected_invocation):
    toolset = _load_custom_toolset(
        tmp_path,
        "custom/multiline-jinja-comment",
        {
            "description": "multiline Jinja comment timeout",
            "enabled": True,
            "config": {"timeout": 60, "api_token": "secret-config-value"},
            "tools": [
                {
                    "name": "multiline_comment_tool",
                    "description": "uses a multiline Jinja comment",
                    "command": command,
                }
            ],
        },
    )
    tool = toolset.tools[0]

    assert tool._uses_toolset_timeout()
    properties = tool.get_openai_format()["function"]["parameters"]["properties"]
    assert "config" not in properties
    assert "api_token" not in str(tool.get_openai_format())
    assert tool.get_parameterized_one_liner({}) == tool.name

    result, mock_run = _invoke_custom_tool(tool, {})

    assert result.status == StructuredToolResultStatus.SUCCESS
    assert result.invocation.strip() == expected_invocation
    mock_run.assert_called_once()


def test_parameter_inference_keeps_arguments_after_jinja_comment():
    tool = YAMLTool(
        name="commented_tool",
        description="uses a parameter after a multiline Jinja comment",
        command=(
            "{# {{ ignored }}\n"
            "# x #}timeout {{ config.timeout | default(30) }} echo {{ target }}\n"
            "# {{ also_ignored }}"
        ),
    )

    assert set(tool.parameters) == {"target"}
