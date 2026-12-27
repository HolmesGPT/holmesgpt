from typing import Dict

from holmes.core.tools import (
    StaticPrerequisite,
    StructuredToolResult,
    StructuredToolResultStatus,
    Tool,
    ToolInvokeContext,
    Toolset,
)
from holmes.plugins.prompts import load_and_render_prompt

template = "builtin://_toolsets_instructions.jinja2"
DOCS_BASE = "https://holmesgpt.dev/latest/data-sources/builtin-toolsets/"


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


def test_renders_single_toolset_with_instructions():
    """Test that template properly renders toolsets with llm_instructions."""
    toolsets = [
        MockToolset({"name": "Tool1", "llm_instructions": ""}),
        MockToolset({"name": "Tool2", "llm_instructions": ""}),
        MockToolset({"name": "Tool3", "llm_instructions": "\nInstructions for Tool3"}),
        MockToolset({"name": "Tool4", "llm_instructions": ""}),
        MockToolset({"name": "Tool5", "llm_instructions": ""}),
    ]
    result = load_and_render_prompt(template, {"toolsets": toolsets})
    print(f"** result:\n{result}")
    assert "# Available Toolsets\n" in result
    assert "## Tool3\n\nInstructions for Tool3" in result


def test_renders_toolsets_with_instructions():
    """Test that template properly renders toolsets with llm_instructions."""
    toolsets = [
        MockToolset({"name": "Tool1", "llm_instructions": "\nInstructions for Tool1"}),
        MockToolset({"name": "Tool2", "llm_instructions": ""}),
        MockToolset({"name": "Tool3", "llm_instructions": "\nInstructions for Tool3"}),
        MockToolset({"name": "Tool4", "llm_instructions": ""}),
        MockToolset({"name": "Tool5", "llm_instructions": "\nInstructions for Tool5"}),
    ]
    result = load_and_render_prompt(template, {"toolsets": toolsets})
    print(f"** result:\n{result}")
    assert "# Available Toolsets\n" in result
    assert "## Tool1\n\nInstructions for Tool1" in result
    assert "## Tool3\n\nInstructions for Tool3" in result
    assert "## Tool5\n\nInstructions for Tool5" in result


def test_renders_disabled_toolsets():
    toolsets = [
        MockToolset(
            {"name": "Toolset1", "description": "this is tool 1", "enabled": False}
        ),
        MockToolset(
            {
                "name": "default/core",
                "enabled": False,
                "docs_url": f"{DOCS_BASE}default/",
            }
        ),
        MockToolset(
            {
                "name": "other/core",
                "enabled": False,
                "docs_url": f"{DOCS_BASE}other-page/#anchor",
            }
        ),
        MockToolset(
            {
                "name": "Toolset2",
                "description": "this is tool 2",
                "enabled": True,
                "docs_url": "https://example.com",
                "prerequisites": [
                    StaticPrerequisite(
                        enabled=False, disabled_reason="Health check failed"
                    )
                ],
            }
        ),
    ]
    result = load_and_render_prompt(template, {"toolsets": toolsets})
    expected = f"""
* Toolset1: this is tool 1 [no docs]
* default/core: default/core
* other/core: other/core [setup: {DOCS_BASE}other-page/#anchor]
* Toolset2 (FAILED, error: Health check failed): this is tool 2 [setup: https://example.com]
""".strip()
    print(f"** result:\n{result}")
    print(f"** expected:\n{expected}")
    assert expected in result
    assert f"`{DOCS_BASE}<name before any slash>/`" in result


class TestPrintDataSourceNote:
    """Regression test for #2356: surface unavailable toolsets in CLI output."""

    def _make_toolset(self, name, status, error=None):
        ts = MockToolset({"name": name, "description": f"desc for {name}"})
        ts.status = status
        ts.error = error
        return ts

    def test_prints_failed_and_disabled_toolsets(self):
        from io import StringIO

        from rich.console import Console

        from holmes.core.tools import ToolsetStatusEnum, print_data_source_note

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
        from io import StringIO

        from rich.console import Console

        from holmes.core.tools import ToolsetStatusEnum, print_data_source_note

        console = Console(file=StringIO(), force_terminal=False)
        toolsets = [self._make_toolset("prometheus", ToolsetStatusEnum.ENABLED)]
        print_data_source_note(toolsets, console)
        assert console.file.getvalue() == ""
