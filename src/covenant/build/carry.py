"""Rows of the build in use that a new build takes over (`incremental` in a contract).

A build is a new file, named by the hash of its inputs, and has to hold the same tables however it
came by them. So this decides, before dbt starts, which incremental tables may be carried:

    the build in use is here, passed, and never gave another result when it was built again;
    all that a row depends on beside its input is as it was in that build: the contract, the
    model's file, the macros and dbt's settings, the variables they ask for, covenant.yaml, the
    catalog, the folders under build.pinned, the hashed packages, uv.lock and the engines;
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
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from covenant.build import kept, release
from covenant.build import manifest as build_manifest
from covenant.contracts import Tables
from covenant.generate import is_generated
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
from covenant.lake.store import Load
from covenant.project import Project, read_yaml
from covenant.sqltext import literal, quote

# What of the pinned code decides a row. The commit and what is not committed do not: they move
# with every edit of any file, and those that count are hashed by themselves.
CODE = {
    "package_sha256": "covenant",
    "packages_sha256": "a package under build.packages",
    "adapters_sha256": "a package under adapters",
    "uv_lock_sha256": "uv.lock",
}
_VAR = re.compile(r"\bvar\(\s*(?:['\"](\w+)['\"])?")
IN_FULL = "covenant build --rebuild works everything out in full"


@dataclass
class Carried:
    """How one table came to be in a build."""

    source: str | None = None  # the build whose rows were taken over
    why: str = ""  # why none were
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
    if in_full:
        return {one.name: Carried(why=IN_FULL) for one in steps}
    source, why = _source(lake, build_id)
    if source is None:
        return {one.name: Carried(why=why) for one in steps}
    current, before = source
    outputs = before.outputs or {}
    return {
        one.name: Carried(why=told)
        if (
            told := _not_kept(one, outputs)
            or _other_code(one, before.pinned or {}, pinned)
            or _other_files(project, one, before.pinned or {}, pinned)
            or _other_loads(one, before.inputs, loads)
        )
        else Carried(source=current)
        for one in steps
    }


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


def _other_code(one: Incremental, before: Mapping[str, Any], now: Mapping[str, Any]) -> str:
    """What other code would work a row out now."""
    then, engines = before.get("engines") or {}, now["engines"]
    for name in sorted({*then, *engines}):
        if then.get(name) != engines.get(name):
            return f"{name} was {then.get(name)} and is {engines.get(name)}"
    old, new = before.get("code") or {}, now["code"]
    for part, name in CODE.items():
        if part not in old or old[part] != new[part]:
            return f"{name} changed"
    if one.table.is_python and new["uv_lock_sha256"] is None:
        return "there is no uv.lock, so nothing says which packages its Python runs with"
    return ""


def _folders(project: Project) -> dict[str, list[str]]:
    """The folders of the dbt project by what dbt finds there."""
    given = read_yaml(project.dbt_dir / "dbt_project.yml") or {}
    usual = {"model": "models", "seed": "seeds", "test": "tests", "analysis": "analyses"}
    usual["snapshot"] = "snapshots"
    found = {}
    for kind, folder in usual.items():
        named = given.get(f"{kind}-paths") or [folder]
        folders = [named] if isinstance(named, str) else named
        found[kind] = [f"{project.config.dbt}/{name}".removeprefix("./") for name in folders]
    return found


def _decides(
    project: Project, one: Incremental, folders: Mapping[str, list[str]], file: str
) -> bool:
    """Whether a file that a build is made from can change how a row of this table is worked out,
    and not only what its input holds."""
    path = Path(file)

    def lies_in(kind: str) -> bool:
        return any(path.is_relative_to(folder) for folder in folders[kind])

    if path.suffix == ".md":
        return False
    if lies_in("model"):
        if path.stem in {one.name, *(f"{one.name}{part}" for part in (PENDING, LOADS))}:
            return True
        # A schema file by hand may set anything of any model; one of covenant's is of its own.
        return path.suffix not in (".sql", ".py") and not _is_ours(project, file)
    if lies_in("test"):
        return "generic" in path.parts  # where dbt looks for macros too
    return not any(map(lies_in, ("seed", "analysis", "snapshot")))


def _is_ours(project: Project, file: str) -> bool:
    path = project.root / file
    return path.is_file() and is_generated(path)


def _other_files(
    project: Project, one: Incremental, before: Mapping[str, Any], now: Mapping[str, Any]
) -> str:
    """The contract, a file or a variable that this table is made with and that is another now."""
    contracts = [one.table.relative_path]
    if one.history and one.from_files:
        contracts.append(one.history.source.relative_path)  # how the files are read
    for name in contracts:
        if (before.get("contracts") or {}).get(name) != now["contracts"].get(name):
            return f"{name} changed"
    folders = _folders(project)
    old, new = before.get("files") or {}, now["files"]
    decide = [f for f in sorted({*old, *new}) if _decides(project, one, folders, f)]
    for name in decide:
        if old.get(name) != new.get(name):
            return f"{name} changed"
    texts = [
        (project.root / name).read_text(encoding="utf-8", errors="replace")
        for name in decide
        if Path(name).suffix in build_manifest.DBT_TEXT and (project.root / name).is_file()
    ]
    return _other_variables("\n".join(texts), before, now)


def _other_variables(text: str, before: Mapping[str, Any], now: Mapping[str, Any]) -> str:
    was, is_now = before.get("environment") or {}, now["environment"]
    for name in sorted({*build_manifest.DBT_ENV_VAR.findall(text)} - build_manifest.OWN_ENV):
        if name not in was or was[name] != is_now.get(name):
            return f"the environment variable {name} is another"
    given = [
        {
            **(side.get("staged") or {}).get("vars", {}),
            **(side.get("staged") or {}).get("paths", {}),
        }
        for side in (before, now)
    ]
    asked = {*_VAR.findall(text)}
    if "" in asked:  # a name that is worked out: any may be meant
        asked = {*given[0], *given[1]}
    for name in sorted(asked):
        if given[0].get(name) != given[1].get(name):
            return f"the dbt variable {name} is another"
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
        con.execute("SET TimeZone = 'UTC'")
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
                rows = f"read_parquet({literal(str(file))})"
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
    """Those of them that a contract keeps on the machine that built them."""
    held = [one for one in every(tables) if one.table.custom("keepNoCopy") is not None]
    return [name for one in held for name in one.kept]


def judged(
    found: Found, tables: Tables, directory: Path, target: Path, reported: Collection[str]
) -> list[str]:
    """What is wrong with the incremental tables of a finished run, and into `found` how many rows
    of each were kept and worked out."""
    steps = every(tables)
    if not steps:
        return []
    problems = _read_by_others(steps, target, reported)
    with duckdb.connect(str(directory / kept.WAREHOUSE), read_only=True) as con:
        con.execute("SET TimeZone = 'UTC'")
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


def _read_by_others(
    steps: Iterable[Incremental], target: Path, reported: Collection[str]
) -> list[str]:
    """The nodes that read what one build alone holds, by dbt's own record. A table made from it
    would be another one where nothing was carried."""
    record = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    nodes = record.get("nodes") or {}
    own = {one.name: {f"{one.name}{part}" for part in ("", CHANGES, LOADS)} for one in steps}
    found = []
    for node in nodes.values():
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
