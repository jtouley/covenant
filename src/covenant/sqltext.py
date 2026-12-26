"""Names, values and the few clauses written into SQL in more than one place."""

import re
from collections.abc import Iterable
from functools import cache
from typing import Any

import duckdb

# What is no SQL: a comment of dbt's or of SQL's, and what stands in quotes of either kind.
APART = re.compile(r"""\{#.*?#\}|/\*.*?\*/|--[^\n]*|'(?:[^']|'')*'|"(?:[^"]|"")*\"""", re.DOTALL)


def uncommented(sql: str) -> str:
    """SQL as it was written, less its comments."""
    return APART.sub(lambda found: found[0] if found[0][0] in "'\"" else " ", sql)


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@cache
def plain(name: str) -> bool:
    """Whether SQL reads the name without quotes: `order`, `from` and `2nd` it does not."""
    try:
        return len(duckdb.extract_statements(f"create table t ({name} integer)")) == 1
    except duckdb.Error:
        return False


def literal(value: Any) -> str:
    if value is None:
        raise ValueError("a missing value has no literal; ask IS NULL")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def directed(how: str) -> str:
    """How a column is ordered, with the direction that may be left out."""
    return how if how.lower().startswith(("asc", "desc")) else f"asc {how}".strip()


def latest_row(key: Iterable[str], order: Iterable[str], rest: Iterable[str]) -> str:
    """The first row per key by an order. Rows that tie are decided alike in every build."""
    last = ", ".join(f"{name} asc" for name in rest)
    return (
        f"qualify\n  row_number() over (\n    partition by {', '.join(key)}\n"
        f"    order by\n      {', '.join(order)}"
        + (f",\n      -- where those tie\n      {last}" if last else "")
        + "\n  ) = 1"
    )
