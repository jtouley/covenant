"""The loads that a history takes in and staging does not: every one but the newest of its period.

Staging judges the newest file of each period. A history reads them all, so a file that a build
refused would be in it once a good one followed. Each such load is asked here what the newest is
asked, but its age, as the newest of its period. What the build in use judged is not asked again.
"""

import tempfile
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path

import duckdb

from covenant import quality
from covenant.contracts import Table, Tables
from covenant.generate import raw_sql
from covenant.history import History, history_of
from covenant.incremental import incremental_of
from covenant.lake import accept, formats
from covenant.lake.reading import source_format
from covenant.lake.sources import Source
from covenant.lake.store import Load, read_raw
from covenant.sqltext import IN_UTC, literal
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
    lake: Path,
    catalog: Mapping[str, Source],
) -> tuple[list[str], list[str]]:
    """A line for each load that breaks a rule, and one for each column that a load's file lacks,
    of which less is asked. `judged` has, by source table, the versions of the loads that the build
    in use has judged; `asked` names the source tables to judge."""
    found: list[str] = []
    said: list[str] = []
    with duckdb.connect(str(warehouse)) as con:
        con.execute(IN_UTC)
        for name, history in histories(tables).items():
            if name not in asked:
                continue
            source = str(history.source.custom("catalogSource"))
            loads = inputs.get(source, [])
            newest = {load.period: load.dataset_version for load in loads}
            done = {*newest.values(), *judged.get(name, ())}
            if unjudged := [load for load in loads if load.dataset_version not in done]:
                lacking = {
                    load.dataset_version: _lacking(con, lake, catalog[source], history.source, load)
                    for load in unjudged
                }
                found += _judged(con, tables, history, unjudged, lacking)
                said += [
                    f"{history.table.id}: the load {load.dataset_version} of {load.period} has no "
                    f"column {column}, so no rule of {column} is asked of it but required"
                    for load in unjudged
                    for column in sorted(lacking[load.dataset_version])
                ]
    return found, said


def _lacking(
    con: duckdb.DuckDBPyConnection, lake: Path, source: Source, table: Table, load: Load
) -> set[str]:
    """The columns that no file of the load has."""
    want, fmt = accept.wanted(table), source_format(source)
    seen: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="covenant-past-") as folder:
        for number, payload in enumerate(load.payloads):
            about = want.about(payload.retrieved_at, payload.last_modified)
            raw = read_raw(lake, payload.raw_sha256)
            seen |= formats.present(con, raw, fmt, about, Path(folder) / str(number))
    return set(want.fields) - seen


def _judged(
    con: duckdb.DuckDBPyConnection,
    tables: Tables,
    history: History,
    loads: Iterable[Load],
    lacking: Mapping[str, Collection[str]],
) -> list[str]:
    source = history.source
    every = _every_load(tables, history)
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
        checks = quality.of_each_load(source, tables, lacking[version])
        broken, required = _asked(con, checks, known, (raw_relation(source), rows), hidden)
        if broken:
            lines.append(
                f"{history.table.id}: the load {version} of {load.period}, which it takes in and "
                f"no served build has judged, breaks {source.id}: {' '.join(broken)} Set it aside "
                f"with covenant ingest {catalog} --reject {version} --reason WHY"
                + (f", or don't call {', '.join(required)} required." if required else "")
            )
    return lines


def _asked(
    con: duckdb.DuckDBPyConnection,
    checks: Iterable[quality.Check],
    known: Mapping[str, str],
    raw: tuple[str, str],
    hidden: bool,
) -> tuple[list[str], list[str]]:
    """What one load breaks, also where a rule reads the raw table, and which of it is required."""
    broken, required = [], []
    for check in checks:
        try:
            value = quality.answered(con, check.sql(known).replace(*raw))
        except duckdb.Error:
            broken.append(f"{check.name} could not run.")
            continue
        if check.judged(value) in quality.HELD:
            broken.append(quality.told_of_a_load(check, value, hidden))
            required += [str(check.column)] if check.kind == "not_null" else []
    return broken, required


def _every_load(tables: Tables, history: History) -> str:
    """The raw table that has the loads: all of them, or what an incremental history had to read."""
    plain = [
        h.table
        for h in map(lambda t: history_of(t, tables), tables.values())
        if h and h.source.id == history.source.id and incremental_of(h.table, tables) is None
    ]
    name = f"{history.source.id}{EVERY_LOAD}" if plain else history.raw_loads
    return raw_relation(history.source, name)
