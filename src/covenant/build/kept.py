"""The served tables of each build that was in use, or that waits for the owner to serve it, kept
where other machines find them.

A scheduled job on a hosted runner starts with an empty lake, so it has no build to hold a new one
against, nor one to go back to. A dataset with `served: true` under `remote:` keeps what that
takes, and no more:

    builds/LATEST                          the build in use
    builds/serving_log.jsonl               which builds were served and taken back
    builds/runs.jsonl                      every run, whether it passed or not
    builds/<id>/manifest.json              what it read, and the digest of every table
    builds/<id>/dbt/manifest.json          how each table was made, for what explains other values
    builds/<id>/not_kept.json              the tables it lacks here, since a contract said so later
    builds/<id>/queries/<name>.json        what an app asks with (ask.py)
    served/<schema>/<table>/build_date=<day>/build=<id>/data.parquet
                                           each served table
    incremental/<schema>/<table>/build_date=<day>/build=<id>/data.parquet
                                           of the build in use, each other table that a build there
                                           goes on from (carry.py)

So a reader who is pointed at a table's folder there gets that table, of every build, of a day's or
of one, as DuckDB, Spark and Athena expect it. The day is the one in UTC on which the build was
made, as an id doesn't tell which came first. In a lake each build is one folder instead, which is
put in its place and taken away whole: both are builds/<id>/<root>/<schema.table>.parquet here.
`names_there` and `name_here` say the one name of a file by the other.

`covenant push` writes the tables out of the warehouse and sends them. `covenant pull` brings them
to a lake that has no LATEST, and only once every table that the build served is there with the
digest that the manifest gives; it then puts them into builds/<id>/served.duckdb, which is what a
later build is compared with. Which tables those are the build itself wrote down: the contracts
may have changed since. A lake that has a LATEST keeps its own. `covenant pull --build` brings an
earlier build beside it, to go back to.

A table whose contract says `keepNoCopy` never leaves the machine that built it, so what a person
asks to be deleted is not kept in the copy of every week. Its digest and its number of rows are.
Where the contract says so only after the build, the next push leaves the table out from then on,
and so does a pull. What the dataset holds of it by then stays there until its owner deletes it.

Covenant 0.4.0 kept one served.duckdb for each build. A pull reads that too, and the next push
writes what is in use then as one file for each table.

One Parquet file for each table is how coffee-data-tracker keeps its releases and how
health-data-registry publishes its own, so the files serve their readers too. Comparing with them
is from coffee-data-tracker's quality.stage_previous_release.
"""

import json
import re
import shutil
import sys
import tempfile
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from covenant.ask import FOLDER
from covenant.build import manifest as build_manifest
from covenant.build import release
from covenant.lake.store import atomic_write
from covenant.sqltext import file_literal, literal, quote

WAREHOUSE = "warehouse.duckdb"
# What a pull made of the files below, on this machine alone.
SERVED = "served.duckdb"
TABLES = "served"
# Tables that a build goes on from. Nobody is served one, and a pull does without.
INCREMENTAL = "incremental"
LATEST = f"builds/{release.LATEST}"
LOG = f"builds/{release.SERVING_LOG}"
RUNS = f"builds/{release.RUNS}"
PARTS = ("manifest.json", "dbt/manifest.json")
NOT_KEPT = "not_kept.json"
# The folders of a dataset that hold tables, and nothing else.
ROOTS = (TABLES, INCREMENTAL)
# A table's name is the contract's. One that would lead out of its folder is none.
_ROOT, _BUILD = rf"(?P<root>{'|'.join(ROOTS)})", r"(?P<build>[\w-]+)"
_SCHEMA, _TABLE = r"(?P<schema>[^/.]+)", r"(?P<table>[^/.][^/]*)"
_DAY = r"(?P<day>\d{4}-\d\d-\d\d)"
_THERE = re.compile(
    rf"{_ROOT}/{_SCHEMA}/{_TABLE}/build_date={_DAY}/build={_BUILD}/data[.]parquet", re.ASCII
)
_HERE = re.compile(rf"builds/{_BUILD}/{_ROOT}/{_SCHEMA}[.]{_TABLE}[.]parquet", re.ASCII)
_NAMED = re.compile(rf"{_SCHEMA}[.]{_TABLE}")
_NAME = re.compile(
    rf"builds/(?:{release.LATEST}|(?P<build>[\w-]+)/"
    rf"(?:{'|'.join(map(re.escape, (*PARTS, NOT_KEPT)))}|{FOLDER}/[^/]+[.]json))"
)


class NotKept(ValueError):
    """The dataset keeps no copy of a build."""


class NotHere(OSError):
    """This machine could not make a build's file, which says nothing of the copy."""


def names_there(lake: Path, files: Iterable[str]) -> list[str]:
    """The names in a dataset of these files of a lake."""
    days: dict[str, str] = {}
    names = []
    for file in files:
        if (found := _HERE.fullmatch(file)) is None:
            names.append(file)
            continue
        build_id = found["build"]
        if build_id not in days:
            days[build_id] = _day(lake / "builds" / build_id)
        names.append(_there(found, days[build_id]))
    return names


def _there(found: re.Match[str], day: str) -> str:
    return (
        f"{found['root']}/{found['schema']}/{found['table']}/build_date={day}/"
        f"build={found['build']}/data.parquet"
    )


def _day(directory: Path) -> str:
    """The day in UTC on which a build was made."""
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    return datetime.fromisoformat(manifest["built_at"]).astimezone(UTC).date().isoformat()


def as_kept(files: Iterable[str], there: Iterable[str]) -> set[str]:
    """These names, with the day that the dataset has for a build it keeps already. The same inputs
    built again on another machine and another day are the same build."""
    days = {found["build"]: found["day"] for f in there if (found := _THERE.fullmatch(f))}
    return {
        _there(found, days[found["build"]])
        if (found := _THERE.fullmatch(file)) and found["build"] in days
        else file
        for file in files
    }


def name_here(file: str) -> str:
    """The name in the lake of a file of a dataset."""
    found = _THERE.fullmatch(file)
    if found is None:
        return file
    return f"builds/{found['build']}/{found['root']}/{found['schema']}.{found['table']}.parquet"


def is_name(file: str) -> bool:
    """Whether a file of a dataset is LATEST or one kept of a build."""
    return (_NAME.fullmatch(file) or _THERE.fullmatch(file)) is not None


def build_of(file: str) -> str | None:
    """The build that a file of a dataset is kept of."""
    found = _NAME.fullmatch(file) or _THERE.fullmatch(file)
    return found["build"] if found else None


def strangers(files: Iterable[str]) -> list[str]:
    """What lies among the tables of a dataset and is none of them."""
    return sorted(f for f in files if f.split("/")[0] in ROOTS and not is_name(f))


def of_builds(files: Iterable[str]) -> set[str]:
    """Those files of a dataset that are kept of a build, now or by covenant 0.4.0."""
    return {file for file in files if is_name(file) or file.endswith(f"/{SERVED}")}


def is_older_copy(there: Collection[str], build_id: str) -> bool:
    """Whether a build is kept as covenant 0.4.0 did it: in one file, and none for each table."""
    apart = any(f.startswith(f"{TABLES}/") and build_of(f) == build_id for f in there)
    return f"builds/{build_id}/{SERVED}" in there and not apart


def _file(table: str) -> str:
    """The file of a table. Its name is the contract's, so it holds no separator of a path."""
    return f"{TABLES}/{table}.parquet"


def _outputs(directory: Path) -> dict[str, Any]:
    """What a build gave, by its manifest. The manifest may come from a dataset, and the names in it
    become those of files here, so each has to be a table's."""
    outputs = json.loads((directory / "manifest.json").read_text(encoding="utf-8")).get("outputs")
    for name in _copied(outputs or {}):
        if not _NAMED.fullmatch(name):
            raise ValueError(f"manifest.json of {directory.name} names {name!r}, which is no table")
    return outputs or {}


def _copied(outputs: Mapping[str, Any]) -> set[str]:
    """The tables that a build has a copy of, or could have."""
    return {*outputs.get("served", ()), *outputs.get("incremental", ())}


def not_kept(directory: Path) -> set[str]:
    """The tables that a contract said `keepNoCopy` of once the build was made."""
    path = directory / NOT_KEPT
    if not path.is_file():
        return set()
    named = {*json.loads(path.read_text(encoding="utf-8"))}
    if others := sorted(named - _copied(_outputs(directory))):
        raise ValueError(
            f"{NOT_KEPT} of {directory.name} names {others[0]!r}, which is no table that it served"
        )
    return named


def leave_out(directory: Path, never: Collection[str]) -> None:
    """Keep no copy of these tables of a build any more, and write down that it lacks them: its
    manifest, which is never changed, says that it served them."""
    if not never or not (directory / "manifest.json").is_file():
        return
    outputs, before = _outputs(directory), not_kept(directory)
    if more := (_copied(outputs) & {*never}) - {*outputs.get("no_copy", ())} - before:
        atomic_write(directory / NOT_KEPT, json.dumps(sorted(before | more)))
    for table in before | more:
        for part in (TABLES, INCREMENTAL):
            (directory / part / f"{table}.parquet").unlink(missing_ok=True)


def take_back(directory: Path) -> None:
    """Do away with what was written out of a build's warehouse to be sent. Else every later push
    would send it too, beside the build that was made in its place."""
    if (directory / WAREHOUSE).is_file():
        for part in (TABLES, INCREMENTAL):
            shutil.rmtree(directory / part, ignore_errors=True)


def holding(there: Iterable[str], never: Collection[str]) -> list[str]:
    """The files of a dataset that hold one of these tables, or may, as the one file that covenant
    0.4.0 kept of all of them."""
    return sorted(
        file
        for file in of_builds(there)
        if never
        and (
            file.endswith(f"/{SERVED}")
            or ((t := _THERE.fullmatch(file)) and f"{t['schema']}.{t['table']}" in never)
        )
    )


def names(directory: Path) -> list[str]:
    """The files that a dataset keeps of a build, beside LATEST and the logs, once its manifest is
    here."""
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    asked = [f"{FOLDER}/{name}.json" for name in (manifest.get("outputs") or {}).get(FOLDER, ())]
    parts = [*PARTS, *asked, *map(_file, sorted(served(directory)))]
    return names_there(directory.parents[1], [f"builds/{directory.name}/{part}" for part in parts])


def _incremental(directory: Path) -> dict[str, Any]:
    """The digest of each incremental table of a build that is not kept as a served one."""
    outputs = _outputs(directory)
    apart = {*outputs.get("served", ()), *outputs.get("no_copy", ()), *not_kept(directory)}
    return {n: outputs["tables"][n] for n in outputs.get("incremental", ()) if n not in apart}


def incremental_names(directory: Path) -> list[str]:
    """The files of a build's incremental tables in a dataset, which may lack them."""
    tables = sorted(_incremental(directory))
    named = [f"builds/{directory.name}/{INCREMENTAL}/{table}.parquet" for table in tables]
    return names_there(directory.parents[1], named)


def incremental_file(directory: Path, table: str) -> Path | None:
    """The copy of an incremental table that came with a build, whichever way it is kept."""
    paths = (directory / part / f"{table}.parquet" for part in (INCREMENTAL, TABLES))
    return next((path for path in paths if path.is_file()), None)


def write_incremental(directory: Path, memory_limit: str) -> None:
    """Write out what a build on another machine goes on from. That is no promise to anyone, so what
    can't be kept is said, and is worked out in full there."""
    import duckdb

    target, tables = directory / INCREMENTAL, _incremental(directory)
    if target.is_dir() or not tables or only_served(directory):
        return
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        made = Path(folder) / INCREMENTAL
        made.mkdir()
        with duckdb.connect() as con:
            con.execute("SET TimeZone = 'UTC'")
            con.execute(f"SET memory_limit = '{memory_limit}'")
            con.execute(f"ATTACH {literal(str(directory / WAREHOUSE))} AS build (READ_ONLY)")
            for name, recorded in sorted(tables.items()):
                schema, table = map(quote, name.split(".", 1))
                file = made / f"{name}.parquet"
                con.execute(
                    f"COPY (FROM build.{schema}.{table}) TO {literal(str(file))} "
                    "(FORMAT parquet, COMPRESSION zstd)"
                )
                copied = f"FROM read_parquet({file_literal(file)})"
                con.execute(f"CREATE OR REPLACE VIEW copied AS {copied}")
                made_of = build_manifest.table_digest(con, "main", "copied")
                if made_of["sha256"] != recorded["sha256"]:
                    file.unlink()
                    print(
                        f"{name} of {directory.name} holds a type that Parquet has not, so no copy "
                        "was kept, and a machine that starts empty works it out in full",
                        file=sys.stderr,
                    )
                else:
                    file.chmod(0o444)
        made.replace(target)


def held(file: Path) -> set[str]:
    """The tables and views in a DuckDB file."""
    import duckdb

    with duckdb.connect(str(file), read_only=True) as con:
        found = con.execute(
            "SELECT schema_name || '.' || table_name FROM duckdb_tables() WHERE NOT internal "
            "UNION ALL "
            "SELECT schema_name || '.' || view_name FROM duckdb_views() WHERE NOT internal"
        ).fetchall()
    return {name for (name,) in found}


def tables_file(directory: Path) -> Path:
    """The file a build's served tables are read from: its warehouse, or the copy kept of them."""
    warehouse, copied = directory / WAREHOUSE, directory / SERVED
    return copied if copied.is_file() and not warehouse.is_file() else warehouse


def is_here(directory: Path) -> bool:
    """Whether a build that passed can be read here. One whose tables are gone, as a pull that was
    killed used to leave it, counts as absent."""
    return (directory / "manifest.json").is_file() and tables_file(directory).is_file()


def only_served(directory: Path) -> bool:
    """Whether a build is here without its warehouse, as a pull brings it."""
    return tables_file(directory).name == SERVED


def served(directory: Path) -> dict[str, Any]:
    """The digest of each table that is kept of a build, as its manifest gives it."""
    outputs = _outputs(directory)
    if "served" not in outputs:
        raise ValueError(
            f"{directory.name} was made by an older covenant, which did not write down the tables "
            "it served, so no copy of it can be kept. Build again first"
        )
    without = {*outputs.get("no_copy", ()), *not_kept(directory)}
    return {name: outputs["tables"][name] for name in outputs["served"] if name not in without}


def never_copied(directory: Path) -> set[str]:
    """The tables of a build, one that failed too, that its contracts say `keepNoCopy` of, or did
    by the time it was copied."""
    for name, part in (("manifest.json", "outputs"), ("failure.json", "")):
        if (path := directory / name).is_file():
            said = json.loads(path.read_text(encoding="utf-8"))
            then = ((said.get(part) if part else said) or {}).get("no_copy", ())
            return {*then, *not_kept(directory)}
    return set()


def _differing(recorded: Mapping[str, Any], file: Path, limit: str) -> list[str]:
    """The kept tables that `file` lacks, or holds with other rows than the manifest says."""
    found = build_manifest.digests(file, among=recorded, memory_limit=limit)
    return sorted(
        name
        for name, table in recorded.items()
        if name not in found or found[name]["sha256"] != table["sha256"]
    )


def put_together(
    directory: Path, tables: Collection[str], target: Path, limit: str, older: Path | None = None
) -> None:
    """Make one DuckDB file of the Parquet files of a build, or of the tables in the one file that
    an `older` covenant kept of it."""
    import duckdb

    with duckdb.connect(str(target)) as con:
        con.execute("SET TimeZone = 'UTC'")
        con.execute(f"SET memory_limit = '{limit}'")
        if older:
            con.execute(f"ATTACH {literal(str(older))} AS older (READ_ONLY)")
            # A view may stand in it, whose SQL came with the dataset.
            con.execute("SET enable_external_access = false")
        for table in sorted(tables):
            schema, name = map(quote, table.split(".", 1))
            con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            path = file_literal(directory / _file(table))
            rows = f"older.{schema}.{name}" if older else f"read_parquet({path})"
            con.execute(f"CREATE TABLE {schema}.{name} AS FROM {rows}")
        # Closing would do it as well, but says nothing where it fails: the rows are then in a file
        # beside this one, which stays behind when this one is moved.
        con.execute("CHECKPOINT")


def write(directory: Path, memory_limit: str) -> None:
    """Write the served tables of a build out of its warehouse, unless that was done. Where covenant
    0.4.0 pulled it, they come out of the one file that it kept of them. They are read back before
    they count: a type that Parquet has not would come back as another."""
    import duckdb

    if (directory / TABLES).is_dir():
        return
    try:
        _write(directory, served(directory), memory_limit)
    except duckdb.Error as exc:
        raise ValueError(
            f"{tables_file(directory)} can't be read ({type(exc).__name__}), so no copy of "
            f"{directory.name} was kept. Move {directory} elsewhere and build again"
        ) from None


def _write(directory: Path, tables: Mapping[str, Any], memory_limit: str) -> None:
    import duckdb

    with tempfile.TemporaryDirectory(dir=directory) as folder:
        made = Path(folder) / TABLES
        made.mkdir()
        with duckdb.connect(str(tables_file(directory)), read_only=True) as con:
            con.execute("SET TimeZone = 'UTC'")
            con.execute(f"SET memory_limit = '{memory_limit}'")
            for table in sorted(tables):
                schema, name = map(quote, table.split(".", 1))
                con.execute(
                    f"COPY (FROM {schema}.{name}) TO {literal(str(Path(folder) / _file(table)))} "
                    "(FORMAT parquet, COMPRESSION zstd)"
                )
        whole = Path(folder) / SERVED
        put_together(Path(folder), tables, whole, memory_limit)
        if other := _differing(tables, whole, memory_limit):
            raise ValueError(
                f"{', '.join(other)} of {directory.name} read otherwise than when it was built, so "
                "no copy was kept. A served view is run anew each time it is read, and even a sum "
                "of DOUBLE can then end in another digit: build it as a table (materialized: table "
                "on its layer in covenant.yaml). A column of a type that Parquet has not, such as "
                "HUGEINT, comes back as another too: give it one of the contract's types"
            )
        for path in made.iterdir():
            path.chmod(0o444)
        made.replace(directory / TABLES)


def _refuse_no_database(file: Path) -> None:
    """Of a DuckDB file that is none, DuckDB says the same as of a disk that is full."""
    import duckdb

    file.open("rb").close()  # which tells what this machine may not read
    try:
        held(file)
    except duckdb.IOException:
        raise build_manifest.BuildManifestError(f"{file} is no DuckDB file") from None


def take(directory: Path, memory_limit: str) -> None:
    """Make the file that later builds are compared with from what a pull brought, and refuse it
    where a table is not the one that the build's manifest digested. What covenant 0.4.0 kept is
    such a file already, but may hold a table that is not copied any more. DuckDB tells a damaged
    Parquet file by other errors than a full disk, a lack of memory or a refused write."""
    import duckdb

    ours = (duckdb.IOException, duckdb.OutOfMemoryException, duckdb.FatalException)
    made = directory / f".{SERVED}"
    older = directory / SERVED if (directory / SERVED).is_file() else None
    other, why = ["?"], ""
    try:
        json.loads((directory / "dbt/manifest.json").read_text(encoding="utf-8"))["nodes"]
        recorded = served(directory)
        if older:
            _refuse_no_database(older)
        put_together(directory, recorded, made, memory_limit, older)
        # Read under the name that it keeps, so that nothing beside it helps.
        made = made.replace(directory / SERVED)
        other = _differing(recorded, made, memory_limit)
        why = f"holds other rows of {', '.join(other)} than its manifest says"
    except (duckdb.Error, build_manifest.BuildManifestError, KeyError, TypeError) as exc:
        if isinstance(cause := exc.__cause__ or exc, ours):
            raise NotHere(
                f"{directory.name} could not be put together on this machine "
                f"({type(cause).__name__}). Look for room on its disk, for memory and for the "
                "right to write to the lake; the next try starts anew"
            ) from None
        why = f"can't be read ({type(exc).__name__})"
    except json.JSONDecodeError:
        why = "has a manifest that is cut short"
    if other:
        made.unlink(missing_ok=True)
        raise ValueError(f"the copy of {directory.name} {why}, so it is damaged and was not taken")
    made.chmod(0o444)


def check(directory: Path, memory_limit: str) -> None:
    """Refuse to go back to a copy that is not what was pulled any more."""
    if other := _differing(served(directory), directory / SERVED, memory_limit):
        raise ValueError(
            f"the copy of {directory.name} holds other rows of {', '.join(other)} than its "
            f"manifest says. Delete {directory}, then covenant pull --build {directory.name}"
        )
