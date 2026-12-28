"""
Tests for the subprocess timeout added to Tool.__execute_subprocess().

Regression coverage for: a script/command tool (e.g. kubernetes/core's
kubectl-based tools) whose underlying subprocess stalls forever (for example
an apiserver connection that accepts the TCP handshake but never responds)
used to block the calling thread indefinitely and leak the child process.
`__execute_subprocess()` now bounds every run with `TOOL_SUBPROCESS_TIMEOUT_SECONDS`
and stops everything the command started on timeout, not just the immediate
shell child, so any grandchild process (e.g. `kubectl`) is also reaped.
"""

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

import holmes.plugins.toolsets as toolsets_package
from holmes.common.env_vars import TOOL_SUBPROCESS_TIMEOUT_SECONDS
from holmes.core.tools import (
    StructuredToolResultStatus,
    YAMLTool,
    _running_tool_processes,
    forward_terminal_signals_to_tool_commands,
)
from tests.conftest import create_mock_tool_invoke_context


def _make_tool(command: str, **kwargs) -> YAMLTool:
    return YAMLTool(
        name="test-tool", description="test tool", command=command, **kwargs
    )


def _wait_until_gone(pid: int, timeout: float = 5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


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
            output = YAMLTool._YAMLTool__terminate_session_and_collect_output(process)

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

    def test_command_in_its_own_process_group_is_killed(self, tmp_path, monkeypatch):
        """GNU `timeout` moves itself into a new process group, so killing only
        the shell's group would miss it (and the command it wraps)."""
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 1)
        script = tmp_path / "own_group.py"
        script.write_text(
            "import os, subprocess\n"
            "os.setpgid(0, 0)\n"
            "child = subprocess.Popen(['sleep', '30'])\n"
            "print(f'pid={child.pid}', flush=True)\n"
            "child.wait()\n"
        )
        tool = _make_tool(f"{sys.executable} {script}; true")

        start = time.time()
        result = tool._invoke(params={}, context=create_mock_tool_invoke_context())

        assert result.return_code == 124
        assert time.time() - start < 5  # did not wait for an escaped pipe holder
        assert _wait_until_gone(int(result.data.split("pid=")[1].split()[0]))

    def test_command_can_clean_up_on_sigterm(self, tmp_path, monkeypatch):
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 1)
        marker = tmp_path / "cleaned"
        # Output is redirected, so the grace period can't rely on the pipe.
        tool = _make_tool(
            f'bash -c \'trap "sleep 0.5; touch {marker}; exit" TERM; '
            "while :; do sleep 0.1; done' > /dev/null 2>&1; true"
        )

        result = tool._invoke(params={}, context=create_mock_tool_invoke_context())

        assert result.return_code == 124
        assert marker.exists()

    def test_command_ignoring_sigterm_is_killed(self, monkeypatch):
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 1)
        monkeypatch.setattr("holmes.core.tools._TERMINATE_GRACE_SECONDS", 0.5)
        tool = _make_tool("trap '' TERM; echo pid=$$; while :; do sleep 0.1; done")

        result = tool._invoke(params={}, context=create_mock_tool_invoke_context())

        assert result.return_code == 124
        assert _wait_until_gone(int(result.data.split("pid=")[1].split()[0]))

    def test_tool_timeout_overrides_default(self, monkeypatch):
        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 0.5)
        context = create_mock_tool_invoke_context()

        longer = _make_tool("sleep 1; echo done", timeout_seconds=10)
        assert longer._invoke(params={}, context=context).data == "done"

        monkeypatch.setattr("holmes.core.tools.TOOL_SUBPROCESS_TIMEOUT_SECONDS", 30)
        shorter = _make_tool("sleep 30", timeout_seconds=1)
        result = shorter._invoke(params={}, context=context)
        assert result.return_code == 124
        assert "after 1 seconds" in result.data

    def test_cilium_connectivity_tests_outlast_their_own_timeout(self):
        path = Path(toolsets_package.__file__).parent / "cilium.yaml"
        toolsets = yaml.safe_load(path.read_text())["toolsets"]
        tools = [
            YAMLTool(
                name=t["name"],
                description="",
                **{k: t[k] for k in ("command", "timeout_seconds") if k in t},
            )
            for toolset in toolsets.values()
            for t in toolset["tools"]
            if "default(600)" in t["command"]
        ]
        assert len(tools) == 2
        assert all(t.timeout_seconds and t.timeout_seconds > 600 for t in tools)


class TestForwardSignals:
    """Tool commands run in their own session, so the terminal's Ctrl+C and
    hangup do not reach them; the CLI has to pass both on."""

    @pytest.fixture(autouse=True)
    def restore_signal_handlers(self):
        originals = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGHUP)}
        yield
        for sig, original in originals.items():
            signal.signal(sig, original)

    def test_sigint_stops_running_command(self):
        received = []
        signal.signal(signal.SIGINT, lambda signum, frame: received.append(signum))
        forward_terminal_signals_to_tool_commands()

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
        forward_terminal_signals_to_tool_commands()
        assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN

    def test_sighup_stops_command_and_holmes(self):
        """SIGHUP's default action terminates the process, so run in a child."""
        code = (
            "from holmes.core.tools import YAMLTool, "
            "forward_terminal_signals_to_tool_commands\n"
            "from tests.conftest import create_mock_tool_invoke_context\n"
            "forward_terminal_signals_to_tool_commands()\n"
            "tool = YAMLTool(name='t', description='t', "
            "command='echo $$ >&3; exec sleep 30')\n"
            "tool._invoke(params={}, context=create_mock_tool_invoke_context())\n"
        )
        # The command reports its pid through a file, since Holmes captures stdout.
        with tempfile.TemporaryDirectory() as tmp:
            pid_file = Path(tmp) / "pid"
            code = code.replace(">&3", f"> {pid_file}")
            holmes = subprocess.Popen(
                [sys.executable, "-c", code],
                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
            )
            try:
                deadline = time.time() + 60
                while time.time() < deadline and holmes.poll() is None:
                    if pid_file.exists() and pid_file.read_text().strip():
                        break
                    time.sleep(0.05)
                command_pid = int(pid_file.read_text())

                holmes.send_signal(signal.SIGHUP)

                assert holmes.wait(timeout=10) == -signal.SIGHUP
                assert _wait_until_gone(command_pid)
            finally:
                holmes.kill()

    def test_ignored_sighup_stays_ignored(self):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        forward_terminal_signals_to_tool_commands()
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
