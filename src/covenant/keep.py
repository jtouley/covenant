"""`keep`: rows stay by true or false columns that the contract itself works out.

    keep: [is_sound, not is_of_another]

Every name has to hold, and an empty value holds for neither `x` nor `not x`. The rows are worked
out whole first: what a figure counts and what a window looks along is each row that the other words
leave. So the condition stands where SQL asks one of what is worked out, and the query stays one:

    having     of a group
    qualify    where a column of the table looks along other rows
    where      anywhere else

A name in these places is DuckDB's for the source's column first. Where the source has one of the
same name, what the column holds is written out in its place.
"""

from collections.abc import Mapping
from typing import Any

from covenant import words
from covenant.contracts import Column, ContractError, Table
from covenant.sqlread import parsed
from covenant.sqltext import quote
from covenant.sqlties import is_first
from covenant.sqltree import walk

_OTHER_ROWS = ("elements", "pairs", "grain")  # which latest does not go with
SHAPE = "keep lists true or false columns of this table: [is_sound, not is_of_another]"


def _asked(table: Table) -> list[tuple[bool, Column]]:
    """The columns that `keep` names, and whether each has to hold."""
    given: Any = table.custom("keep")
    listed = [given] if isinstance(given, str) else given
    if not isinstance(listed, list) or not listed or not all(isinstance(n, str) for n in listed):
        raise ContractError(SHAPE)
    named = words.rules({"where": listed})
    if any(how == words.HAS for how, _ in named):
        raise ContractError(SHAPE)
    found = [(not how, table.column(name)) for how, name in named]
    names = [column.name for _, column in found]
    if twice := [name for name in names if names.count(name) > 1]:
        raise ContractError(f"keep names {twice[0]} twice")
    if other := [column for _, column in found if column.kind != "BOOLEAN"]:
        raise ContractError(
            f"keep names columns that are true or false, and {other[0].name} is a {other[0].kind}. "
            "Say the rule in a BOOLEAN column of this table, and keep by that"
        )
    return found


def _looks_along(table: Table) -> list[str]:
    """The columns whose value depends on which other rows there are."""
    return [c.name for c in table.columns if (sql := words.text(c)) and is_window(sql)]


def is_window(sql: str) -> bool:
    return any(part.get("class") == "WINDOW" for part in walk(parsed(f"select {sql}")))


def check(table: Table) -> None:
    """What the contract alone tells."""
    if table.custom("keep") is None or table.custom("history"):  # history.py refuses the two
        return
    asked, along = _asked(table), _looks_along(table)
    if along and table.custom("latest"):
        raise ContractError(
            f"{along[0]} looks along the rows, and with latest beside keep nothing says which of "
            "them: all, those that are kept, or the latest. Use two models"
        )
    if len(asked) == 1 and asked[0][0] and (key := _first_of(table, asked[0][1])):
        raise ContractError(
            f"{asked[0][1].name} says the first row of each {key}, and that is what latest is for: "
            "latest: {key: [...], order: [...]}, with the same columns, and without this one"
        )
    if along or any(not c.is_handed_on or c.custom("default") is not None for _, c in asked):
        return
    said = " and ".join(("" if holds else "not ") + c.source_field for holds, c in asked)
    raise ContractError(
        "keep is for columns that this table works out, and these are the source's own. Put them "
        f"in filter: {said}"
    )


def _first_of(table: Table, column: Column) -> str:
    """The key of which a column says that the row is the first, where `latest` would keep the same
    rows. Beside another condition it would not: only what is kept competes there."""
    if not (sql := words.text(column)) or any(table.custom(way) for way in _OTHER_ROWS):
        return ""
    tree = parsed(f"select {sql}")["select_list"][0]
    numbers = [tree.get(side) or {} for side in ("left", "right")]
    windows = [one for one in numbers if one.get("type") == "WINDOW_ROW_NUMBER"]
    if not is_first(tree) or not windows:
        return ""
    names = [one.get("column_names") for one in windows[0].get("partitions") or []]
    return " and ".join(str(name[-1]) for name in names if name) if all(names) else ""


def _condition(column: Column, source: Table, made: str) -> str:
    if column.name.lower() not in {c.name.lower() for c in source.columns}:
        return quote(column.name)
    if column.is_handed_on and column.custom("default") is None:
        own = source.column(column.source_field)
        return f"src.{quote(own.name)}" if own.kind == "BOOLEAN" else made
    return made


def conditions(
    table: Table, source: Table, selects: Mapping[str, str] | None
) -> dict[str, list[str]]:
    """The conditions that `keep` asks of a row, by the clause they stand in. `selects` has the SQL
    of each column, or is None for the rows before."""
    found: dict[str, list[str]] = {"where": [], "having": [], "qualify": []}
    if table.custom("keep") is not None and selects is not None:
        usual = "having" if table.custom("grain") is not None else "where"
        found["qualify" if _looks_along(table) else usual] = [
            ("" if holds else "not ") + _condition(column, source, selects[column.name])
            for holds, column in _asked(table)
        ]
    return found
