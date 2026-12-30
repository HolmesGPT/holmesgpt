"""The wait on new package versions, set in [tool.uv] in pyproject.toml.

`check` (make check-wait, run by CI) fails on a wait under 7 days, on an exception that is not an exception line dated
no later than tomorrow, or on either setting anywhere else under [tool.uv], since uv also reads them from [tool.uv.pip]
and index entries, over the ones in [tool.uv]. It fails on a uv.toml too, which uv reads in place of [tool.uv].

`prune` (make update-deps) deletes each exception line the wait has passed.
"""

import datetime as dt
import os
import re
import sys
import tomllib
from collections.abc import Iterator

PYPROJECT = "pyproject.toml"
SETTINGS = ("exclude-newer", "exclude-newer-package")
# An exception line under [tool.uv.exclude-newer-package]: the only form an exception may take.
EXCEPTION_LINE = re.compile(
    r'^"[\w.-]+" *= *"(\d{4}-\d\d-\d\d)T00:00:00Z".*\n', re.MULTILINE
)


def read_pyproject() -> str:
    with open(PYPROJECT, encoding="utf-8") as file:
        return file.read()


def wait_days(uv: dict) -> int:
    return int(uv["exclude-newer"].removesuffix(" days"))


def today() -> dt.date:
    return dt.datetime.now(dt.timezone.utc).date()


def setting_paths(value: object, path: str) -> Iterator[str]:
    """The dotted path of every wait setting in the table or array at `path`."""
    if isinstance(value, dict):
        items = list(value.items())
    elif isinstance(value, list):
        items = [(str(index), item) for index, item in enumerate(value)]
    else:
        return
    for key, item in items:
        if key in SETTINGS:
            yield f"{path}.{key}"
        else:
            yield from setting_paths(item, f"{path}.{key}")


def check() -> None:
    if os.path.exists("uv.toml"):
        sys.exit(
            "set the wait in [tool.uv] in pyproject.toml and remove uv.toml, which uv reads instead"
        )
    text = read_pyproject()
    uv = tomllib.loads(text)["tool"]["uv"]
    if wait_days(uv) < 7:
        sys.exit("set exclude-newer to 7 days or more")

    # An exception that is left once the exception lines are removed was written some other way.
    other_forms = tomllib.loads(EXCEPTION_LINE.sub("", text))["tool"]["uv"].get(
        "exclude-newer-package"
    )
    latest = f"{today() + dt.timedelta(1)}T00:00:00Z"
    if other_forms or any(
        date > latest for date in uv.get("exclude-newer-package", {}).values()
    ):
        sys.exit(
            'write each exception on its own line as "<package>" = "YYYY-MM-DDT00:00:00Z", dated no later than tomorrow'
        )

    allowed = [f"tool.uv.{key}" for key in SETTINGS]
    elsewhere = [path for path in setting_paths(uv, "tool.uv") if path not in allowed]
    if elsewhere:
        sys.exit(
            "set exclude-newer and exclude-newer-package only directly under [tool.uv], not at "
            + ", ".join(elsewhere)
        )


def prune() -> None:
    text = read_pyproject()
    passed = str(today() - dt.timedelta(wait_days(tomllib.loads(text)["tool"]["uv"])))
    pruned = EXCEPTION_LINE.sub(lambda line: "" if line[1] <= passed else line[0], text)
    with open(PYPROJECT, "w", encoding="utf-8") as file:
        file.write(pruned)


if __name__ == "__main__":
    {"check": check, "prune": prune}[sys.argv[1]]()
