"""
Tests for the subprocess timeout added to Tool.__execute_subprocess().

Regression coverage for: a script/command tool (e.g. kubernetes/core's
kubectl-based tools) whose underlying subprocess stalls forever (for example
an apiserver connection that accepts the TCP handshake but never responds)
used to block the calling thread indefinitely and leak the child process.
`__execute_subprocess()` now bounds every run with `TOOL_SUBPROCESS_TIMEOUT_SECONDS`
and kills the whole process group on timeout, not just the immediate shell
child, so any grandchild process (e.g. `kubectl`) spawned by the command is
also reaped.
"""

import os
import signal
import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from holmes.common.env_vars import TOOL_SUBPROCESS_TIMEOUT_SECONDS
from holmes.core.tools import (
    StructuredToolResultStatus,
    YAMLTool,
    _running_tool_processes,
    forward_sigint_to_tool_commands,
)
from tests.conftest import create_mock_tool_invoke_context


def _make_tool(command: str) -> YAMLTool:
    return YAMLTool(name="test-tool", description="test tool", command=command)


class TestSubprocessTimeoutConfig:
    def test_default_timeout_is_positive(self):
        assert TOOL_SUBPROCESS_TIMEOUT_SECONDS > 0


class TestExecuteSubprocessTimeout:
    def test_fast_command_completes_normally(self):
        tool = _make_tool("echo hello")
        context = create_mock_tool_invoke_context()

        result = tool._invoke(params={}, context=context)

        assert result.return_code == 0
        assert result.status == StructuredToolResultStatus.SUCCESS
        assert "hello" in result.data

    def test_slow_command_is_killed_after_timeout(self, monkeypatch):
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
        tool = _make_tool("sleep 30")
        context = create_mock_tool_invoke_context()

        start = time.time()
        result = tool._invoke(params={}, context=context)
        elapsed = time.time() - start

        # Must not have blocked anywhere near the full 30s sleep.
        assert elapsed < 10
        assert result.return_code == 124
        assert result.status == StructuredToolResultStatus.ERROR
        assert "timed out" in result.data.lower()

    def test_partial_output_before_timeout_is_preserved(self, monkeypatch):
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
        tool = _make_tool("echo partial-output; sleep 30")
        context = create_mock_tool_invoke_context()

        result = tool._invoke(params={}, context=context)

        assert result.return_code == 124
        assert "partial-output" in result.data
        assert "timed out" in result.data.lower()

    def test_grandchild_process_is_also_killed(self, tmp_path, monkeypatch):
        """Regression test for the reported bug: killing only the direct shell
        child (as plain subprocess.run(timeout=...) + .kill() would do) leaves
        a backgrounded grandchild (e.g. a stalled kubectl call) running
        forever. The whole process group must be killed."""
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
        pid_file = tmp_path / "grandchild.pid"
        command = f"sleep 30 & echo $! > {pid_file}; wait"
        tool = _make_tool(command)
        context = create_mock_tool_invoke_context()

        result = tool._invoke(params={}, context=context)
        assert result.return_code == 124

        # Give the kernel a brief moment to finish delivering SIGKILL.
        deadline = time.time() + 2
        grandchild_pid = int(pid_file.read_text().strip())
        alive = True
        while time.time() < deadline:
            try:
                os.kill(grandchild_pid, 0)
                alive = True
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.1)
        assert (
            not alive
        ), f"grandchild process {grandchild_pid} survived the timeout kill"

    def test_kill_race_condition_does_not_raise(self, monkeypatch):
        """If the process happens to exit on its own right before we signal
        it, os.killpg raises ProcessLookupError — this must be swallowed, not
        propagated as an unhandled exception."""
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 0.3)
        tool = _make_tool("sleep 30")
        context = create_mock_tool_invoke_context()

        # Perform the real kill so the spawned `sleep 30` process group is
        # actually reaped (avoiding an orphaned process), then raise
        # ProcessLookupError to simulate the race where the process had
        # already exited by the time killpg was called.
        real_killpg = os.killpg

        def killpg_then_raise(pgid, sig):
            try:
                real_killpg(pgid, sig)
            except ProcessLookupError:
                pass
            raise ProcessLookupError()

        with patch("os.killpg", side_effect=killpg_then_raise):
            result = tool._invoke(params={}, context=context)

        assert result.return_code == 124
        assert "timed out" in result.data.lower()

    @pytest.mark.parametrize("command", ["sleep 30"])
    def test_timeout_does_not_raise_unexpected_exception(self, monkeypatch, command):
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 0.3)
        tool = _make_tool(command)
        context = create_mock_tool_invoke_context()

        # Should never raise — the caller always gets back a StructuredToolResult.
        result = tool._invoke(params={}, context=context)
        assert result.return_code == 124

    def test_output_kept_if_pipe_still_held_after_kill(self):
        """A descendant that escaped the process group can keep the stdout pipe
        open, so the post-kill communicate() times out too. Output read before
        that must not be dropped."""
        process = MagicMock(pid=12345)
        process.communicate.side_effect = subprocess.TimeoutExpired(
            cmd="x", timeout=5, output=b"partial-output\n"
        )

        with patch("os.killpg"):
            output = YAMLTool._YAMLTool__kill_process_group_and_collect_output(process)

        assert output == "partial-output"

    def test_background_child_is_killed_after_shell_exits(self, monkeypatch):
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 1)
        tool = _make_tool("sleep 30 & echo pid=$!")

        result = tool._invoke(params={}, context=create_mock_tool_invoke_context())

        assert result.return_code == 124
        child_pid = int(result.data.split("pid=")[1].split()[0])
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        pytest.fail(f"background child {child_pid} survived the timeout")


class TestForwardSigint:
    """Tool commands run in their own session, so the terminal's Ctrl+C does not
    reach them; the CLI has to pass it on or it waits for them to finish."""

    @pytest.fixture(autouse=True)
    def restore_sigint_handler(self):
        original = signal.getsignal(signal.SIGINT)
        yield
        signal.signal(signal.SIGINT, original)

    def test_sigint_stops_running_command(self):
        received = []
        signal.signal(signal.SIGINT, lambda signum, frame: received.append(signum))
        forward_sigint_to_tool_commands()

        tool = _make_tool("sleep 30")
        context = create_mock_tool_invoke_context()
        results = []
        thread = threading.Thread(
            target=lambda: results.append(tool._invoke(params={}, context=context)),
            daemon=True,
        )
        thread.start()
        deadline = time.time() + 5
        while not _running_tool_processes and time.time() < deadline:
            time.sleep(0.01)
        assert _running_tool_processes
        time.sleep(0.3)  # let the shell start `sleep`

        os.kill(os.getpid(), signal.SIGINT)
        thread.join(timeout=5)

        assert not thread.is_alive()
        assert results[0].return_code != 0
        assert received == [signal.SIGINT]  # the previous handler still runs
        assert not _running_tool_processes

    def test_ignored_sigint_stays_ignored(self):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        forward_sigint_to_tool_commands()
        assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
