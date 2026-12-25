"""SQL written by hand that rounds a value the way its engine does (`covenant check`).

A DOUBLE can't hold most half cents, so `round(x, 2)` of one depends on what DuckDB makes of the
last bit, and that changed between 2.0.0 and 2.0.1. A contract's own expression is refused for it,
as its types are known (guard.py). Here only the text is, so this names the lines and refuses
nothing.
"""

import re

from covenant.generate import is_generated
from covenant.project import Project

_CALL = re.compile(r"\bround\s*\(", re.IGNORECASE)
_EXACT = re.compile(r"\b(?:decimal|numeric)\b", re.IGNORECASE)
_PLACES = re.compile(r",\s*0*[1-9][0-9]*\s*$")
# What is no SQL: a comment of dbt's or of SQL's, and what stands in quotes.
_APART = re.compile(r"\{#.*?#\}|/\*.*?\*/|--[^\n]*|'(?:[^']|'')*'", re.DOTALL)


def _blank(found: re.Match[str]) -> str:
    """As long as what it stands for, on as many lines."""
    return re.sub(r"[^\n]", " ", found[0])


def _inside(sql: str, start: int) -> str:
    """What stands between a bracket opened just before `start` and the one that closes it."""
    depth = 1
    for at in range(start, len(sql)):
        depth += {"(": 1, ")": -1}.get(sql[at], 0)
        if depth == 0:
            return sql[start:at]
    return sql[start:]


def lines(sql: str) -> list[int]:
    """The lines on which a round() to a number of decimals begins, unless a decimal is in it."""
    text = _APART.sub(_blank, sql)
    calls = ((call.start(), _inside(text, call.end())) for call in _CALL.finditer(text))
    return sorted(
        {
            text.count("\n", 0, at) + 1
            for at, given in calls
            if _PLACES.search(given) and not _EXACT.search(given)
        }
    )


def by_hand(project: Project) -> list[str]:
    """Each file of the project's own whose SQL rounds this way, with the lines."""
    found = []
    for folder in ("models", "macros"):
        for path in sorted((project.dbt_dir / folder).rglob("*.sql")):
            if is_generated(path) or not (at := lines(path.read_text(encoding="utf-8"))):
                continue
            found.append(
                f"{project.relative(path)} rounds with round() on line {', '.join(map(str, at))}. "
                "Of a DOUBLE, a half goes up or down by its last bit and by DuckDB's version; "
                "{{ covenant_round(value, places) }} rounds it as a decimal"
            )
    return found
