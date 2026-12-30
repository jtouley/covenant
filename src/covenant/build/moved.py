"""The rows that were added, removed or changed between two builds, one line for each, as a change
feed gives them: with the names that DuckLake's table_changes and Delta's change feed use, so what
reads this list could read theirs.

BigQuery's CHANGES and DuckLake's table_changes read this from a log that the table keeps, which
knows an update only where one was written as such: after a table was replaced, as every build here
does, they call all of its rows new. The two builds and the contract's key say it either way, so any
two builds that are kept can be asked about, and a build's id is the place where a reader left off.

What counts as changed is what the shrink guard counts (rows.py), so the list and the numbers agree;
a version in a history that a load ended is listed as changed too.
"""

from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

from covenant.build.rows import EXACT, LOOSE, columns_of, differs, side_by_side
from covenant.column_types import hashed
from covenant.parquet import kept_whole
from covenant.sqltext import file_literal, literal, quote

# The first column of the list, as Delta and BigQuery name it. A contract can't declare it.
CHANGE = "_change_type"
INSERT, DELETE = "insert", "delete"
BEFORE, AFTER = "update_preimage", "update_postimage"
# As a person is told.
SAID = {DELETE: "removed", AFTER: "changed", INSERT: "added"}
SHOWN = 20


@dataclass(frozen=True)
class Side:
    """The rows of one of two builds: the relation, and the columns to show."""

    rows: str
    columns: Collection[str]
    where: str = ""


def listed(
    was: Side, now: Side, key: Collection[str], exact: Mapping[str, str], loose: Collection[str]
) -> str:
    """The query for what changed from the rows that were to those that are: by `key`, where one of
    the `exact` columns, given with their types, differs, or one of the `loose` by more than its
    last digits."""
    rest = ", ".join(hashed(name, kind) for name, kind in exact.items()) or "0"
    same = " and ".join(f"a.{quote(c)} is not distinct from b.{quote(c)}" for c in key)
    changed = "\n        or ".join([f"a.{EXACT} <> b.{EXACT}", *map(differs, loose)])
    but = f"{same} and ({changed})" if loose else f"{same} and {changed}"

    def held(name: str, side: Side) -> str:
        return (
            f"{name} as (\n  select\n    *,\n    hash({rest}) as {EXACT}\n"
            f"  from {side.rows} as held{side.where}\n)"
        )

    def rows(change: str, side: str, columns: Collection[str], there: str, where: str) -> str:
        other = {"a": "after as b", "b": "before as a"}[side]
        shown = "".join(f",\n  {side}.{quote(c)}" for c in columns)
        return (
            f"select\n  '{change}' as {CHANGE}{shown}\n"
            f"from {'before' if side == 'a' else 'after'} as {side}\n"
            f"where\n  {there} (\n    select 1 from {other}\n    where\n      {where}\n  )"
        )

    parts = (
        rows(DELETE, "a", was.columns, "not exists", same),
        rows(BEFORE, "a", was.columns, "exists", but),
        rows(AFTER, "b", now.columns, "exists", but),
        rows(INSERT, "b", now.columns, "not exists", same),
    )
    return f"with {held('before', was)},\n{held('after', now)}\n" + (
        "\nunion all by name\n".join(parts)
    )


def write(
    old: Path,
    new: Path,
    table: str,
    key: list[str],
    target: Path,
    *,
    apart: Collection[str] = (),
    memory_limit: str = "6GB",
) -> None:
    """Write the list of one table as Parquet, by its key. A row that changed is two: as it was and
    as it is. `apart` are the columns that move with every build: shown, and not compared."""
    with side_by_side(old, new, target.parent, memory_limit) as con:
        was, now = (columns_of(con, side, table) for side in ("a_db", "b_db"))
        for build, held in (("older", was), ("newer", now)):
            if not held:
                raise ValueError(f"the {build} build holds no {table}")
            if not key or not set(key) <= held.keys():
                raise ValueError(
                    f"{table} has no primary key that both builds hold, so nothing says which "
                    "row is which"
                )
        both = [c for c in was if c in now and c not in key and c not in apart]
        loose = [c for c in both if now[c] in LOOSE]
        # A column of another type is compared as the new type holds it.
        cast = [
            f"TRY_CAST({quote(c)} AS {now[c]}) AS {quote(c)}"
            for c in was
            if c in now and was[c] != now[c]
        ]
        recast = f" REPLACE ({', '.join(cast)})" if cast else ""
        schema, name = map(quote, table.split(".", 1))
        a = Side(f"(SELECT *{recast} FROM a_db.{schema}.{name})", was)
        b = Side(f"b_db.{schema}.{name}", now)
        rows = listed(a, b, key, {c: now[c] for c in both if c not in loose}, loose)
        _refuse_twice(con, table, key, a, b)
        by = ", ".join([*map(quote, key), f"{CHANGE} DESC"])
        shown = {row[0]: row[1] for row in con.execute(f"DESCRIBE {rows}").fetchall()}
        con.execute(
            f"COPY (SELECT {kept_whole(shown, table)} FROM ({rows}) ORDER BY {by}) "
            f"TO {literal(str(target))} (FORMAT parquet, COMPRESSION zstd)"
        )


def _refuse_twice(con: duckdb.DuckDBPyConnection, table: str, key: list[str], *sides: Side) -> None:
    keys = ", ".join(map(quote, key))
    for side in sides:
        twice = f"SELECT 1 FROM {side.rows} GROUP BY {keys} HAVING count(*) > 1 LIMIT 1"
        if con.execute(twice).fetchone():
            raise ValueError(
                f"a key of {table} stands there twice, so nothing says which row is which"
            )


def describe(path: Path, key: list[str], limit: int = SHOWN) -> Iterator[str]:
    """The list for a person: how many of each, then the first ones, with what is another value."""
    with duckdb.connect() as con:
        listed = f"read_parquet({file_literal(path)})"
        counted = f"SELECT {CHANGE}, count(*) FROM {listed} GROUP BY ALL"
        found = dict(con.execute(counted).fetchall())
        counts = [found.get(change, 0) for change in (DELETE, AFTER, INSERT)]
        yield "{:,} removed, {:,} changed, {:,} added".format(*counts)
        rows = con.execute(f"FROM {listed} LIMIT {2 * limit}")
        names = [column[0] for column in rows.description or ()]
        held = [dict(zip(names, row, strict=True)) for row in rows.fetchall()]
    shown = 0
    before: dict[str, Any] = {}
    for row in held:
        if shown == limit:
            break
        change = row.pop(CHANGE)
        if change == BEFORE:
            before = row
            continue
        shown += 1
        which = ", ".join(f"{c}={row[c]}" for c in key)
        moved = [c for c in row if change == AFTER and c not in key and row[c] != before[c]]
        values = "; ".join(f"{c}: {before[c]} -> {row[c]}" for c in moved)
        yield f"  {SAID[change]} {which}{f': {values}' if values else ''}"
    if (left := sum(counts) - shown) > 0:
        yield f"  and {left:,} more: --out FILE.parquet writes them all"
