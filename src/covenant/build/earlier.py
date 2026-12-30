"""The build in use as an input of the next one: what `source: {served: <table>}` reads (served.py).

It decides rows, so the build id holds its id and the digest of each table read from it, and dbt
reads files that are written out of it before dbt starts. Two things follow:

- **The same build is kept.** Once a build is in use, the next run of the same files, contracts and
  code would compare it with itself. So where nothing else differs from the build in use, the pin
  is the one that build has, and so is its id.
- **A second build of the same inputs reads the earlier build that the first one read.** Where that
  one is not here, covenant says that the build can't be repeated.

From coffee-data-tracker's build.previous_release, which took a copy that was gone for no release.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import duckdb

from covenant import served
from covenant.build import kept, release
from covenant.build.manifest import BuildManifestError, digests, hash_of
from covenant.contracts import Table, Tables
from covenant.parquet import kept_whole
from covenant.sqltext import IN_UTC, literal, quote

if TYPE_CHECKING:
    from covenant.build.run import BuildManifest

FOLDER = "served_now"  # in the folder of a build while dbt runs
FIRST, THERE, MISSING, GONE = "first build", "there", "missing", "gone"


def _manifest(lake: Path, build_id: str) -> "BuildManifest | None":
    from covenant.build.run import read_manifest  # which calls this module

    try:
        return read_manifest(lake, build_id)
    except ValueError:
        return None


def pin(tables: Tables, lake: Path, pinned: Mapping[str, Any]) -> dict[str, Any]:
    """What the build id holds of the build in use, or nothing where no contract reads it. `pinned`
    is everything else that it holds."""
    if not (read := served.compared(tables)):
        return {}
    current = release.latest_id(lake / "builds")
    if current is None:
        first = {name: {"state": FIRST} for name in read}
        return {"served": {"build": None, "built_at": None, "tables": first}}
    manifest = _manifest(lake, current)
    if manifest and manifest.pinned:
        before = dict(manifest.pinned)
        compared = before.pop("served", None)
        if compared and hash_of(before) == hash_of(pinned):
            return {"served": compared}
    found = {name: _found(table, lake, current, manifest) for name, table in read.items()}
    for name, one in found.items():
        if one["state"] == GONE and not served.may_be_gone(tables, name):
            raise BuildManifestError(
                f"{name} is compared with what {current} served, and no copy of it is here, so "
                f"every row would look new. Where a dataset keeps one: covenant pull --build "
                f"{current}. To build without it, say why in the contract: source: "
                f"{{served: {name}, mayBeGone: <why>}}"
            )
    at = manifest.built_at.isoformat() if manifest else None
    return {"served": {"build": current, "built_at": at, "tables": found}}


def _found(
    table: Table, lake: Path, build_id: str, manifest: "BuildManifest | None"
) -> dict[str, Any]:
    directory = lake / "builds" / build_id
    if manifest is None or not kept.is_here(directory):
        return {"state": GONE}
    name, outputs = _name(table), manifest.outputs or {}
    if name not in outputs.get("served", ()):
        return {"state": MISSING}
    if name not in kept.served(directory):
        return {"state": GONE}
    return {"state": THERE, "sha256": outputs["tables"][name]["sha256"]}


def _name(table: Table) -> str:
    return f"{table.schema}.{table.model_name}"


def unrepeatable(lake: Path, pinned: Mapping[str, Any]) -> str:
    """Why a build with this pin can't be made here, or nothing."""
    compared = pinned.get("served") or {}
    build_id = str(compared.get("build"))
    if not any(one["state"] == THERE for one in compared.get("tables", {}).values()):
        return ""
    if _manifest(lake, build_id) and kept.is_here(lake / "builds" / build_id):
        return ""
    return (
        f"it was compared with {build_id}, which is not here, so it can't be repeated. Where a "
        f"dataset keeps that one: covenant pull --build {build_id}"
    )


# ------------------------------------------------------- the files that dbt reads


def lay(tables: Tables, lake: Path, pinned: Mapping[str, Any], folder: Path, limit: str) -> None:
    """Write what each contract reads of the earlier build that the pin names, with the columns that
    the table has now, and a file that says what was found."""
    read, compared = served.compared(tables), pinned.get("served")
    if not read or compared is None:
        return
    if why := unrepeatable(lake, pinned):
        raise BuildManifestError(why[:1].upper() + why[1:])
    folder.mkdir()
    build_id = compared["build"]
    manifest = _manifest(lake, build_id) if build_id else None
    states: list[tuple[str, str, str | None, str]] = []
    with duckdb.connect() as con:
        con.execute(IN_UTC)
        con.execute(f"SET memory_limit = '{limit}'")
        there = {n: read[n] for n, one in compared["tables"].items() if one["state"] == THERE}
        if there:
            file = kept.tables_file(lake / "builds" / build_id)
            _same(file, there, compared["tables"], build_id, limit)
            con.execute(f"ATTACH {literal(str(file))} AS earlier (READ_ONLY)")
        for name, table in read.items():
            state = compared["tables"][name]["state"]
            held = _columns(manifest, table) if state == THERE else None
            states += _states(name, table, state, held)
            _write(con, name, table, held, folder, build_id)
        made = f"{_text(build_id)}, cast({_text(compared['built_at'])} as timestamptz)"
        rows = [f"({', '.join(map(_text, row))}, {made})" for row in states]
        named = "item, table_name, column_name, state, build_id, built_at"
        con.execute(
            f"COPY (FROM (VALUES {', '.join(rows)}) t({named})) "
            f"TO {_file(folder, served.STATE)} (FORMAT parquet)"
        )


def _text(value: str | None) -> str:
    return "cast(null as varchar)" if value is None else literal(value)


def _file(folder: Path, model: str) -> str:
    return literal(str(folder / f"{model}.parquet"))


def _columns(manifest: "BuildManifest | None", table: Table) -> dict[str, str]:
    outputs = (manifest.outputs if manifest else None) or {}
    return dict(outputs["tables"][_name(table)]["columns"])


def _same(
    file: Path, there: Mapping[str, Table], pinned: Mapping[str, Any], build_id: str, limit: str
) -> None:
    now = digests(
        file, among={_name(t) for t in there.values()}, views=[*map(_name, there.values())],
        memory_limit=limit,
    )  # fmt: skip
    for name, table in there.items():
        if now.get(_name(table), {}).get("sha256") != pinned[name]["sha256"]:
            raise BuildManifestError(
                f"{_name(table)} in {file} is not what {build_id} served, so nothing can be "
                "compared with it. Bring a copy that is, or build that one again"
            )


def _states(
    name: str, table: Table, state: str, held: Mapping[str, str] | None
) -> list[tuple[str, str, str | None, str]]:
    found: list[tuple[str, str, str | None, str]] = [(name, name, None, state)]
    for column in table.columns:
        its = state if held is None or column.name in held else MISSING
        found.append((f"{name}.{column.name}", name, column.name, its))
    return found


def _write(
    con: duckdb.DuckDBPyConnection,
    name: str,
    table: Table,
    held: Mapping[str, str] | None,
    folder: Path,
    build_id: str | None,
) -> None:
    """The rows by today's columns. A column that the earlier build lacks is empty, and no value is
    turned into another to fit."""
    if held is None:
        rows = " where false"
    else:
        if lacks := [c.name for c in table.key if c.name not in held]:
            raise BuildManifestError(
                f"{name} as {build_id} served it has no {', '.join(lacks)}, a column of its key, "
                "so its rows can't be told apart. Serve a build that has it before a contract "
                "compares with it"
            )
        relation = f"earlier.{quote(str(table.schema))}.{quote(table.model_name)}"
        rows = f" from {relation}"
        _check_types(con, name, table, held, relation, build_id)
    taken = ", ".join(
        f"cast({quote(c.name) if held and c.name in held else 'null'} as {c.type}) "
        f"as {quote(c.name)}"
        for c in table.columns
    )
    file = _file(folder, served.model(name))
    whole = kept_whole({c.name: c.kind for c in table.columns}, name)
    con.execute(
        f"COPY (select {whole} from (select {taken}{rows})) TO {file} "
        "(FORMAT parquet, COMPRESSION zstd)"
    )


def _check_types(
    con: duckdb.DuckDBPyConnection,
    name: str,
    table: Table,
    held: Mapping[str, str],
    relation: str,
    build_id: str | None,
) -> None:
    """Refuse a value of the earlier build that today's type can't hold as it is."""
    for column in table.columns:
        then = held.get(column.name)
        if then is None or then == column.type:
            continue
        own = quote(column.name)
        changed = f"try_cast(try_cast({own} as {column.type}) as {then}) is distinct from {own}"
        (count,) = con.execute(f"select count(*) from {relation} where {changed}").fetchone() or (
            0,
        )
        if count:
            raise BuildManifestError(
                f"{name}.{column.name} is a {column.type} now and was a {then} in {build_id}, and "
                f"{count:,} of its values do not fit. Give the column another name, or serve the "
                "new type first and compare from the build after"
            )
