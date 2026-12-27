from unittest.mock import Mock

from holmes.core.tools import (
    CallablePrerequisite,
    ToolsetStatusEnum,
)
from holmes.core.tools_utils.tool_executor import ToolExecutor
from tests.conftest import create_mock_tool_invoke_context
from tests.mocks.toolset_mocks import DummyTool, SampleToolset


def test_tool_executor_invoke_with_icon_url():
    toolset = SampleToolset(icon_url="https://example.com/icon.png")
    toolset.status = ToolsetStatusEnum.ENABLED
    tool_executor = ToolExecutor(toolsets=[toolset])
    tool = tool_executor.get_tool_by_name("dummy_tool")
    assert tool.icon_url == "https://example.com/icon.png"

    context = create_mock_tool_invoke_context()
    result = tool.invoke({}, context)
    assert result.icon_url == "https://example.com/icon.png"


def test_ensure_toolset_initialized_no_lazy_init():
    """For toolsets that are fully initialized, returns None (no error)."""
    toolset = SampleToolset()
    toolset.status = ToolsetStatusEnum.ENABLED
    tool_executor = ToolExecutor(toolsets=[toolset])
    result = tool_executor.ensure_toolset_initialized("dummy_tool")
    assert result is None


def test_ensure_toolset_initialized_triggers_lazy_init():
    """For lazily loaded toolsets, ensure_toolset_initialized triggers full prerequisites."""
    mock_callable = Mock(return_value=(True, ""))
    prereq = CallablePrerequisite(callable=mock_callable)
    toolset = SampleToolset(prerequisites=[prereq], config={"key": "val"})

    # Simulate the cached loading path: config check only
    toolset.check_config_prerequisites()
    toolset.status = ToolsetStatusEnum.ENABLED
    assert toolset.needs_initialization

    tool_executor = ToolExecutor(toolsets=[toolset])
    mock_callable.assert_not_called()

    # First tool use triggers lazy init
    result = tool_executor.ensure_toolset_initialized("dummy_tool")
    assert result is None
    mock_callable.assert_called_once_with({"key": "val"})
    assert toolset.status == ToolsetStatusEnum.ENABLED
    assert not toolset.needs_initialization


def test_ensure_toolset_initialized_failure():
    """If lazy init fails, returns an error message string."""
    mock_callable = Mock(return_value=(False, "Connection refused"))
    prereq = CallablePrerequisite(callable=mock_callable)
    toolset = SampleToolset(prerequisites=[prereq], config={})

    toolset.check_config_prerequisites()
    toolset.status = ToolsetStatusEnum.ENABLED

    tool_executor = ToolExecutor(toolsets=[toolset])
    result = tool_executor.ensure_toolset_initialized("dummy_tool")
    assert isinstance(result, str)
    assert "failed to initialize" in result.lower()
    assert "Connection refused" in result


def test_ensure_toolset_initialized_unknown_tool():
    """For unknown tool names, returns None (no error)."""
    toolset = SampleToolset()
    toolset.status = ToolsetStatusEnum.ENABLED
    tool_executor = ToolExecutor(toolsets=[toolset])
    result = tool_executor.ensure_toolset_initialized("nonexistent_tool")
    assert result is None


def test_ensure_toolset_initialized_failure_blocks_subsequent_calls():
    """After lazy init fails, subsequent calls must still return an error.

    Regression test: previously, the second call would see needs_initialization=False
    (because _initialized was set to True after the first attempt) and return None,
    allowing tool execution against a FAILED toolset.
    """
    mock_callable = Mock(return_value=(False, "Connection refused"))
    prereq = CallablePrerequisite(callable=mock_callable)
    toolset = SampleToolset(prerequisites=[prereq], config={})

    toolset.check_config_prerequisites()
    toolset.status = ToolsetStatusEnum.ENABLED

    tool_executor = ToolExecutor(toolsets=[toolset])

    # First call: triggers lazy init, which fails
    result1 = tool_executor.ensure_toolset_initialized("dummy_tool")
    assert isinstance(result1, str)
    assert "Connection refused" in result1

    # Second call: must still return an error, not None
    result2 = tool_executor.ensure_toolset_initialized("dummy_tool")
    assert isinstance(result2, str)
    assert "unavailable" in result2.lower()
    assert "Connection refused" in result2

    # The callable should only have been invoked once (lazy init is not retried)
    mock_callable.assert_called_once()



class _ReshapingToolset(SampleToolset):
    """Toolset whose tool list changes during initialization.

    Stand-in for backends that prune unsupported tools (Azure Managed
    Prometheus) or add tools a capability probe discovered (Grafana's image
    renderer).
    """

    name: str = "reshaping_toolset"

    def __init__(self, reshape, **kwargs):
        super().__init__(**kwargs)
        self.tools = [
            DummyTool(name="base_tool"),
            DummyTool(name="dropped_by_init"),
            DummyTool(name="kept_tool"),
        ]
        self.prerequisites = [CallablePrerequisite(callable=reshape)]


def _reshaping_setup(reshape):
    toolset = _ReshapingToolset(reshape, config={"key": "val"})
    toolset.check_config_prerequisites()
    toolset.status = ToolsetStatusEnum.ENABLED
    return toolset


def test_catalog_drops_tools_initialization_removes():
    """A tool the initialized toolset no longer has must stop being advertised."""

    def reshape(config):
        toolset.tools = [t for t in toolset.tools if t.name != "dropped_by_init"]
        return True, ""

    toolset = _reshaping_setup(reshape)
    tool_executor = ToolExecutor(toolsets=[toolset])
    assert "dropped_by_init" in tool_executor.tools_by_name

    assert tool_executor.ensure_toolset_initialized("base_tool") is None
    assert "dropped_by_init" not in tool_executor.tools_by_name
    assert "base_tool" in tool_executor.tools_by_name
    assert "kept_tool" in tool_executor.tools_by_name


def test_catalog_gains_tools_initialization_adds():
    """A tool discovered during initialization must become advertised."""

    def reshape(config):
        toolset.tools.append(DummyTool(name="added_by_init"))
        return True, ""

    toolset = _reshaping_setup(reshape)
    tool_executor = ToolExecutor(toolsets=[toolset])
    assert "added_by_init" not in tool_executor.tools_by_name

    assert tool_executor.ensure_toolset_initialized("base_tool") is None
    assert "added_by_init" in tool_executor.tools_by_name


def test_catalog_refresh_leaves_other_toolsets_alone():
    """Refreshing one toolset must not disturb another's registrations."""

    def reshape(config):
        toolset.tools.append(DummyTool(name="added_by_init"))
        return True, ""

    toolset = _reshaping_setup(reshape)
    bystander = SampleToolset(name="bystander_toolset")
    bystander.status = ToolsetStatusEnum.ENABLED

    tool_executor = ToolExecutor(toolsets=[toolset, bystander])
    assert tool_executor.ensure_toolset_initialized("base_tool") is None

    assert "added_by_init" in tool_executor.tools_by_name
    assert tool_executor.get_tool_by_name("dummy_tool") is not None
    assert tool_executor.get_toolset_name("dummy_tool") == "bystander_toolset"


class _FakeMcpTool(DummyTool):
    """Stand-in for an MCP tool: raw server name plus collision-safe rename."""

    mcp_tool_name: str = ""
    toolset_name: str = ""

    @property
    def collision_safe_name(self) -> str:
        return f"{self.toolset_name}__{self.mcp_tool_name}"


def test_catalog_refresh_preserves_frontend_tools():
    """A frontend tool has no toolset owner; refresh must not replace it."""

    def reshape(config):
        toolset.tools.append(DummyTool(name="frontend_tool"))
        return True, ""

    toolset = _reshaping_setup(reshape)
    tool_executor = ToolExecutor(toolsets=[toolset])
    frontend = DummyTool(name="frontend_tool", description="frontend response")
    clone = tool_executor.clone_with_extra_tools([frontend])
    assert clone.get_tool_by_name("frontend_tool") is frontend

    assert clone.ensure_toolset_initialized("base_tool") is None
    assert clone.get_tool_by_name("frontend_tool") is frontend
    assert clone.get_toolset_name("frontend_tool") is None


def test_catalog_refresh_resolves_collisions_across_toolsets():
    """A collision found during lazy init must match a fresh construction.

    The MCP tool owning raw name X is re-registered under its collision-safe
    name when another toolset's initialization discovers X; the late backend
    tool takes the raw name.
    """

    def reshape(config):
        toolset_b.tools.append(DummyTool(name="call_x"))
        return True, ""

    toolset_a = SampleToolset(name="toolset_a")
    toolset_a.status = ToolsetStatusEnum.ENABLED
    toolset_a.tools = [
        _FakeMcpTool(name="call_x", mcp_tool_name="call_x", toolset_name="toolset_a")
    ]
    toolset_b = _reshaping_setup(reshape)

    tool_executor = ToolExecutor(toolsets=[toolset_a, toolset_b])
    # No collision yet: the MCP tool keeps its raw name.
    assert "call_x" in tool_executor.tools_by_name
    assert "toolset_a__call_x" not in tool_executor.tools_by_name

    assert tool_executor.ensure_toolset_initialized("base_tool") is None

    renamed = tool_executor.get_tool_by_name("toolset_a__call_x")
    assert renamed is not None
    assert tool_executor.get_toolset_name("toolset_a__call_x") == "toolset_a"
    late = tool_executor.get_tool_by_name("call_x")
    assert late is not None
    assert tool_executor.get_toolset_name("call_x") == "reshaping_toolset"
    assert late.name == "call_x"
    # The toolset's own instance is never renamed in place.
    assert toolset_a.tools[0].name == "call_x"
