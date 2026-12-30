"""One load as the typed tables a build makes of it, in memory.

For a source a tool reads straight from the lake, with no build in between: an index asked for
the moment it is published, say. Its catalog entry sets `judged: true`, and then a load is
accepted only when it passes every error rule of its contracts, measured here as a build
measures them. The tool reads with `typed` too, so what it reads is what was judged.

    with typed(context, entry) as con:
        con.execute(f"select day, value from {relation(context.tables[0])} order by day")

From QuantFlux's csv_file.py.
"""

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb
import pyarrow

from covenant.contracts import Table
from covenant.generate import raw_sql
from covenant.lake.accept import wanted
from covenant.lake.reading import batches, dated, schema, undated
from covenant.lake.sources import Context
from covenant.lake.store import Load, manifests
from covenant.project import Project, Reference, read_yaml
from covenant.quality import TABLE, Check, checks, relation, relations
from covenant.sqltext import exact, file_literal, literal, quote
from covenant.staging import raw_relation


@contextmanager
def typed(context: Context, entry: Load) -> Iterator[duckdb.DuckDBPyConnection]:
    """A database in memory with each table the contracts read from the load, typed, under the
    name covenant.quality.relation gives it."""
    if not context.tables:
        raise ValueError(f"no raw contract reads {context.source.id}")
    with (
        tempfile.TemporaryDirectory(prefix="covenant-typed-") as folder,
        duckdb.connect() as con,
    ):
        # As a build has it: text that names no time zone is read as UTC on every machine. Given to
        # connect(), it would have DuckDB download the extension that is already in it.
        con.execute("SET TimeZone = 'UTC'")
        con.execute("create schema raw")
        for table in context.tables:
            _load(con, context, table, entry, Path(folder))
        yield con


def _load(
    con: duckdb.DuckDBPyConnection, context: Context, table: Table, entry: Load, folder: Path
) -> None:
    want = wanted(table)
    rows = batches(con.cursor(), context.lake, context.source, [entry], want, folder)
    con.register("sent", pyarrow.Table.from_batches(rows, schema(want)))
    con.execute(f"create table {raw_relation(table)} as from sent")
    con.unregister("sent")
    read = raw_sql(table).replace(f"{{{{ source('raw', '{table.id}') }}}}", raw_relation(table))
    con.execute(f"create schema if not exists {quote(table.schema)}")
    con.execute(f"create table {relation(table)} as {read}")


def broken_rules(context: Context, entry: Load) -> list[str]:
    """The error rules of its contracts that a load breaks. Names only: a log may be public."""
    tables = {table.id: table for table in context.tables}
    known = relations(tables)
    asked = [
        (table, check)
        for table in context.tables
        for check in checks(table, tables, promises=True)
        if check.severity == "error"
    ]
    with typed(context, entry) as con:
        con.execute(
            "create table raw.pinned_files as select $1 as source, 1 as files",
            [context.source.id],
        )
        _references(con, context.tables[0].project)
        # A rule reads what is here by now, and nothing else: no guard has judged it yet.
        con.execute("SET enable_external_access = false")
        return [
            f"{table.id}.{check.name}"
            for table, check in asked
            if _outcome(con, check, {**known, TABLE: relation(table)}) != "pass"
        ]


def _outcome(con: duckdb.DuckDBPyConnection, check: Check, known: dict[str, str]) -> str:
    try:
        row = con.execute(check.sql(known)).fetchone()
    except duckdb.Error as exc:
        raise ValueError(
            f"{check.table}.{check.name} cannot be asked of one load by itself: a rule of a judged "
            f"source reads its own tables and the project's seeds ({type(exc).__name__})"
        ) from None
    return check.judged(None if row is None or row[0] is None else exact(row[0]))


def _references(con: duckdb.DuckDBPyConnection, project: Project) -> None:
    """The project's reference seeds, such as a calendar, which its rules may read."""
    folders = (read_yaml(project.dbt_dir / "dbt_project.yml") or {}).get("seed-paths", ["seeds"])
    for ref in project.config.references.values():
        named = f"{ref.model}.csv"
        found = sorted(f for folder in folders for f in (project.dbt_dir / folder).rglob(named))
        if found:
            name = f"{quote(ref.schema_)}.{quote(ref.model)}"
            con.execute(f"create schema if not exists {quote(ref.schema_)}")
            con.execute(f"create table {name} as {_seed_sql(ref, found[0])}")


def _seed_sql(ref: Reference, path: Path) -> str:
    types = ", ".join(f"{literal(name)}: {literal(kind)}" for name, kind in ref.columns.items())
    return f"from read_csv({file_literal(path)}, header=true, types={{{types}}})"


def _last(context: Context, entry: Load) -> list[Any]:
    """The last value of each day or moment in a table's key."""
    with typed(context, entry) as con:
        return [
            con.execute(f"select max({quote(column.name)}) from {relation(t)}").fetchall()[0][0]
            for t in context.tables
            for column in dated(t)
        ]


def judge(context: Context, entry: Load, accept_drop: bool = False) -> None:
    """Refuse a load that breaks its contracts, or ends before the one held: a publisher, or a
    cache in front of it, sent an old copy, and it would take a newer reading back."""
    if broken := broken_rules(context, entry):
        raise ValueError(f"it breaks its contract: {', '.join(broken)}")
    if not any(dated(table) for table in context.tables):
        raise ValueError(undated(context.source.id))
    held = [
        e
        for e in manifests(context.lake, context.source.id)
        if e.period == entry.period and e.retrieved_at < entry.retrieved_at
    ]
    if accept_drop or not held:
        return
    new, old = _last(context, entry), _last(context, held[-1])
    if any(ends < ended for ends, ended in zip(new, old, strict=True)):
        raise ValueError(
            f"{context.source.id} ends before the accepted copy does. If that is right, take it "
            "with --reparse and --accept-drop WHY"
        )
