import sys
from pathlib import Path

import pytest
import yaml

import server
from holmes.config import Config
from holmes.core.tools import ToolsetStatusEnum, ToolsetTag

STDIO_SERVER = Path(__file__).parent / "stdio_server.py"
TAGS = [ToolsetTag.CORE, ToolsetTag.CLUSTER]


def _stdio_server(sessions: Path, server_script: str, **server_fields) -> dict:
    """A stdio MCP server entry that appends a line to `sessions` each time
    Holmes opens a session to it."""
    return {
        "description": "Example MCP server",
        "config": {
            "mode": "stdio",
            "command": "sh",
            "args": ["-c", f"echo >> {sessions}; {server_script}"],
        },
        **server_fields,
    }


def _mcp_config(tmp_path: Path, server_script: str, **server_fields) -> tuple[Config, Path]:
    sessions = tmp_path / "sessions"
    config = Config(
        mcp_servers={"example": _stdio_server(sessions, server_script, **server_fields)}
    )
    return config, sessions


def _sessions_opened(sessions: Path) -> int:
    return len(sessions.read_text().splitlines()) if sessions.exists() else 0


def _example(config: Config):
    executor = config.cached_tool_executor
    return next(t for t in executor.toolsets if t.name == "example")


def _refresh(config: Config) -> None:
    config.refresh_tool_executor(None, toolset_tag_filter=TAGS)


WORKING_SERVER = f"exec {sys.executable} {STDIO_SERVER}"


def test_without_interval_every_refresh_checks_the_server(tmp_path):
    config, sessions = _mcp_config(tmp_path, WORKING_SERVER)

    for expected in (1, 2, 3):
        _refresh(config)
        assert _sessions_opened(sessions) == expected


@pytest.mark.parametrize(
    "server_script, status",
    [(WORKING_SERVER, ToolsetStatusEnum.ENABLED), ("exit 1", ToolsetStatusEnum.FAILED)],
    ids=["working", "failing"],
)
def test_interval_checks_once_per_interval(tmp_path, clock, server_script, status):
    config, sessions = _mcp_config(tmp_path, server_script, status_refresh_interval_seconds=3600)

    _refresh(config)
    assert _sessions_opened(sessions) == 1

    for interval_number in (1, 2):
        clock(300)
        _refresh(config)
        clock(300)
        _refresh(config)
        assert _sessions_opened(sessions) == interval_number
        assert _example(config).status == status

        clock(3000)
        _refresh(config)
        assert _sessions_opened(sessions) == interval_number + 1


def test_carried_over_server_keeps_its_tools(tmp_path, clock):
    config, sessions = _mcp_config(tmp_path, WORKING_SERVER, status_refresh_interval_seconds=3600)
    _refresh(config)

    clock(300)
    _refresh(config)
    assert _sessions_opened(sessions) == 1
    assert {t.mcp_tool_name for t in _example(config).tools} >= {"greet", "add"}
    assert "greet" in config.cached_tool_executor.tools_by_name


def test_failed_server_with_interval_does_not_shorten_the_refresh_loop(tmp_path, monkeypatch):
    with_interval, _ = _mcp_config(tmp_path, "exit 1", status_refresh_interval_seconds=3600)
    _refresh(with_interval)
    assert _example(with_interval).status == ToolsetStatusEnum.FAILED
    monkeypatch.setattr(server, "config", with_interval)
    assert server._failed_mcp_toolset_names() == []

    without_interval, _ = _mcp_config(tmp_path, "exit 1")
    _refresh(without_interval)
    assert _example(without_interval).status == ToolsetStatusEnum.FAILED
    monkeypatch.setattr(server, "config", without_interval)
    assert server._failed_mcp_toolset_names() == ["example"]


def test_carried_over_server_keeps_its_tools_when_the_executor_is_rebuilt(tmp_path, clock):
    sessions = tmp_path / "sessions"
    other_down = tmp_path / "other_down"
    config = Config(
        mcp_servers={
            "example": _stdio_server(sessions, WORKING_SERVER, status_refresh_interval_seconds=3600),
            "other": _stdio_server(
                tmp_path / "other_sessions", f"test -e {other_down} && exit 1; {WORKING_SERVER}"
            ),
        }
    )
    _refresh(config)
    executor_before = config.cached_tool_executor

    other_down.touch()
    clock(300)
    _refresh(config)

    executor = config.cached_tool_executor
    assert executor is not executor_before
    assert next(t for t in executor.toolsets if t.name == "other").status == ToolsetStatusEnum.FAILED
    assert _sessions_opened(sessions) == 1
    assert _example(config).status == ToolsetStatusEnum.ENABLED
    assert "greet" in executor.tools_by_name


def test_reload_checks_the_server_inside_its_interval(tmp_path):
    config, sessions = _mcp_config(tmp_path, WORKING_SERVER, status_refresh_interval_seconds=3600)
    _refresh(config)

    config.reload_toolsets()
    _refresh(config)
    assert _sessions_opened(sessions) == 2


def test_refresh_keeps_an_executor_rebuilt_while_it_ran(tmp_path, monkeypatch):
    """An admin reload can rebuild the executor while a refresh runs its
    checks. The refresh must not replace that executor with the one it built
    from the config it started with, but still reports the change it found,
    so the server syncs the toolset statuses to the platform."""
    server_down = tmp_path / "server_down"
    config, _ = _mcp_config(tmp_path, f"test -e {server_down} && exit 1; {WORKING_SERVER}")
    _refresh(config)
    assert _example(config).status == ToolsetStatusEnum.ENABLED

    refresh_toolsets = config.toolset_manager.refresh_toolsets_and_get_changes
    rebuilt = []

    def refresh_then_admin_reload(*args, **kwargs):
        result = refresh_toolsets(*args, **kwargs)
        # The reload clears the cache, so this refresh rebuilds the executor
        # from the reloaded toolset manager.
        config.reload_toolsets()
        _refresh(config)
        rebuilt.append(config.cached_tool_executor)
        return result

    monkeypatch.setattr(config.toolset_manager, "refresh_toolsets_and_get_changes", refresh_then_admin_reload)
    server_down.touch()

    # The server went down, so the refresh finds a change it would apply.
    changes = config.refresh_tool_executor(None, toolset_tag_filter=TAGS)
    assert config.cached_tool_executor is rebuilt[0]
    assert changes == [("example", "enabled", "failed")]
    assert _example(config).status == ToolsetStatusEnum.FAILED


def _write_custom_toolsets(toolsets_file: Path, sessions: Path, **server_fields) -> None:
    server_entry = _stdio_server(sessions, WORKING_SERVER, status_refresh_interval_seconds=3600, **server_fields)
    toolsets_file.write_text(yaml.dump({"mcp_servers": {"example": server_entry}}))


def test_toolset_re_enabled_inside_its_interval_is_checked(tmp_path, clock):
    sessions = tmp_path / "sessions"
    toolsets_file = tmp_path / "toolsets.yaml"

    _write_custom_toolsets(toolsets_file, sessions, enabled=True)
    config = Config(custom_toolsets=[toolsets_file])
    _refresh(config)
    assert _sessions_opened(sessions) == 1

    _write_custom_toolsets(toolsets_file, sessions, enabled=False)
    clock(300)
    _refresh(config)
    assert _example(config).status == ToolsetStatusEnum.DISABLED

    _write_custom_toolsets(toolsets_file, sessions, enabled=True)
    clock(300)
    _refresh(config)
    assert _sessions_opened(sessions) == 2
    assert _example(config).status == ToolsetStatusEnum.ENABLED
    assert "greet" in config.cached_tool_executor.tools_by_name


def test_toolset_edited_inside_its_interval_is_checked(tmp_path, clock):
    sessions = tmp_path / "sessions"
    toolsets_file = tmp_path / "toolsets.yaml"

    _write_custom_toolsets(toolsets_file, sessions)
    config = Config(custom_toolsets=[toolsets_file])
    _refresh(config)

    _write_custom_toolsets(toolsets_file, sessions, approval_required_tools=["greet"])
    clock(300)
    _refresh(config)
    assert _sessions_opened(sessions) == 2

    clock(300)
    _refresh(config)
    assert _sessions_opened(sessions) == 2


def test_config_only_custom_toolset_edit_rebuilds_executor(tmp_path, clock):
    sessions = tmp_path / "sessions"
    toolsets_file = tmp_path / "toolsets.yaml"

    _write_custom_toolsets(toolsets_file, sessions)
    config = Config(custom_toolsets=[toolsets_file])
    _refresh(config)
    executor_before = config.cached_tool_executor

    _write_custom_toolsets(toolsets_file, sessions, approval_required_tools=["greet"])
    clock(300)
    _refresh(config)

    assert config.cached_tool_executor is not executor_before
    assert _example(config).approval_required_tools == ["greet"]
