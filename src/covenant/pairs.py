"""`pairs`: a row for every match between two tables, where `joins` finds one row or none.

    source: int_wines
    pairs: {review: {model: int_reviews, on: {maker_key: maker_key}}}
    filter: starts_with(place, review.place)

A row without a match is left out, and an empty value matches nothing. The other table's columns are
read by the name given here, as a join's are (joins.py): from: review.review_id.

Each pair is there once if the new table's key tells it: it holds the key of both tables, judged by
where its columns come from. A column that `on` makes equal to one of the other side counts for
both. Where `on` names the whole key of one side, each row of the other finds one row at most,
which is what `joins` says.
"""

import re
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import Any

import duckdb

from covenant import words
from covenant.contracts import (
    Column,
    ContractError,
    Table,
    Tables,
    compares_no_json,
    is_sure_of_its_key,
    model_named,
)
from covenant.keep import is_window
from covenant.project import NAME
from covenant.sqlread import parsed
from covenant.sqltext import IN_UTC, quote

SHAPE = (
    "pairs is {<name>: {model: <model>, on: {<its column>: <the source's column>}}}, with one name"
)
# What decides the rows as well, or looks along them: a second step.
_OTHER_STEP = ("elements", "grain", "latest", "history", "incremental", "derivedOutput")


def given(table: Table) -> dict[str, dict[str, Any]]:
    """The other table of the pairs, by its name in this contract, or nothing."""
    found = table.custom("pairs")
    if found is None:
        return {}
    if not isinstance(found, dict) or len(found) != 1 or not all(map(_is_one, found.values())):
        raise ContractError(SHAPE)
    if not re.fullmatch(NAME, str(next(iter(found)))):
        raise ContractError(f"pairs: {next(iter(found))} is no snake_case name")
    return found


def _is_one(one: Any) -> bool:
    if not isinstance(one, dict) or set(one) != {"model", "on"}:
        return False
    on = one["on"]
    return (
        isinstance(one["model"], str)
        and isinstance(on, dict)
        and all(isinstance(asked, str) for asked in on.values())
    )


def check(table: Table) -> None:
    """What the contract alone tells."""
    if not (named := given(table)):
        return
    if both := [name for name in _OTHER_STEP if table.custom(name) is not None]:
        raise ContractError(f"pairs and {both[0]} are two steps; use two models")
    if named.keys() & (table.custom("joins") or {}).keys():
        raise ContractError(f"{next(iter(named))} is a name of pairs and of joins; rename one")
    for column in table.columns:
        text = words.text(column)
        if text and is_window(table.project.rules.expanded(text)):
            raise ContractError(
                f"{column.name} looks along the rows, and pairs makes them; use two models"
            )


def on(table: Table, source: Table, name: str, other: Table) -> list[tuple[str, str]]:
    """The columns that are compared, the source's and the other table's, once the pairs are sound
    on both sides."""
    where, asked = f"pairs: {name}", given(table)[name]["on"]
    for side in (source, other):
        if not is_sure_of_its_key(side):
            raise ContractError(
                f"{where}: {side.id} has no primary key that a build enforces, so the same pair "
                "could come out twice. Declare its key"
            )
    words.check_way_round("pairs", asked, {c.name for c in source.columns}, other)
    for theirs, own in asked.items():
        ours, right = source.column(own), other.column(theirs)
        compares_no_json(where, ours, right)
        if ours.kind != right.kind:
            raise ContractError(
                f"{where} compares {source.id}.{own}, a {ours.kind}, with {other.id}.{theirs}, a "
                f"{right.kind}; give both one type"
            )
    _check_many(where, source, other, asked)
    _check_key(table, source, name, other)
    if not asked:
        _check_compared(table, source, name)
    return [(own, theirs) for theirs, own in asked.items()]


def _check_many(where: str, source: Table, other: Table, asked: Mapping[str, str]) -> None:
    sides = ((other, {*asked}, source), (source, {*asked.values()}, other))
    for one, named, many in sides:
        if {c.name for c in one.key} <= named:
            raise ContractError(
                f"{where}: on holds the whole primary key of {one.id}, so a row of {many.id} finds "
                f"one row at most. Make this table of {many.id}, name {one.id} under joins, and "
                "keep the rows that find one with matching: [{model, on, rows: keep}]"
            )


def _origin(column: Column, name: str) -> tuple[str, str] | None:
    """The side and the column that a column is taken from as it is."""
    if column.custom("default") is not None:
        return None
    side, _, theirs = str(column.custom("from") or "").partition(".")
    if side:
        return ("other", theirs) if side == name else None
    return ("source", column.source_field) if column.is_handed_on else None


def _held(table: Table, name: str) -> dict[tuple[str, str], str]:
    """The key's column that tells each column of either side."""
    equal = given(table)[name]["on"]
    found: dict[tuple[str, str], str] = {}
    for column in table.key:
        origin = _origin(column, name)
        if origin is None:
            continue
        found.setdefault(origin, column.name)
        side, of = origin
        if side == "other" and of in equal:
            found.setdefault(("source", equal[of]), column.name)
        if side == "source":
            for theirs in (theirs for theirs, own in equal.items() if own == of):
                found.setdefault(("other", theirs), column.name)
    return found


def _check_key(table: Table, source: Table, name: str, other: Table) -> None:
    held = _held(table, name)
    lacks = [f"{source.id}.{c.name}" for c in source.key if ("source", c.name) not in held]
    lacks += [f"{name}.{c.name}" for c in other.key if ("other", c.name) not in held]
    if lacks:
        raise ContractError(
            f"pairs: the primary key has to tell each pair, so it holds the keys of {source.id} "
            f"and {other.id}, taken as they are. It lacks {', '.join(lacks)}"
        )


def of_the_source(table: Table, source: Table) -> list[str]:
    """The columns of the table that tell which row of the source a pair is of."""
    held = _held(table, next(iter(given(table))))
    return [held["source", column.name] for column in source.key]


def counted(
    tables: Tables, warehouse: Path, absent: Collection[str] = ()
) -> dict[str, dict[str, int]]:
    """For each table of pairs in a finished build: the rows of its source, the pairs, and the most
    of them that one row of the source has. `absent` are the tables that only report and that dbt
    could not build: what reads one has no count."""
    found: dict[str, dict[str, int]] = {}
    paired = [t for t in tables.values() if t.folder is not None and given(t)]
    if not paired:
        return found
    with duckdb.connect(str(warehouse), read_only=True) as con:
        con.execute(IN_UTC)
        for table in paired:
            source = model_named(tables, table.source)
            if table.is_ephemeral or source.is_ephemeral:  # there are no rows to count
                continue
            if any(f"{t.schema}.{t.model_name}" in absent for t in (table, source)):
                continue
            by = ", ".join(map(quote, of_the_source(table, source)))
            asked = (
                f"select (select count(*) from {_relation(source)}), coalesce(sum(n), 0)::bigint, "
                "coalesce(max(n), 0) from (select count(*) as n from "
                f"{_relation(table)} group by {by})"
            )
            row = con.execute(asked).fetchone()
            found[table.id] = dict(zip(("rows", "pairs", "most_for_one"), row or (), strict=True))
    return found


def _relation(table: Table) -> str:
    return f"{quote(str(table.schema))}.{quote(table.model_name)}"


# ------------------------------------------------- what a filter compares


def _check_compared(table: Table, source: Table, name: str) -> None:
    text = table.project.rules.expanded(str(table.custom("filter") or "true"))
    tree = parsed(f"select {text}")["select_list"][0]
    own = {c.name.lower() for c in source.columns}
    theirs = {c.name.lower() for c in table.columns if (_origin(c, name) or ("",))[0] == "other"}
    if not _compares(tree, name.lower(), own, theirs - own):
        raise ContractError(
            f"pairs: {name}: with on: {{}} the filter compares a column of {source.id} with one of "
            f"{name}, as in day <= {name}.day. This one would pair every row with every row"
        )


def _compares(tree: Any, name: str, own: set[str], theirs: set[str]) -> bool:
    """Whether a row of one side has to fit one of the other for this to hold."""
    kind, parts = str(tree.get("type")), tree.get("children") or []
    if kind in ("CONJUNCTION_AND", "CONJUNCTION_OR"):
        found = (_compares(part, name, own, theirs) for part in parts)
        return any(found) if kind == "CONJUNCTION_AND" else all(found)
    if kind == "OPERATOR_NOT":
        return _compares(parts[0], name, own, theirs)
    sides = {*_sides(tree, name, own, theirs)}
    return len(sides) == 2


def _sides(tree: Any, name: str, own: set[str], theirs: set[str]) -> Iterator[str]:
    if isinstance(tree, list):
        for part in tree:
            yield from _sides(part, name, own, theirs)
    elif isinstance(tree, dict):
        first, *rest = [str(n).lower() for n in tree.get("column_names") or [""]]
        if rest and first == name:
            yield "other"
        elif first in own or (rest and first == "src"):
            yield "source"
        elif first in theirs:
            yield "other"
        for part in tree.values():
            yield from _sides(part, name, own, theirs)
