"""Tests for holmes.core.tools helpers."""

from io import StringIO
from typing import Dict

from rich.console import Console

from holmes.core.tools import (
    StructuredToolResult,
    StructuredToolResultStatus,
    Tool,
    ToolInvokeContext,
    Toolset,
    ToolsetStatusEnum,
    print_data_source_note,
)


class DummyTool(Tool):
    def __init__(self):
        super().__init__(name="dummy_tool_name", description="tool description")

    def _invoke(self, params: dict, context: ToolInvokeContext) -> StructuredToolResult:
        return StructuredToolResult(status=StructuredToolResultStatus.SUCCESS, data="")

    def get_parameterized_one_liner(self, params: Dict) -> str:
        return ""


class MockToolset(Toolset):
    def __init__(self, config: dict):
        if not config.get("description"):
            config["description"] = config.get("name")
        if config.get("enabled") is None:
            config["enabled"] = True
        config["tools"] = [DummyTool()]

        super().__init__(**config)
        if self.enabled:
            self.check_prerequisites()


class TestPrintDataSourceNote:
    """Regression test for #2356: surface unavailable toolsets in CLI output."""

    def _make_toolset(self, name, status, error=None):
        ts = MockToolset({"name": name, "description": f"desc for {name}"})
        ts.status = status
        ts.error = error
        return ts

    def test_prints_failed_and_disabled_toolsets(self):
        console = Console(file=StringIO(), force_terminal=False)
        toolsets = [
            self._make_toolset("prometheus", ToolsetStatusEnum.ENABLED),
            self._make_toolset(
                "elasticsearch/data", ToolsetStatusEnum.FAILED, "connection refused"
            ),
            self._make_toolset("github", ToolsetStatusEnum.DISABLED),
        ]
        print_data_source_note(toolsets, console)
        output = console.file.getvalue()
        assert "elasticsearch/data" in output
        assert "failed" in output
        assert "connection refused" in output
        assert "github" in output
        assert "not configured" in output
        assert "prometheus" not in output

    def test_no_output_when_all_enabled(self):
        console = Console(file=StringIO(), force_terminal=False)
        toolsets = [self._make_toolset("prometheus", ToolsetStatusEnum.ENABLED)]
        print_data_source_note(toolsets, console)
        assert console.file.getvalue() == ""

    def test_error_and_name_rendered_as_data_not_markup(self):
        # Prerequisite errors can carry arbitrary upstream text; bracketed
        # content must print literally instead of being parsed as Rich markup
        # (swallowed tags, or a MarkupError that interrupts delivery).
        console = Console(file=StringIO(), force_terminal=False, width=200)
        toolsets = [
            self._make_toolset(
                "es/[api_key]", ToolsetStatusEnum.FAILED, "auth [api_key] rejected [/data]"
            ),
        ]
        print_data_source_note(toolsets, console)
        output = console.file.getvalue()
        assert "es/[api_key]" in output
        assert "auth [api_key] rejected [/data]" in output
