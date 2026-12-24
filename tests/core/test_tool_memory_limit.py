import logging

import pytest

from holmes.common import env_vars
from holmes.common.env_vars import TOOL_MEMORY_LIMIT_MB
from holmes.utils.memory_limit import (
    OOM_OUTPUT_MAX_LINES,
    _truncate_oom_output,
    check_oom_and_append_hint,
    get_ulimit_prefix,
)


class TestGetUlimitPrefix:
    """Tests for get_ulimit_prefix function."""

    def test_returns_ulimit_command_with_default(self):
        """Test ulimit prefix format with default value."""
        result = get_ulimit_prefix()
        expected_kb = 1024 * TOOL_MEMORY_LIMIT_MB
        assert result == f"ulimit -v {expected_kb} 2>/dev/null || true; "


class TestCheckOomAndAppendHint:
    """Tests for check_oom_and_append_hint function."""

    def test_no_hint_on_success(self):
        """Test that no hint is appended on successful command."""
        output = "command output"
        result = check_oom_and_append_hint(output, 0)
        assert result == output
        assert "[OOM]" not in result

    def test_no_hint_on_regular_error(self):
        """Test that no hint is appended on regular (non-OOM) error."""
        output = "some error occurred"
        result = check_oom_and_append_hint(output, 1)
        assert result == output
        assert "[OOM]" not in result

    @pytest.mark.parametrize(
        "return_code,output",
        [
            (137, ""),  # SIGKILL (128 + 9)
            (-9, ""),  # SIGKILL on some systems
            (1, "Killed"),  # Linux OOM killer message
            (1, "MemoryError: unable to allocate"),  # Python OOM
            (1, "Cannot allocate memory"),  # System allocation failure
            (1, "std::bad_alloc"),  # C++ allocation failure
            (
                2,
                "runtime: out of memory: cannot allocate 8388608-byte block",
            ),  # Go runtime OOM
            (2, "fatal error: out of memory"),  # Go fatal error
        ],
    )
    def test_hint_prepended_on_oom_indicators(self, return_code: int, output: str):
        """Test that hint is prepended when OOM indicators are detected."""
        result = check_oom_and_append_hint(output, return_code)
        assert "[OOM]" in result
        assert "TOOL_MEMORY_LIMIT_MB" in result
        assert str(TOOL_MEMORY_LIMIT_MB) in result  # Shows current limit
        assert result.startswith("[OOM]")  # Hint comes first
        assert "NOT an error" in result  # Emphasizes this is by design
        assert (
            "https://holmesgpt.dev/latest/data-sources/tool-execution-safety/#when-to-raise-the-limit"
            in result
        )  # Includes docs link

    def test_hint_prepended_before_output(self):
        """Test that hint appears before the original output, not after."""
        output = "runtime: out of memory\ngoroutine 1 [running]:\nmain.main()"
        result = check_oom_and_append_hint(output, 2)
        oom_pos = result.index("[OOM]")
        output_pos = result.index("runtime: out of memory")
        assert oom_pos < output_pos

    def test_hint_shows_default_when_not_configured(self, monkeypatch):
        """Test that hint shows default when env var not set."""
        result = check_oom_and_append_hint("Killed", 137)
        assert f"{TOOL_MEMORY_LIMIT_MB} MB" in result

    def test_warning_logged_on_oom(self, caplog):
        """Test that an OOM emits an info log naming TOOL_MEMORY_LIMIT_MB and the docs."""
        with caplog.at_level(logging.INFO, logger="holmes.utils.memory_limit"):
            check_oom_and_append_hint("Killed", 137)
        assert any(
            "TOOL_MEMORY_LIMIT_MB" in r.message
            and f"currently {TOOL_MEMORY_LIMIT_MB} MB" in r.message
            and "https://holmesgpt.dev/latest/data-sources/tool-execution-safety/#when-to-raise-the-limit"
            in r.message
            for r in caplog.records
        )

    def test_no_warning_logged_on_success(self, caplog):
        """Test that successful commands do not emit the OOM info log."""
        with caplog.at_level(logging.INFO, logger="holmes.utils.memory_limit"):
            check_oom_and_append_hint("all good", 0)
        assert not caplog.records

    @pytest.mark.parametrize(
        "output",
        [
            "Pod was OOMKilled due to out of memory",
            "Container Killed by OOM killer",
            "Last State: Terminated (reason: MemoryError)",
            "Cannot allocate memory for requested operation",
        ],
    )
    def test_no_hint_on_success_with_oom_strings(self, output: str):
        """Test that no hint is appended when command succeeds but output contains OOM-like text.

        This prevents false positives when e.g. kubectl describes a pod that was OOMKilled.
        """
        result = check_oom_and_append_hint(output, 0)
        assert result == output
        assert "[OOM]" not in result

    def test_large_go_stack_trace_is_truncated(self):
        """Test that Go runtime OOM stack traces (goroutine dumps) are truncated to save tokens."""
        goroutine_lines = [
            "runtime: out of memory: cannot allocate 4194304-byte block (66453504 in use)",
            "fatal error: out of memory",
            "",
            "goroutine 1 gp=0xc000002380 m=6 mp=0xc0002e4808 [running]:",
            "runtime.throw({0x247d3ca?, 0xc0002e4808?})",
            "\truntime/panic.go:1101 +0x48 fp=0xc00166c4b0 sp=0xc00166c480 pc=0x4780e8",
        ]
        # Add many goroutine stack lines to simulate a real crash
        for i in range(200):
            goroutine_lines.append(f"goroutine {i+2} gp=0x{i:08x} m=nil [GC worker (idle)]:")
            goroutine_lines.append(f"runtime.gopark(0x{i:08x}?, 0x0?, 0x0?, 0x0?, 0x0?)")
            goroutine_lines.append(f"\truntime/proc.go:435 +0xce fp=0x{i:08x} sp=0x{i:08x}")

        output = "\n".join(goroutine_lines)
        result = check_oom_and_append_hint(output, 2)

        assert "[OOM]" in result
        # The original 600+ line output should be truncated
        assert "lines of stack trace omitted" in result
        # Only the hint + truncated output should remain
        result_lines = result.splitlines()
        # Hint is a few lines + OOM_OUTPUT_MAX_LINES from output + 1 omission marker
        assert len(result_lines) < 25  # Much less than original 600+

    def test_short_oom_output_not_truncated(self):
        """Test that short OOM output (within limit) is not truncated."""
        output = "runtime: out of memory\nfatal error: out of memory"
        result = check_oom_and_append_hint(output, 2)
        assert "[OOM]" in result
        assert "lines of stack trace omitted" not in result
        assert "runtime: out of memory" in result
        assert "fatal error: out of memory" in result


class TestTruncateOomOutput:
    """Tests for _truncate_oom_output function."""

    def test_empty_output(self):
        assert _truncate_oom_output("") == ""

    def test_short_output_unchanged(self):
        output = "line 1\nline 2\nline 3"
        assert _truncate_oom_output(output) == output

    def test_output_at_limit_unchanged(self):
        lines = [f"line {i}" for i in range(OOM_OUTPUT_MAX_LINES)]
        output = "\n".join(lines)
        assert _truncate_oom_output(output) == output

    def test_output_over_limit_truncated(self):
        total_lines = 100
        lines = [f"line {i}" for i in range(total_lines)]
        output = "\n".join(lines)
        result = _truncate_oom_output(output)

        result_lines = result.splitlines()
        assert len(result_lines) == OOM_OUTPUT_MAX_LINES + 1  # +1 for omission marker
        assert result_lines[0] == "line 0"
        assert result_lines[OOM_OUTPUT_MAX_LINES - 1] == f"line {OOM_OUTPUT_MAX_LINES - 1}"
        omitted = total_lines - OOM_OUTPUT_MAX_LINES
        assert f"[... {omitted} lines of stack trace omitted ...]" in result_lines[-1]


class TestCgroupMemoryLimit:
    def test_v2_limit(self, tmp_path):
        f = tmp_path / "memory.max"
        f.write_text(f"{2048 * 1024 * 1024}\n")
        assert env_vars._cgroup_memory_limit_mb((str(f),)) == 2048

    def test_v2_unlimited(self, tmp_path):
        f = tmp_path / "memory.max"
        f.write_text("max\n")
        assert env_vars._cgroup_memory_limit_mb((str(f),)) is None

    def test_v1_unlimited(self, tmp_path):
        f = tmp_path / "memory.limit_in_bytes"
        f.write_text("9223372036854771712\n")
        assert env_vars._cgroup_memory_limit_mb((str(f),)) is None

    def test_missing_files(self, tmp_path):
        assert env_vars._cgroup_memory_limit_mb((str(tmp_path / "nope"),)) is None

    def test_falls_back_to_second_file(self, tmp_path):
        f = tmp_path / "v1"
        f.write_text(f"{512 * 1024 * 1024}")
        assert env_vars._cgroup_memory_limit_mb((str(tmp_path / "nope"), str(f))) == 512

    def test_readable_unlimited_first_file_stops_search(self, tmp_path):
        unlimited = tmp_path / "memory.max"
        unlimited.write_text("max\n")
        finite = tmp_path / "v1"
        finite.write_text(f"{512 * 1024 * 1024}")
        assert env_vars._cgroup_memory_limit_mb((str(unlimited), str(finite))) is None


class TestLoadToolMemoryLimit:
    @pytest.fixture(autouse=True)
    def clean_env(self, monkeypatch):
        monkeypatch.delenv("TOOL_MEMORY_LIMIT_MB", raising=False)
        monkeypatch.delenv("TOOL_MEMORY_LIMIT_PERCENT", raising=False)

    def test_default(self):
        assert env_vars._load_tool_memory_limit_mb() == env_vars._default_memory_limit

    def test_explicit_mb_wins_over_percent(self, monkeypatch):
        monkeypatch.setenv("TOOL_MEMORY_LIMIT_MB", "123")
        monkeypatch.setenv("TOOL_MEMORY_LIMIT_PERCENT", "50")
        monkeypatch.setattr(env_vars, "_cgroup_memory_limit_mb", lambda: 4096)
        assert env_vars._load_tool_memory_limit_mb() == 123

    def test_percent_of_container_limit(self, monkeypatch):
        monkeypatch.setenv("TOOL_MEMORY_LIMIT_PERCENT", "25")
        monkeypatch.setattr(env_vars, "_cgroup_memory_limit_mb", lambda: 4096)
        assert env_vars._load_tool_memory_limit_mb() == 1024

    def test_percent_without_container_limit_uses_default(self, monkeypatch):
        monkeypatch.setenv("TOOL_MEMORY_LIMIT_PERCENT", "25")
        monkeypatch.setattr(env_vars, "_cgroup_memory_limit_mb", lambda: None)
        assert env_vars._load_tool_memory_limit_mb() == env_vars._default_memory_limit

    @pytest.mark.parametrize("bad", ["0", "-5", "150", "abc", "25%"])
    def test_out_of_range_percent_is_ignored(self, monkeypatch, caplog, bad):
        monkeypatch.setenv("TOOL_MEMORY_LIMIT_PERCENT", bad)
        monkeypatch.setattr(env_vars, "_cgroup_memory_limit_mb", lambda: 4096)
        with caplog.at_level(logging.WARNING):
            assert (
                env_vars._load_tool_memory_limit_mb() == env_vars._default_memory_limit
            )
        assert "Ignoring TOOL_MEMORY_LIMIT_PERCENT" in caplog.text

    def test_percent_at_upper_bound(self, monkeypatch):
        monkeypatch.setenv("TOOL_MEMORY_LIMIT_PERCENT", "100")
        monkeypatch.setattr(env_vars, "_cgroup_memory_limit_mb", lambda: 4096)
        assert env_vars._load_tool_memory_limit_mb() == 4096


@pytest.mark.parametrize("raw,expected", [("0", 1), ("-3", 1), ("4", 4)])
def test_max_parallel_calls_is_at_least_one(monkeypatch, raw, expected):
    import importlib

    monkeypatch.setenv("TOOL_MAX_PARALLEL_CALLS", raw)
    try:
        assert importlib.reload(env_vars).TOOL_MAX_PARALLEL_CALLS == expected
    finally:
        monkeypatch.undo()
        importlib.reload(env_vars)
