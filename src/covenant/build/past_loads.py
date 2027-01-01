"""The loads that a history takes in and staging does not: every one but the newest of its period.

Staging reads the newest file of each period, so the rules of a source's contract judge that one.
A history reads them all, so a file that a build refused would be in it once a good one followed.
Each such load is judged here as the newest of its period would have been: by those rules, over the
table that staging would have made with it in that place. What the build in use judged is not
asked again.
"""

from collections.abc import Collection, Iterable, Mapping
from pathlib import Path

import duckdb

from covenant import quality
from covenant.contracts import Table, Tables
from covenant.generate import raw_sql
from covenant.history import History, history_of
from covenant.incremental import incremental_of
from covenant.lake.store import Load
from covenant.sqltext import IN_UTC, literal, quote
from covenant.staging import EVERY_LOAD, raw_relation

VIEW = "covenant_past_load"


def histories(tables: Tables) -> dict[str, History]:
    """A history of each source's table that has one over files, by the id of that table."""
    found = (history_of(table, tables) for table in tables.values() if not table.is_raw)
    return {h.source.id: h for h in found if h and h.source.reads_text}


def refused(
    tables: Tables,
    warehouse: Path,
    inputs: Mapping[str, list[Load]],
    judged: Mapping[str, Collection[str]],
    asked: Collection[str],
) -> list[str]:
    """A line for each load that breaks a rule. `judged` has, by source table, the versions of the
    loads that the build in use has judged; `asked` names the source tables to judge."""
    found = []
    with duckdb.connect(str(warehouse)) as con:
        con.execute(IN_UTC)
        for name, history in histories(tables).items():
            if name not in asked:
                continue
            loads = inputs.get(str(history.source.custom("catalogSource")), [])
            newest = {load.period: load.dataset_version for load in loads}
            done = {*newest.values(), *judged.get(name, ())}
            if unjudged := [load for load in loads if load.dataset_version not in done]:
                found += _judged(con, tables, history, unjudged)
    return found


def _judged(
    con: duckdb.DuckDBPyConnection, tables: Tables, history: History, loads: Iterable[Load]
) -> list[str]:
    source = history.source
    every = _every_load(tables, history)
    checks = quality.of_each_load(source, tables)
    hidden = quality.hiding(tables)(source.model_name)
    known = quality.relations(tables) | {source.model_name: VIEW, quality.TABLE: VIEW}
    staging = raw_sql(source)
    catalog = str(source.custom("catalogSource"))
    lines = []
    for load in loads:
        version = load.dataset_version
        # The newest file of each other period, as staging had them, and this load in its period.
        rows = (
            f"(select * from {raw_relation(source)} where _period <> {literal(load.period)} "
            f"union all by name select * from {every} where _snapshot_id = {literal(version)})"
        )
        view = staging.replace(f"{{{{ source('raw', '{source.id}') }}}}", rows)
        con.execute(f"create or replace temp view {VIEW} as {view}")
        empty = _empty(con, source, version)
        broken = []
        for check in checks:
            if check.column in empty:
                continue
            try:
                value = quality.answered(con, check.sql(known))
            except duckdb.Error:
                broken.append(f"{check.name} could not run.")
                continue
            if check.judged(value) in quality.HELD:
                broken.append(quality.told_of_a_load(check, value, hidden))
        if broken:
            lines.append(
                f"{history.table.id}: the load {version} of {load.period}, which it takes in and "
                f"no served build has judged, breaks {source.id}: {' '.join(broken)} Set it aside "
                f"with covenant ingest {catalog} --reject {version} --reason WHY"
            )
    return lines


def _every_load(tables: Tables, history: History) -> str:
    """The raw table that has the loads: all of them, or what an incremental history had to read."""
    plain = [
        h.table
        for h in map(lambda t: history_of(t, tables), tables.values())
        if h and h.source.id == history.source.id and incremental_of(h.table, tables) is None
    ]
    name = f"{history.source.id}{EVERY_LOAD}" if plain else history.raw_loads
    return raw_relation(history.source, name)


def _empty(con: duckdb.DuckDBPyConnection, source: Table, version: str) -> set[str]:
    """The columns without any value in the load. A file from before a column was there looks so,
    and nothing is asked of them, as of what such a file lacks (staging.py)."""
    names = [c.name for c in source.columns]
    counts = ", ".join(f"count({quote(name)})" for name in names)
    (row,) = con.execute(
        f"select {counts} from {VIEW} where _snapshot_id = {literal(version)}"
    ).fetchall()
    return {name for name, count in zip(names, row, strict=True) if not count}
