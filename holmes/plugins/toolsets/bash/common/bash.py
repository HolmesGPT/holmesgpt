import os
import signal
import subprocess
import threading
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional

from holmes.utils.memory_limit import check_oom_and_append_hint, get_ulimit_prefix


# Grace period (seconds) to let a timed-out command exit on SIGTERM — and run
# any cleanup it does on termination — before it is force-killed with SIGKILL.
TERMINATE_GRACE_SECONDS = 5


@dataclass
class BashResult:
    """Simple result type for bash command execution."""

    stdout: str
    return_code: Optional[int]
    timed_out: bool


def _shell_and_descendants(shell_pid: int) -> List[int]:
    """List a shell and everything it is running, parents first."""
    try:
        listing = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid="],
            stdout=subprocess.PIPE,
            text=True,
            timeout=TERMINATE_GRACE_SECONDS,
        ).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return [shell_pid]  # some slim images don't have ps

    children: Dict[int, List[int]] = defaultdict(list)
    for line in listing.splitlines():
        child, parent = line.split()
        children[int(parent)].append(int(child))

    pids = []
    pending = [shell_pid]
    while pending:
        pid = pending.pop()
        pids.append(pid)
        pending.extend(children[pid])
    return pids


def _signal_all(pids: List[int], sig: signal.Signals) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except (ProcessLookupError, PermissionError):
            pass  # it has just ended, or runs as another user


def _stop_shell(shell: subprocess.Popen) -> str:
    """
    Stop a timed-out shell and everything it is running, and return the output so far.

    Stopping only the shell isn't enough: the commands it has started, e.g. those of a
    pipe, outlive it and hold the output open. They don't get a process group of their
    own, because then Ctrl+C in the terminal would no longer reach them.
    """
    pids = _shell_and_descendants(shell.pid)
    _signal_all(pids, signal.SIGTERM)
    # On a timer, because communicate() can return while a command that has redirected its
    # output is still running.
    kill = threading.Timer(
        TERMINATE_GRACE_SECONDS, _signal_all, args=(pids, signal.SIGKILL)
    )
    kill.daemon = True
    kill.start()

    try:
        stdout, _ = shell.communicate(timeout=TERMINATE_GRACE_SECONDS + 1)
        return stdout
    except subprocess.TimeoutExpired as e:
        # A command that the shell has left in the background still holds the output open.
        # Don't wait for it. The output is bytes here, even in text mode.
        shell.wait()
        stdout = (e.output or b"").decode(errors="replace")
        return stdout.replace("\r\n", "\n").replace("\r", "\n")


def execute_bash_command(cmd: str, timeout: int) -> BashResult:
    """
    Execute a bash command and return the result.

    Args:
        cmd: The bash command to execute
        timeout: Timeout in seconds

    Returns:
        BashResult with stdout, return_code, and timed_out flag
    """
    protected_cmd = get_ulimit_prefix() + cmd
    process = subprocess.Popen(
        protected_cmd,
        shell=True,
        executable="/bin/bash",
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    try:
        stdout, _ = process.communicate(timeout=timeout)
        stdout = stdout.strip() if stdout else ""
        stdout = check_oom_and_append_hint(stdout, process.returncode)

        return BashResult(
            stdout=stdout,
            return_code=process.returncode,
            timed_out=False,
        )
    except subprocess.TimeoutExpired:
        return BashResult(
            stdout=_stop_shell(process).strip(),
            return_code=None,
            timed_out=True,
        )


def execute_argv_command(argv: List[str], timeout: int) -> BashResult:
    """
    Execute a command given as an argv list, WITHOUT a shell (shell=False).

    Unlike ``execute_bash_command``, no shell interprets the arguments, so shell
    metacharacters in ``argv`` (``;``, ``|``, ``&``, ``$(...)``, backticks, ...) are
    passed verbatim as literal argument bytes and can never spawn a host command.
    Use this whenever any element of ``argv`` is derived from untrusted input.

    Note: the ``ulimit -v`` memory prefix applied by ``execute_bash_command`` is a
    shell construct and therefore intentionally not applied here. Callers that run
    a thin client such as ``kubectl`` (where the heavy work happens elsewhere and
    the call is bounded by ``timeout``) do not need it.

    On timeout the child is first sent SIGTERM (and only SIGKILLed if it does not
    exit within a short grace period), so a client that cleans up on termination
    — e.g. ``kubectl run --rm``, which deletes its debug pod on a graceful exit —
    gets the chance to do so instead of being killed outright.

    Args:
        argv: The command and its arguments as a list (e.g. ["kubectl", "run", ...])
        timeout: Timeout in seconds

    Returns:
        BashResult with stdout, return_code, and timed_out flag
    """
    process = subprocess.Popen(
        argv,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    try:
        stdout, _ = process.communicate(timeout=timeout)
        stdout = stdout.strip() if stdout else ""
        stdout = check_oom_and_append_hint(stdout, process.returncode)

        return BashResult(
            stdout=stdout,
            return_code=process.returncode,
            timed_out=False,
        )
    except subprocess.TimeoutExpired:
        # Graceful first: give the client a chance to run its own cleanup.
        process.terminate()
        try:
            stdout, _ = process.communicate(timeout=TERMINATE_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            # Client ignored SIGTERM — force it and reap.
            process.kill()
            stdout, _ = process.communicate()
        stdout = stdout.strip() if stdout else ""

        return BashResult(
            stdout=stdout,
            return_code=None,
            timed_out=True,
        )
