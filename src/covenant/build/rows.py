"""Which rows of a mart changed between two builds, not only how many there are.

New days arrive with every build, so a total hides rows that went missing or were
given other values. Each mart's rows are matched by the key its contract declares,
and only the rows the old build already had are counted: gone, or changed. A version in a
history that a new load ended is neither, and counted as that. Without a
key that both builds hold, a row is matched by all it holds: one the new build has no
equal of has changed, or is gone where the table is that much shorter.

From QuantFlux's row_changes.py, after coffee-data-tracker's release_changes model, which
explains every past row a release changes.
"""

import tempfile
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb

from covenant.column_types import hashed
from covenant.contracts import Table
from covenant.history import ENDS, TO
from covenant.sqltext import IN_UTC, literal, quote
from covenant.taken_out import TakenOut

# Two sums of the same numbers in another order may differ in the last digits.
TOLERANCE = 1e-9
NEAR = 1e-3  # no value further from a whole number is taken for one, however large
WHOLE = 2**53  # past it a DOUBLE holds no longer every whole number
LOOSE = ("DOUBLE", "FLOAT")
PASS_ROWS = 20_000_000
EXACT = "_exact"  # no contract can declare it: a column's name starts with a letter


def columns_of(connection: duckdb.DuckDBPyConnection, side: str, table: str) -> dict[str, str]:
    schema, name = table.split(".", 1)
    found = connection.execute(
        "SELECT column_name, data_type FROM duckdb_columns() "
        "WHERE database_name = ? AND schema_name = ? AND table_name = ?",
        [side, schema, name],
    ).fetchall()
    return dict(found)


def differs(column: str) -> str:
    """Two numbers that are not the same, nor both finite and a last digit apart. DuckDB answers
    a division by zero with NaN or infinity, which no difference can be taken of. Two whole numbers
    are apart by one or more, as two ids are."""
    a, b = f"a.{quote(column)}", f"b.{quote(column)}"
    close = (
        f"isfinite({a}) AND isfinite({b}) AND (trunc({a}) <> {a} OR trunc({b}) <> {b} "
        f"OR greatest(abs({a}), abs({b})) > {WHOLE}) "
        f"AND abs({a} - {b}) <= {TOLERANCE} * greatest(abs({a}), abs({b}))"
    )
    return f"({a} IS DISTINCT FROM {b} AND NOT coalesce({close}, false))"


def _whole(column: str) -> str:
    """A number that may differ in its last digits, as it is hashed: by its sign and by steps of
    TOLERANCE on a logarithmic scale, where no round number lies on the edge of a step. One that is
    whole, or as near to it as TOLERANCE, is that: as an id has no last digit. Two numbers on the
    two sides of another step are still told apart, however near they are."""
    c = quote(column)
    # A half of a step on, as the logarithm of 1 is 0.
    step = f"floor(ln(abs({c})) / {TOLERANCE} + 0.5)"
    near = f"abs({c}) <= {WHOLE} AND abs({c} - round({c})) <= least({TOLERANCE} * abs({c}), {NEAR})"
    return (
        f"CASE WHEN isfinite({c}) THEN sign({c})::DOUBLE ELSE {c} END, "
        f"CASE WHEN NOT isfinite({c}) OR {c} = 0 THEN NULL WHEN {near} THEN round({c}) END, "
        f"CASE WHEN isfinite({c}) AND {c} <> 0 AND NOT ({near}) THEN {step} END"
    )


def _past(
    connection: duckdb.DuckDBPyConnection,
    table: str,
    key: list[str],
    rows: Mapping[str, int],
    apart: Collection[str] = (),
    ends: Collection[str] = (),
) -> dict[str, int]:
    """The old build's rows that are gone or changed in the new one. `rows` is how many each held,
    `apart` the columns that are expected to change, `ends` those that say how a version of a row
    ended: filled where they were empty, and all else alike, it has `ended` and not changed.

    Only the key, the numbers that may differ in their last digits and a hash of
    everything else are joined, PASS_ROWS at a time: joining a mart of 116 million
    rows whole took 12 GB of memory, or 20 GB of disk."""
    old, new = (columns_of(connection, side, table) for side in ("a_db", "b_db"))
    both = [c for c in old if c in new and (c in key or c not in apart)]
    # A column of another type is compared as the new type holds it.
    was = {c: quote(c) if old[c] == new[c] else f"TRY_CAST({quote(c)} AS {new[c]})" for c in both}
    schema, name = map(quote, table.split(".", 1))
    # Where a key does not say which row is which, as of a build that had several rows to one key
    # of now, each lost row would be counted as the one that is left.
    a_side = ", ".join(f"{was[c]} AS {quote(c)}" for c in both) or "0 AS nothing"
    b_side = ", ".join(map(quote, both)) or "0 AS nothing"
    sides = (
        f"(SELECT {a_side} FROM a_db.{schema}.{name})",
        f"(SELECT {b_side} FROM b_db.{schema}.{name})",
    )
    passes = 1 + rows["old"] // PASS_ROWS
    loose = [c for c in both if c not in key and new[c] in LOOSE]
    keyed = bool(key) and set(key) <= set(both)
    if keyed and not _twice(connection, sides, key, passes):
        told = [c for c in both if c in ends] if TO in both else []
        exact = [c for c in both if c not in {*key, *loose, *told}]
        sql = _by_key(sides, key, [hashed(c, new[c]) for c in exact], loose, told, passes)
        found = [connection.execute(sql, [n]).fetchall()[0] for n in range(passes)]
        gone, changed, ended = (sum(counts) for counts in zip(*found, strict=True))
        return {"gone": gone, "changed": changed} | ({"ended": ended} if told else {})
    exact = [hashed(c, new[c]) for c in both if c not in loose]

    def lacks(exact: list[str], loose: list[str]) -> int:
        sql = _by_row(sides, exact, loose, passes)
        return sum(connection.execute(sql, [n]).fetchall()[0][0] for n in range(passes))

    # By their keys, or the new rows would make up for the lost ones.
    lost = lacks([hashed(c, new[c]) for c in key], []) if keyed else rows["old"] - rows["new"]
    gone = max(lost, 0)
    return {"gone": gone, "changed": lacks(exact, loose) - gone}


def _twice(
    connection: duckdb.DuckDBPyConnection, sides: tuple[str, str], key: list[str], passes: int
) -> bool:
    """Whether a key stands twice in one of the two builds."""
    keys = ", ".join(map(quote, key))
    return any(
        connection.execute(
            f"SELECT 1 FROM {side} WHERE hash({keys}) % {passes} = $1 "
            f"GROUP BY {keys} HAVING count(*) > 1 LIMIT 1",
            [n],
        ).fetchall()
        for side in sides
        for n in range(passes)
    )


def _by_key(
    sides: tuple[str, str],
    key: list[str],
    exact: list[str],
    loose: list[str],
    ends: list[str],
    passes: int,
) -> str:
    """The rows gone, changed and ended, each matched by its key."""
    keys, columns = ", ".join(map(quote, key)), ", ".join(map(quote, [*key, *loose, *ends]))
    rest = ", ".join(exact) or "0"
    a, b = (
        f"(SELECT {columns}, hash({rest}) AS {EXACT} FROM {side} "
        f"WHERE hash({keys}) % {passes} = $1)"
        for side in sides
    )
    changed = " OR ".join([f"a.{EXACT} <> b.{EXACT}", *map(differs, loose)])
    ended = f"a.{TO} IS NULL AND b.{TO} IS NOT NULL" if ends else "false"
    moved = " OR ".join(f"a.{quote(c)} IS DISTINCT FROM b.{quote(c)}" for c in ends) or "false"
    # An empty key column is a value like any other: `=` would call its row gone.
    matched = " AND ".join(f"a.{quote(c)} IS NOT DISTINCT FROM b.{quote(c)}" for c in key)
    return (
        f"SELECT count(*) FILTER (WHERE b.{EXACT} IS NULL), "
        f"count(*) FILTER (WHERE b.{EXACT} IS NOT NULL "
        f"AND ({changed} OR (({moved}) AND NOT ({ended})))), "
        f"count(*) FILTER (WHERE b.{EXACT} IS NOT NULL AND NOT ({changed}) AND {ended}) "
        f"FROM {a} a LEFT JOIN {b} b ON {matched}"
    )


def _by_row(sides: tuple[str, str], exact: list[str], loose: list[str], passes: int) -> str:
    """The rows that the new build has no equal of, where no key says which row is which."""
    whole = ", ".join([*exact, *map(_whole, loose)]) or "0"
    a, b = (
        f"(SELECT {EXACT}, count(*) AS n FROM (SELECT hash({whole}) AS {EXACT} FROM {side}) "
        f"WHERE {EXACT} % {passes} = $1 GROUP BY ALL)"
        for side in sides
    )
    return (
        "SELECT coalesce(sum(greatest(a.n - coalesce(b.n, 0), 0)), 0)::BIGINT "
        f"FROM {a} a LEFT JOIN {b} b USING ({EXACT})"
    )


def taken(
    connection: duckdb.DuckDBPyConnection,
    table: str,
    key: list[str],
    rows: Mapping[str, int],
    given: TakenOut,
) -> dict[str, Any]:
    """How many of the rows that are gone were of a name in the list, and of how many names. Or
    `unknown`, why that can't be told. A name that the new table still holds was not taken out."""
    found: dict[str, Any] = {"list": given.model, "most": given.names or 0, "reason": given.reason}
    if given.names is None:
        said = f"the setting {given.setting} holds no whole number for how many may go"
        return found | {"rows": 0, "names": 0, "unknown": said}
    if why := _untold(connection, table, key, rows, given):
        return found | {"rows": 0, "names": 0, "unknown": why}
    place, listed = (".".join(map(quote, name.split(".", 1))) for name in (table, given.relation))
    passes, keys = 1 + rows["old"] // PASS_ROWS, ", ".join(map(quote, key))
    own, theirs = quote(given.own), quote(given.theirs)
    matched = " AND ".join(f"a.{quote(c)} IS NOT DISTINCT FROM b.{quote(c)}" for c in key)
    a, b = (
        f"(SELECT * FROM {side}.{place} WHERE hash({keys}) % {passes} = $1)"
        for side in ("a_db", "b_db")
    )
    kind = columns_of(connection, "a_db", table)[given.own]
    connection.execute(f"CREATE OR REPLACE TEMP TABLE _gone (name {kind}, n BIGINT)")
    for n in range(passes):
        connection.execute(
            f"INSERT INTO _gone SELECT a.{own}, count(*) FROM {a} a WHERE a.{own} IS NOT NULL "
            f"AND NOT EXISTS (SELECT 1 FROM {b} b WHERE {matched}) GROUP BY ALL",
            [n],
        )
    counts = connection.execute(
        "SELECT coalesce(sum(n), 0)::BIGINT, count(DISTINCT name) FROM _gone g "
        f"WHERE EXISTS (SELECT 1 FROM b_db.{listed} l WHERE l.{theirs} = g.name) "
        f"AND NOT EXISTS (SELECT 1 FROM b_db.{place} b WHERE b.{own} = g.name)"
    ).fetchall()[0]
    return found | dict(zip(("rows", "names"), counts, strict=True))


def _untold(
    connection: duckdb.DuckDBPyConnection,
    table: str,
    key: list[str],
    rows: Mapping[str, int],
    given: TakenOut,
) -> str | None:
    """Why nothing tells which rows were taken out, if so."""
    old, new = (columns_of(connection, side, table) for side in ("a_db", "b_db"))
    listed = columns_of(connection, "b_db", given.relation)
    if not listed:
        return f"{given.model} is not in the new build"
    kinds = {old.get(given.own), new.get(given.own), listed.get(given.theirs)}
    if None in kinds or len(kinds) > 1:
        return f"{given.own} or the {given.theirs} of {given.model} is missing or of another type"
    if any(old.get(c) != new.get(c) for c in key):
        return "its key has other columns than before"
    place = ".".join(map(quote, table.split(".", 1)))
    sides = (f"a_db.{place}", f"b_db.{place}")
    if _twice(connection, sides, key, 1 + rows["old"] // PASS_ROWS):
        return "a key stands twice"
    return None


@contextmanager
def side_by_side(
    old: Path, new: Path, folder: Path, memory_limit: str
) -> Iterator[duckdb.DuckDBPyConnection]:
    """Two builds as a_db and b_db. What does not fit in memory is written under `folder`."""
    with tempfile.TemporaryDirectory(dir=folder) as spill, duckdb.connect() as con:
        con.execute(f"SET temp_directory = {literal(spill)}")
        con.execute(IN_UTC)
        con.execute(f"SET memory_limit = '{memory_limit}'")
        for side, path in (("a_db", old), ("b_db", new)):
            con.execute(f"ATTACH {literal(str(path))} AS {side} (READ_ONLY)")
        yield con


def add(
    changes: Mapping[str, Any],
    old: Path,
    new: Path,
    served: Mapping[str, Table],
    memory_limit: str = "6GB",
    left_out: Mapping[str, TakenOut] | None = None,
) -> None:
    """Give each served table that differs between the two warehouses its `past` counts.
    `served` maps a table's name in the warehouse to its contract, and `left_out` to what that says
    of rows that were taken out."""
    differing = [
        name
        for name, change in changes["tables"].items()
        if name in served
        and "missing_from" not in change
        and not change["same"]
        and change["rows"]["old"]
    ]
    if not differing:
        return
    with side_by_side(old, new, new.parent, memory_limit) as con:
        for name in differing:
            table = served[name]
            change = changes["tables"][name]
            key = [c.name for c in table.key]
            apart = change.get("expected", ())
            ends = ENDS if table.custom("history") else ()
            past = _past(con, name, key, change["rows"], apart, ends)
            # A pooled row is meant to move as new events join it.
            change["past"] = past | {"pooled": bool(table.custom("derivedOutput"))}
            if past["gone"] and (given := (left_out or {}).get(name)):
                change["past"]["taken"] = taken(con, name, key, change["rows"], given)
