"""Rows of the build in use that a new build takes over (`incremental` in a contract).

A build is a new file, named by the hash of its inputs, and has to hold the same tables however it
came by them. So this decides, before dbt starts, which incremental tables may be carried:

    the build in use is here, passed, and never gave another result when it was built again;
    all that decides a row beside its input is as it was in that build, whose manifest names it
    (decided.py),
    and a private source that reached it then (reach.py) still does;
    for a history of ingested files, every load it was made from is still read, and each new one
    is later than those of its period;
    the copy has the digest that the build's manifest gives.

Anything else has the table worked out in full, and the reason is printed and kept in
manifest.json. The rows go into an empty table with the contract's columns, which dbt finds and
adds to. An empty one is what a build in full starts from, so both take the same path. What the
input says, dbt finds out (macros/incremental.sql).

When dbt is done, `judged` holds each row to the input it says it was made from, and counts them.
"""

import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from covenant.build import kept, release
from covenant.build import manifest as build_manifest
from covenant.build.decided import ENVIRONMENT, VARIABLE, Deciding
from covenant.contracts import Tables
from covenant.incremental import (
    BEFORE,
    CHANGES,
    KNOWN,
    KNOWN_LOADS,
    LOADS,
    PENDING,
    Incremental,
    every,
)
from covenant.incremental_files import once_run
from covenant.lake.store import Load
from covenant.project import Project
from covenant.sqltext import IN_UTC, file_literal, literal, quote

IN_FULL = "covenant build --rebuild works everything out in full"


@dataclass
class Carried:
    """How one table came to be in a build."""

    source: str | None = None  # the build whose rows were taken over
    why: str = ""  # why none were
    decided_by: dict[str, str | None] = field(default_factory=dict)  # beside its input
    rows: int = 0  # how many were copied, before those whose input is another were taken out
    counts: dict[str, int] = field(default_factory=dict)

    def record(self) -> dict[str, Any]:
        return {"from": self.source, **self.counts, **({"why": self.why} if self.why else {})}


Found = dict[str, Carried]  # by the name of the model


# ------------------------------------------------------------- what may be carried


def plan(
    project: Project,
    tables: Tables,
    lake: Path,
    pinned: Mapping[str, Any],
    loads: Mapping[str, Sequence[Load]],
    build_id: str,
    *,
    in_full: bool = False,
) -> Found:
    """The build each incremental table is carried from, or why it is not."""
    steps = every(tables)
    if not steps:
        return {}
    from covenant import reach  # which reads modules that call this one

    deciding, hides = Deciding(project, pinned), reach.hiding(tables)
    found = {
        one.name: Carried(decided_by=deciding.of(one) | _shown(hides(one.name))) for one in steps
    }
    source, why = (None, IN_FULL) if in_full else _source(lake, build_id)
    for one in steps:
        carried = found[one.name]
        if source is None:
            carried.why = why
            continue
        current, before = source
        carried.why = (
            _not_kept(one, before.outputs or {})
            or _other(before.decided_by.get(one.name), carried.decided_by, pinned["engines"])
            or _no_lock(one, pinned)
            or _other_loads(one, before.inputs, loads)
        )
        carried.source = None if carried.why else current
    return found


def _shown(hidden: bool) -> dict[str, str]:
    """A table whose values are not shown says so, so that its rows are worked out anew once they
    are: a history keeps the rows of what was above it before."""
    return {"a private source above it": "yes"} if hidden else {}


def _source(lake: Path, build_id: str) -> tuple[tuple[str, Any] | None, str]:
    """The build in use with its manifest, or why nothing is taken from it."""
    from covenant.build.run import read_manifest  # which calls this module

    builds = lake / "builds"
    current = release.latest_id(builds)
    if current is None:
        return None, "no build is in use yet"
    for name in (current, build_id):
        if why := release.differed(builds, name):
            return None, f"{name}: {why}"
    try:
        return (current, read_manifest(lake, current)), ""
    except ValueError as exc:
        return None, f"the build in use can't be read: {exc}"


def _not_kept(one: Incremental, outputs: Mapping[str, Any]) -> str:
    if {*one.kept} & {*outputs.get("no_copy", ())} or one.table.custom("keepNoCopy") is not None:
        return "its contract says keepNoCopy, so no copy of it is made"
    if not {*one.kept} <= {*outputs.get("incremental", ())}:
        return "it was not incremental in the build in use"
    return ""


def _no_lock(one: Incremental, pinned: Mapping[str, Any]) -> str:
    if one.table.is_python and pinned["code"]["uv_lock_sha256"] is None:
        return "there is no uv.lock, so nothing says which packages its Python runs with"
    return ""


def _other(
    then: Mapping[str, str | None] | None,
    now: Mapping[str, str | None],
    engines: Collection[str],
) -> str:
    """The first thing that decides a row and is another now."""
    if then is None:
        return "the build in use does not say what decided its rows"
    for name in [n for n in now if n in then and now[n] != then[n]]:
        if name in engines:
            return f"{name} was {then[name]} and is {now[name]}"
        return (
            f"{name} is another" if name.startswith((VARIABLE, ENVIRONMENT)) else f"{name} changed"
        )
    if new := [name for name in now if name not in then]:
        return f"{new[0]} is new"
    if gone := [name for name in then if name not in now]:
        return f"{gone[0]} is gone"
    return ""


def _other_loads(
    one: Incremental, before: Mapping[str, Sequence[Load]], now: Mapping[str, Sequence[Load]]
) -> str:
    """Whether the files that a history was made from still are what they were, and the new ones
    come after them."""
    if one.history is None or not one.from_files:
        return ""
    source = str(one.history.source.custom("catalogSource"))
    then, loads = list(before.get(source, ())), list(now.get(source, ()))
    here = {load.dataset_version: load for load in loads}
    newest: dict[str, str] = {}
    for load in then:
        if here.get(load.dataset_version) != load:
            return f"{source} {load.dataset_version}, which it was made from, is set aside or gone"
        newest[load.period] = max(newest.get(load.period, ""), load.dataset_version[:20])
    known = {load.dataset_version for load in then}
    for load in loads:
        late = load.dataset_version[:20] <= newest.get(load.period, "")
        if load.dataset_version not in known and late:
            return f"{source} {load.dataset_version} came after a later load of {load.period}"
    if len({load.dataset_version[:20] for load in loads}) < len(loads):
        return f"two loads of {source} were fetched at the same moment"
    return ""


# ------------------------------------------------------------------ the copy


def lay(
    found: Found,
    tables: Tables,
    lake: Path,
    directory: Path,
    memory_limit: str,
) -> None:
    """Make the warehouse of a new build: each incremental table, empty but for what is carried."""
    steps = every(tables)
    if not steps:
        return
    known: dict[str, list[str]] = {}
    with duckdb.connect(str(directory / kept.WAREHOUSE)) as con:
        con.execute(IN_UTC)
        con.execute(f"SET memory_limit = '{memory_limit}'")
        for one in steps:
            carried = found[one.name]
            _empty(con, one)
            if carried.source is None:
                continue
            carried.why = _copied(con, one, lake / "builds" / carried.source, carried)
            if carried.why:
                carried.source = None
                _empty(con, one)
            elif one.history and one.from_files:
                known[one.name] = _versions(lake, carried.source, one)
    (directory / KNOWN_LOADS).write_text(json.dumps(known), encoding="utf-8")


def names(found: Found) -> str:
    """What the macros read in COVENANT_CARRIED."""
    return ",".join(sorted(name for name, carried in found.items() if carried.source))


def _versions(lake: Path, build_id: str, one: Incremental) -> list[str]:
    from covenant.build.run import read_manifest  # which calls this module

    assert one.history is not None  # noqa: S101 - the caller looked
    source = str(one.history.source.custom("catalogSource"))
    return [load.dataset_version for load in read_manifest(lake, build_id).inputs.get(source, [])]


def _relation(name: str) -> str:
    schema, table = name.split(".", 1)
    return f"{quote(schema)}.{quote(table)}"


def _empty(con: duckdb.DuckDBPyConnection, one: Incremental) -> None:
    """The table as its contract has it."""
    columns = ", ".join(
        f"{quote(c.name)} {c.type}"
        + (" NOT NULL" if c.never_empty and one.table.constraints else "")
        for c in one.table.columns
    )
    con.execute(f"CREATE SCHEMA IF NOT EXISTS {quote(one.table.schema)}")
    con.execute(f"CREATE OR REPLACE TABLE {_relation(one.beside(''))} ({columns})")
    con.execute(f"DROP TABLE IF EXISTS {_relation(one.beside(KNOWN))}")


def _copied(con: duckdb.DuckDBPyConnection, one: Incremental, build: Path, carried: Carried) -> str:
    """Copy the table out of a build, with the loads it was made from, or say why not."""
    recorded = json.loads((build / "manifest.json").read_text(encoding="utf-8"))["outputs"][
        "tables"
    ]
    into = {one.beside(""): one.beside(""), one.beside(LOADS): one.beside(KNOWN)}
    whole = (build / kept.WAREHOUSE).is_file()
    try:
        if whole:
            con.execute(f"ATTACH {literal(str(build / kept.WAREHOUSE))} AS before (READ_ONLY)")
        for name in one.kept:
            if whole:
                rows = f"before.{_relation(name)}"
            elif (file := kept.incremental_file(build, name)) is not None:
                rows = f"read_parquet({file_literal(file)})"
            else:
                return f"no copy of {name} came with {build.name}"
            target = _relation(into[name])
            if name == one.beside(""):
                con.execute(f"INSERT INTO {target} BY NAME FROM {rows}")
            else:
                con.execute(f"CREATE TABLE {target} AS FROM {rows}")
            digest = build_manifest.table_digest(con, *into[name].split(".", 1))
            if digest["sha256"] != recorded[name]["sha256"]:
                return f"the copy of {name} is not what {build.name} says that it built"
            if name == one.beside(""):
                carried.rows = digest["rows"]
    except (duckdb.Error, KeyError) as exc:
        return f"the copy of it in {build.name} can't be read ({type(exc).__name__})"
    finally:
        if whole:
            con.execute("DETACH DATABASE IF EXISTS before")
    return ""


# --------------------------------------------------------- once dbt has run


def hidden(tables: Tables) -> list[str]:
    """The tables that say what this build carried, and so are none of what it gives."""
    return [name for one in every(tables) for name in one.hidden]


def kept_tables(tables: Tables) -> list[str]:
    return sorted(name for one in every(tables) for name in one.kept)


def never_copied(tables: Tables) -> list[str]:
    """The incremental tables that a contract keeps on the machine that built them, each with what
    stands beside it: the rows to be worked out and those of a build before are its rows too."""
    held = [one for one in every(tables) if one.table.custom("keepNoCopy") is not None]
    return [name for one in held for name in one.everywhere]


def judged(
    found: Found, tables: Tables, directory: Path, target: Path, reported: Collection[str]
) -> list[str]:
    """What is wrong with the incremental tables of a finished run, and into `found` how many rows
    of each were kept and worked out."""
    steps = every(tables)
    if not steps:
        return []
    nodes = _models(target)
    problems = _read_by_others(steps, nodes, reported)
    for one in steps:
        own = next((node for node in nodes if node.get("name") == one.name), {})
        problems += [f"{one.name} {what}" for what in once_run(one, own, directory.name)]
    with duckdb.connect(str(directory / kept.WAREHOUSE), read_only=True) as con:
        con.execute(IN_UTC)
        for one in steps:
            carried = found[one.name]
            total, made, foreign = _counted(con, one)
            stayed = total - made
            taken_out = 0
            if carried.source and one.history is None:
                (taken_out,) = _one(con, f"SELECT count(*) FROM {_relation(one.beside(BEFORE))}")
            if one.history is None and foreign != carried.rows - taken_out:
                problems.append(
                    f"{one.name} holds rows whose {one.fingerprint} or key is not that of the "
                    f"input they are made from. Its model gives {', '.join(one.own_key)} and "
                    f"{one.fingerprint} back as ref('{one.name}{PENDING}') has them"
                )
            carried.counts = {"kept": stayed, "worked_out": made}
            if carried.source and one.history and _read_again(con, one):
                carried.source = None
                carried.why = "a load that it was made from is gone or changed, or one came late"
    return problems


def _one(con: duckdb.DuckDBPyConnection, sql: str) -> tuple[Any, ...]:
    return con.execute(sql).fetchall()[0]


def _read_again(con: duckdb.DuckDBPyConnection, one: Incremental) -> bool:
    """Whether dbt found the loads of a history not to be what they were, and so read them all."""
    known, loads, pending = (_relation(one.beside(part)) for part in (KNOWN, LOADS, PENDING))
    columns = ", ".join(map(quote, [*one.scope, "_load"]))
    (again,) = _one(
        con,
        f"SELECT count(*) FROM (SELECT {columns} FROM {known} EXCEPT "
        f"(SELECT {columns} FROM {loads} EXCEPT SELECT {columns} FROM {pending}))",
    )
    return bool(again)


def _counted(con: duckdb.DuckDBPyConnection, one: Incremental) -> tuple[int, int, int]:
    """How many rows a table has, how many of them this build worked out, and how many are not made
    from the input it had to work out."""
    table, pending = _relation(one.beside("")), _relation(one.beside(PENDING))
    if one.history:
        scope = [] if one.from_files else one.scope

        def dated(column: str) -> str:
            same = [f"p.{quote(c)} IS NOT DISTINCT FROM t.{quote(c)}" for c in scope]
            on = " AND ".join([*same, f"p._load = t.{column}"])
            return f"EXISTS (SELECT 1 FROM {pending} p WHERE {on})"

        made = f"{dated('valid_from')} OR {dated('valid_to')}"
        total, new = _one(con, f"SELECT count(*), count(*) FILTER (WHERE {made}) FROM {table} t")
        return total, new, 0
    key = " AND ".join(f"p.{quote(c)} IS NOT DISTINCT FROM t.{quote(c)}" for c in one.own_key)
    mark = quote(str(one.fingerprint))
    total, new = _one(
        con,
        f"SELECT count(*), count(*) FILTER (WHERE EXISTS (SELECT 1 FROM {pending} p "
        f"WHERE {key} AND p.{mark} = t.{mark})) FROM {table} t",
    )
    return total, new, total - new


def _tests_a_key(node: Mapping[str, Any]) -> bool:
    """Whether it finds a key that is there twice, which covenant asks of each table it writes."""
    return (node.get("test_metadata") or {}).get("name") == "unique_key"


def _models(target: Path) -> list[Mapping[str, Any]]:
    """What dbt wrote down of each model and test, but for the tests of a key."""
    record = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    return [node for node in (record.get("nodes") or {}).values() if not _tests_a_key(node)]


def _read_by_others(
    steps: Iterable[Incremental], nodes: Iterable[Mapping[str, Any]], reported: Collection[str]
) -> list[str]:
    """The nodes that read what one build alone holds, by dbt's own record. A table made from it
    would be another one where nothing was carried."""
    own = {one.name: {f"{one.name}{part}" for part in ("", CHANGES, LOADS)} for one in steps}
    found = []
    for node in nodes:
        read = [
            str(uid).rpartition(".")[2] for uid in (node.get("depends_on") or {}).get("nodes") or []
        ]
        name = str(node.get("name"))
        reports = f"{node.get('schema')}.{node.get('alias') or name}" in reported
        for one in steps:
            if f"{one.name}{PENDING}" in read and name not in own[one.name]:
                found.append(f"{name} reads {one.name}{PENDING}, which is for {one.name} alone")
            if f"{one.name}{CHANGES}" in read and not reports:
                found.append(
                    f"{name} reads {one.name}{CHANGES}, which says what this build changed, so the "
                    "same inputs could give it other rows. Only what the tag of "
                    "build.report_only is on may read it"
                )
    return found


def describe(found: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """A line for each incremental table of a build, as its manifest has it."""
    return [
        f"{name}: {said.get('kept', 0):,} rows kept from {said['from']}, "
        f"{said.get('worked_out', 0):,} worked out"
        if said.get("from")
        else f"{name}: worked out in full, {said.get('worked_out', 0):,} rows ({said.get('why')})"
        for name, said in found.items()
    ]
