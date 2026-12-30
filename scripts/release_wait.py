"""Check the wait on new package versions in a uv config file (pyproject.toml or
uv.toml): it is at least MIN_DAYS, and each early exception under
[exclude-newer-package] is a date no later than tomorrow, so it lapses. prune also
deletes each exception whose date the wait has passed, which would otherwise hold its
package at that date."""

import re
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

MIN_DAYS = 7
USAGE = "usage: release_wait.py check|prune pyproject.toml|uv.toml"


def fail(path: Path, message: str) -> None:
    raise SystemExit(f"{path}: {message}")


def uv_settings(path: Path, text: str) -> dict:
    try:
        settings = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        fail(path, str(error))
    if path.name == "uv.toml":
        return settings
    return settings.get("tool", {}).get("uv", {})


def exception(line: str) -> tuple[str, datetime | None]:
    try:
        [(name, value)] = tomllib.loads(line).items()
        date = datetime.fromisoformat(value)
    except (tomllib.TOMLDecodeError, TypeError, ValueError):
        return line, None
    return name, date if date.tzinfo else None


def wait_days(path: Path, settings: dict, prefix: str) -> int:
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
    form = f'write each exception under {table} as <package> = "<YYYY-MM-DD>T00:00:00Z"'

    now = datetime.now(UTC)
    cutoff = now - timedelta(days=wait_days(path, settings, prefix))

    kept, listed, in_table = [], set(), False
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("["):
            in_table = stripped == table
        elif in_table and stripped and not stripped.startswith("#"):
            name, date = exception(stripped)
            if date is None:
                fail(path, form)
            if date > now + timedelta(days=1):
                fail(path, f"{name}: date it no later than tomorrow, so it lapses")
            listed.add(name)
            if command == "prune" and date <= cutoff:
                continue
        kept.append(line)
    if listed != set(settings.get("exclude-newer-package", {})):
        fail(path, form)
    if command == "prune":
        path.write_text("".join(kept))


if __name__ == "__main__":
    main()
