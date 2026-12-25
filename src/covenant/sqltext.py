"""Names, values and the few clauses written into SQL in more than one place."""

from collections.abc import Iterable
from functools import cache
from typing import Any

import duckdb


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


def latest_row(key: Iterable[str], order: Iterable[str], rest: Iterable[str]) -> str:
    """The first row per key by an order. Rows that tie are decided alike in every build."""
    last = ", ".join(rest)
    return (
        f"qualify row_number() over (\n  partition by {', '.join(key)} order by {', '.join(order)}"
        + (f"\n  , {last} -- where those tie" if last else "")
        + "\n) = 1"
    )
