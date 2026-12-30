"""Check the wait on new package versions in a uv config file (pyproject.toml or
uv.toml): it is at least MIN_DAYS and set only at the top level, which every uv
command reads, and each early exception under [exclude-newer-package] is dated no
later than tomorrow. prune deletes each exception the wait has passed, which would
otherwise hold its package back at its date. Kept identical in every repository that
uses it: change all copies together."""

import re
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NoReturn

MIN_DAYS = 7
WAIT_KEYS = ("exclude-newer", "exclude-newer-package")
USAGE = "usage: release_wait.py check|prune pyproject.toml|uv.toml"


def fail(path: Path, message: str) -> NoReturn:
    raise SystemExit(f"{path}: {message}")


def uv_settings(path: Path, text: str) -> dict:
    try:
        settings = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        fail(path, str(error))
    if path.name == "uv.toml":
        return settings
    if (path.parent / "uv.toml").exists():
        fail(path, "uv reads the uv.toml beside it in place of [tool.uv]")
    return settings.get("tool", {}).get("uv", {})


def nested_wait_key(table: dict, where: str = "") -> str | None:
    """A wait setting in a nested table such as [pip], or in an array of tables such
    as [[index]], which uv applies in place of the top-level one."""
    for key, value in table.items():
        if where and key in WAIT_KEYS:
            return where + key
        # The top-level exception table's keys are package names, not settings.
        if not where and key == "exclude-newer-package":
            continue
        for nested in value if isinstance(value, list) else [value]:
            if isinstance(nested, dict):
                found = nested_wait_key(nested, f"{where}{key}.")
                if found:
                    return found
    return None


def exception(line: str) -> tuple[str, datetime | None]:
    try:
        [(name, value)] = tomllib.loads(line).items()
        date = datetime.fromisoformat(value)
    except (tomllib.TOMLDecodeError, TypeError, ValueError):
        return line, None
    return name, date if date.tzinfo else None


def wait_days(path: Path, settings: dict, prefix: str) -> int:
    nested = nested_wait_key(settings)
    if nested:
        fail(path, f"set {prefix}{nested} at the top level, which every command reads")
    wait = re.fullmatch(r"(\d+) days?", str(settings.get("exclude-newer")))
    if wait is None or int(wait[1]) < MIN_DAYS:
        fail(path, f'set {prefix}exclude-newer to "<N> days", N >= {MIN_DAYS}')
    return int(wait[1])


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] not in ("check", "prune"):
        raise SystemExit(USAGE)
    command, path = sys.argv[1], Path(sys.argv[2])
    text = path.read_text()
    settings = uv_settings(path, text)
    prefix = "" if path.name == "uv.toml" else "tool.uv."
    table = f"[{prefix}exclude-newer-package]"
    form = (
        f'write each exception under {table} as "<package>" = "<YYYY-MM-DD>T00:00:00Z"'
    )

    now = datetime.now(UTC)
    cutoff = now - timedelta(days=wait_days(path, settings, prefix))

    kept, listed, in_table = [], set(), False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("["):
            in_table = stripped.split("#", 1)[0].strip() == table
        elif in_table and stripped and not stripped.startswith("#"):
            name, date = exception(stripped)
            if date is None:
                fail(path, form)
            if date > now + timedelta(days=1):
                fail(path, f"{name}: use a date no later than tomorrow")
            listed.add(name)
            if date <= cutoff:
                continue
        kept.append(line)
    if listed != set(settings.get("exclude-newer-package", {})):
        fail(path, form)
    if command == "prune":
        path.write_text("".join(kept))


if __name__ == "__main__":
    main()
