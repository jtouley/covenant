"""Compare two local warehouses without serving either or printing any row values."""

from collections.abc import Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import duckdb

from covenant.build.rows import side_by_side
from covenant.column_types import places
from covenant.sqltext import quote

Connection = duckdb.DuckDBPyConnection
Report = dict[str, Any]
Name = tuple[str, str]


def _catalog(con: Connection, side: str) -> dict[Name, dict[str, str]]:
    found: dict[Name, dict[str, str]] = {}
    rows = con.execute(
        "SELECT schema_name, table_name, column_name, data_type FROM duckdb_columns() "
        "WHERE database_name = ? AND NOT internal ORDER BY 1, 2, column_index",
        [side],
    )
    for schema, table, column, kind in rows.fetchall():
        found.setdefault((schema, table), {})[column] = kind
    return found


def _unmatched(con: Connection, left: str, right: str) -> int:
    # Include multiplicities. Two copies of an observation count twice.
    sql = f"SELECT count(*) FROM (FROM {left} EXCEPT ALL FROM {right})"
    return int(con.execute(sql).fetchall()[0][0])


def _unit(kind: str) -> str | None:
    scale = places(kind)
    if scale is None or not kind.startswith("DECIMAL"):
        return None
    return "0." + "0" * (scale - 1) + "1" if scale else "1"


def _counts(column: str, kind: str) -> tuple[str, str]:
    a, b = f"a.{quote(column)}", f"b.{quote(column)}"
    differs = f"{a} IS DISTINCT FROM {b}"
    count = f"count(*) FILTER (WHERE {differs})"
    if unit := _unit(kind):
        # Adding one to the smaller of two different values stays in range even
        # where subtracting opposite signs would overflow DECIMAL(38, s).
        close = (
            f"CASE WHEN {a} < {b} THEN {a} + '{unit}'::{kind} = {b} "
            f"WHEN {b} < {a} THEN {b} + '{unit}'::{kind} = {a} ELSE false END"
        )
        count += f", bool_and({close}) FILTER (WHERE {differs})"
    elif kind in ("FLOAT", "DOUBLE"):
        # Diagnose the displayed values only if both round-trip without loss.
        x, y = (f"try_cast({v}::varchar as decimal(30,12))" for v in (a, b))
        delta = (
            f"CASE WHEN {x}::varchar::{kind} = {a} AND {y}::varchar::{kind} = {b} "
            f"THEN abs({x}-{y}) ELSE 0 END"
        )
        for agg in ("min", "max"):
            count += f", {agg}({delta}) FILTER (WHERE {differs})"
    return differs, count


def _hint(kind: str, values: Iterator[Any]) -> Report:
    if unit := _unit(kind):
        return {"each_by": unit} if next(values) else {}
    if kind in ("FLOAT", "DOUBLE"):
        low, high = next(values), next(values)
        if low and low == high and low in {Decimal(1).scaleb(-n) for n in range(1, 13)}:
            return {"possible_rounding": format(low.normalize(), "f")}
    return {}


def _keyed(
    con: Connection, left: str, right: str, keys: list[str], shape: dict[str, str]
) -> Report:
    same = " AND ".join(f"a.{quote(k)} IS NOT DISTINCT FROM b.{quote(k)}" for k in keys)
    fields = {c: t for c, t in shape.items() if c not in keys}
    terms = [_counts(c, t) for c, t in fields.items()]
    differs = " OR ".join(term for term, _ in terms) or "false"
    select = ["count(*)", f"count(*) FILTER (WHERE {differs})", *(count for _, count in terms)]
    sql = f"SELECT {', '.join(select)} FROM {left} a JOIN {right} b ON {same}"
    matched, changed, *counts = con.execute(sql).fetchall()[0]
    values = iter(counts)
    columns = {}
    for name, kind in fields.items():
        n = next(values)
        hint = _hint(kind, values)
        if n:
            columns[name] = {"changed": n} | hint
    removed, added = (
        con.execute(f"SELECT count(*) FROM {side}").fetchall()[0][0] - matched
        for side in (left, right)
    )
    return {
        "same": not (removed or added or changed),
        "removed": removed,
        "added": added,
        "changed": changed,
        "columns": columns,
    }


def _table(con: Connection, name: Name, keys: list[str], shape: dict[str, str]) -> Report:
    relation = ".".join(map(quote, name))
    left, right = f"a_db.{relation}", f"b_db.{relation}"
    if keys and set(keys) <= shape.keys():
        group = ", ".join(map(quote, keys))
        repeated = f"GROUP BY {group} HAVING count(*) > 1 LIMIT 1"
        if not any(
            con.execute(f"SELECT 1 FROM {side} {repeated}").fetchone() for side in (left, right)
        ):
            return _keyed(con, left, right, keys, shape)
    old, new = _unmatched(con, left, right), _unmatched(con, right, left)
    return {"same": old == new == 0, "only_old": old, "only_new": new}


def _included(names: set[Name], exclude: Mapping[str, str]) -> list[Name]:
    omitted = {
        name
        for name in names
        if "." not in name[0] and "." not in name[1] and ".".join(name) in exclude
    }
    if len(omitted) != len(exclude):
        raise ValueError("diff_exclude names a table absent from both warehouses")
    if omitted and omitted == names:
        raise ValueError("diff_exclude leaves nothing to compare")
    return sorted(names - omitted)


def warehouses(
    old: Path,
    new: Path,
    keys: Mapping[Name, list[str]],
    memory_limit: str,
    exclude: Mapping[str, str] | None = None,
) -> Report:
    """One entry per table or view, including those without contracts."""
    try:
        with (
            TemporaryDirectory() as folder,
            side_by_side(old, new, Path(folder), memory_limit) as con,
        ):
            con.execute("SET enable_external_access = false")
            before, after = (_catalog(con, side) for side in ("a_db", "b_db"))
            names = before.keys() | after.keys()
            if not names:
                raise ValueError("there is no table or view to compare")
            tables = []
            for name in _included(names, exclude or {}):
                if name not in before or name not in after:
                    diff = {"same": False, "missing_from": "old" if name not in before else "new"}
                elif list(before[name].items()) != list(after[name].items()):
                    diff = {"same": False, "schema_changed": True}
                else:
                    diff = _table(con, name, keys.get(name, []), before[name])
                tables.append({"schema": name[0], "table": name[1], **diff})
    except duckdb.Error as exc:
        raise ValueError(f"cannot compare both warehouses ({type(exc).__name__})") from None
    return {
        "same": all(t["same"] for t in tables),
        "tables": tables,
        "excluded": dict(exclude or {}),
    }
