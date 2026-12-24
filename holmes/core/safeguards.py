import logging
from typing import Any, Optional

from holmes.common.env_vars import TOOL_CALL_SAFEGUARDS_ENABLED
from holmes.core.json_schema_coerce import coerce_params
from holmes.core.tools import (
    StructuredToolResult,
    StructuredToolResultStatus,
    ToolParameter,
)


def _same_json_value(left: Any, right: Any) -> bool:
    # Python equates True with 1 and False with 0, even inside containers.
    # JSON booleans are distinct, while 1 and 1.0 are both numbers.
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_json_value(left[key], right[key]) for key in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_json_value(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


def _has_previous_exact_same_tool_call(
    tool_name: str,
    tool_params: dict,
    tool_calls: list[dict],
    schema: Optional[dict[str, ToolParameter]] = None,
) -> bool:
    """Check if a previous tool call with the exact same params was executed this session."""
    coerced_params = None
    for tool_call in tool_calls:
        if tool_call.get("tool_name") != tool_name:
            continue
        params = tool_call.get("result", {}).get("params")
        if params is None:
            continue
        # Early errors can retain raw arguments. For executed tools, compare
        # against Tool.invoke's coerced parameters without changing approval input.
        if _same_json_value(params, tool_params):
            return True
        if not schema:
            continue
        if coerced_params is None:
            coerced_params = coerce_params(tool_params, schema, tool_name=tool_name)
        if _same_json_value(params, coerced_params):
            return True

    return False


def prevent_overly_repeated_tool_call(
    tool_name: str,
    tool_params: dict,
    tool_calls: list[dict],
    schema: Optional[dict[str, ToolParameter]] = None,
) -> Optional[StructuredToolResult]:
    """Checks if a tool call is redundant"""

    try:
        if not TOOL_CALL_SAFEGUARDS_ENABLED:
            return None

        if _has_previous_exact_same_tool_call(
            tool_name=tool_name,
            tool_params=tool_params,
            tool_calls=tool_calls,
            schema=schema,
        ):
            # It is only reasonable to prevent identical tool calls if Holmes is read only
            # and does not mutate resources. If Holmes mutates resources then this safeguard
            # should be removed or modified.
            return StructuredToolResult(
                status=StructuredToolResultStatus.ERROR,
                error=(
                    "Refusing to run this tool call because it has already been called during this session with the exact same parameters.\n"
                    "Move on with your investigation to a different tool or change the parameter values."
                ),
                params=tool_params,
            )
    except Exception:
        logging.error("Failed to check for overly repeated tool call", exc_info=True)

    return None
