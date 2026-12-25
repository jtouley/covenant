"""Which rows of a mart changed between two builds, not only how many there are.

New days arrive with every build, so a total hides rows that went missing or were
given other values. Each mart's rows are matched by the key its contract declares,
and only the rows the old build already had are counted: gone, or changed.

From QuantFlux's row_changes.py, after coffee-data-tracker's release_changes model, which
explains every past row a release changes.
"""

import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import duckdb

from covenant.contracts import Table
from covenant.sqltext import literal, quote

# Two sums of the same numbers in another order may differ in the last digits.
TOLERANCE = 1e-9
LOOSE = ("DOUBLE", "FLOAT")
PASS_ROWS = 20_000_000
EXACT = "_exact"  # no contract can declare it: a column's name starts with a letter


def _columns(connection: duckdb.DuckDBPyConnection, side: str, table: str) -> dict[str, str]:
    schema, name = table.split(".", 1)
    found = connection.execute(
        "SELECT column_name, data_type FROM duckdb_columns() "
        "WHERE database_name = ? AND schema_name = ? AND table_name = ?",
        [side, schema, name],
    ).fetchall()
    return dict(found)


def _differs(column: str) -> str:
    """Two numbers that are not the same, nor both finite and a last digit apart. DuckDB answers
    a division by zero with NaN or infinity, which no difference can be taken of."""
    a, b = f"a.{quote(column)}", f"b.{quote(column)}"
    close = (
        f"isfinite({a}) AND isfinite({b}) "
        f"AND abs({a} - {b}) <= {TOLERANCE} * greatest(abs({a}), abs({b}))"
    )
    return f"({a} IS DISTINCT FROM {b} AND NOT coalesce({close}, false))"


def _past(
    connection: duckdb.DuckDBPyConnection, table: str, key: list[str], rows: int
) -> dict[str, int] | None:
    """The old build's rows that are gone or changed in the new one.

    Only the key, the numbers that may differ in their last digits and a hash of
    everything else are joined, PASS_ROWS at a time: joining a mart of 116 million
    rows whole took 12 GB of memory, or 20 GB of disk."""
    old, new = (_columns(connection, side, table) for side in ("a_db", "b_db"))
    if not key or not set(key) <= old.keys() & new.keys():
        return None
    shared = [c for c in old if c in new and c not in key and old[c] == new[c]]
    loose = [c for c in shared if old[c] in LOOSE]
    exact = ", ".join(quote(c) for c in shared if c not in loose) or "0"
    keys = ", ".join(map(quote, key))
    columns = ", ".join([keys, *map(quote, loose)])
    schema, name = map(quote, table.split(".", 1))
    passes = 1 + rows // PASS_ROWS

    def side(database: str) -> str:
        return (
            f"(SELECT {columns}, hash({exact}) AS {EXACT} "
            f"FROM {database}.{schema}.{name} WHERE hash({keys}) % {passes} = $1)"
        )

    changed = " OR ".join([f"a.{EXACT} <> b.{EXACT}", *map(_differs, loose)])
    matched = " AND ".join(f"a.{quote(c)} = b.{quote(c)}" for c in key)
    sql = (
        f"SELECT count(*) FILTER (WHERE b.{EXACT} IS NULL), "
        f"count(*) FILTER (WHERE b.{EXACT} IS NOT NULL AND ({changed})) "
        f"FROM {side('a_db')} a LEFT JOIN {side('b_db')} b ON {matched}"
    )
    found = [connection.execute(sql, [n]).fetchall()[0] for n in range(passes)]
    return {"gone": sum(f[0] for f in found), "changed": sum(f[1] for f in found)}


def add(
    changes: Mapping[str, Any],
    old: Path,
    new: Path,
    served: Mapping[str, Table],
    memory_limit: str = "6GB",
) -> None:
    """Give each served table that differs between the two warehouses its `past` counts.
    `served` maps a table's name in the warehouse to its contract."""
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
    with tempfile.TemporaryDirectory(dir=new.parent) as spill, duckdb.connect() as con:
        con.execute(f"SET temp_directory = {literal(spill)}")
        con.execute("SET TimeZone = 'UTC'")
        con.execute(f"SET memory_limit = '{memory_limit}'")
        for side, path in (("a_db", old), ("b_db", new)):
            con.execute(f"ATTACH {literal(str(path))} AS {side} (READ_ONLY)")
        for name in differing:
            table = served[name]
            rows = changes["tables"][name]["rows"]["old"]
            if past := _past(con, name, [c.name for c in table.key], rows):
                # A pooled row is meant to move as new events join it.
                changes["tables"][name]["past"] = past | {
                    "pooled": bool(table.custom("derivedOutput"))
                }
