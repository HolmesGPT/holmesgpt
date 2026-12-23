import os

_FALSE_VALUES = ("false", "0", "f", "no", "n")


def is_run_live_enabled() -> bool:
    """
    Check if RUN_LIVE environment variable is set to enable live test execution.

    Returns True by default (if not set). Returns False only if explicitly
    set to a false-like value: false, 0, f, no, n (case-insensitive).

    Returns:
        bool: True unless RUN_LIVE is explicitly set to false.
    """
    # Default to "true" if not set, then check if it's NOT a false value
    return os.environ.get("RUN_LIVE", "true").strip().lower() not in (
        "false",
        "0",
        "f",
        "no",
        "n",
    )


def is_attach_tool_images_enabled() -> bool:
    """
    Check if images returned by tool calls are attached to Braintrust records.

    EVAL_ATTACH_TOOL_IMAGES turns this on or off explicitly. If it is not set,
    images are attached for local runs and skipped in CI (when CI or
    GITHUB_ACTIONS is set to a true-like value).

    Returns:
        bool: True if tool-call images should be attached.
    """
    override = os.environ.get("EVAL_ATTACH_TOOL_IMAGES", "").strip().lower()
    if override:
        return override not in _FALSE_VALUES
    return not any(_is_true(name) for name in ("CI", "GITHUB_ACTIONS"))


def _is_true(env_var: str) -> bool:
    value = os.environ.get(env_var, "").strip().lower()
    return bool(value) and value not in _FALSE_VALUES
