from holmes.core.tools import StaticPrerequisite
from holmes.plugins.prompts import load_and_render_prompt
from tests.core.test_tools import MockToolset

template = "builtin://_toolsets_instructions.jinja2"
DOCS_BASE = "https://holmesgpt.dev/latest/data-sources/builtin-toolsets/"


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

