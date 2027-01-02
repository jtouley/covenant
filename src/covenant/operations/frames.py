"""The rows of a window that a figure runs over, which a formula writes out."""

import re
from collections.abc import Mapping
from typing import Any

from covenant.sqltext import APART

_BOUNDS = {
    "UNBOUNDED_PRECEDING": "UNBOUNDED PRECEDING", "UNBOUNDED_FOLLOWING": "UNBOUNDED FOLLOWING",
    "CURRENT_ROW_ROWS": "CURRENT ROW", "CURRENT_ROW_RANGE": "CURRENT ROW",
    "EXPR_PRECEDING_ROWS": "PRECEDING", "EXPR_FOLLOWING_ROWS": "FOLLOWING",
    "EXPR_PRECEDING_RANGE": "PRECEDING", "EXPR_FOLLOWING_RANGE": "FOLLOWING",
}  # fmt: skip


def _bound(held: str, offset: Mapping[str, Any] | None) -> str | None:
    words = _BOUNDS.get(held)
    if words is None or offset is None:
        return words
    text = str((offset.get("literal") or {}).get("text"))
    return f"{text} {words}" if text.isdecimal() else None


def frame(node: Mapping[str, Any], text: str, name: str, of: str) -> tuple[str, str]:
    """The frame to write, "" where there is none, and why it is refused."""
    start, end = node["start"], node["end"]
    usual = (start, end) == ("UNBOUNDED_PRECEDING", "CURRENT_ROW_RANGE")
    # DuckDB's tree is the same whether the usual frame is written or left out.
    written = re.search(r"\brange\s+between\b", APART.sub("", text), re.IGNORECASE)
    figure = of == "group" or name in ("first_value", "last_value")
    if usual and not written:
        if figure and node["orders"]:
            return "", (
                f"this {name}() runs over the rows that tie too. Write the frame: "
                "rows between unbounded preceding and current row"
            )
        return "", ""
    if not figure:
        return "", f"{name}() takes no frame"
    ends = _bound(start, node["start_expr"]), _bound(end, node["end_expr"])
    if None in ends:
        return "", "a frame counts a whole number of rows, unbounded or the current row"
    mode = "RANGE" if "RANGE" in start + end and (written or "EXPR" in start + end) else "ROWS"
    return f"{mode} BETWEEN {ends[0]} AND {ends[1]}", ""
