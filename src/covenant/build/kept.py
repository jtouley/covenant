"""The served tables of the build in use, kept where a machine without earlier builds finds them.

A scheduled job on a hosted runner starts with an empty lake, so it has no build to hold a new one
against. A dataset with `served: true` under `remote:` keeps what that takes, and no more:

    builds/LATEST                   the build in use
    builds/serving_log.jsonl        which builds were served and taken back
    builds/<id>/manifest.json       what it read, and the digest of every table
    builds/<id>/dbt/manifest.json   how each table was made, for what explains other values
    builds/<id>/served.duckdb       the served tables, each view written out as a table

`covenant push` writes served.duckdb from the warehouse and sends them. `covenant pull` brings
them to a lake that has no LATEST, and only once every table that the build served is there with
the digest that the manifest gives. Which those are the build itself wrote down: the contracts may
have changed since. A lake that has a LATEST keeps its own.

From coffee-data-tracker's quality.stage_previous_release, which gives each build local copies of
the release customers read, to compare it with.
"""

import json
import re
import tempfile
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from covenant.build import manifest as build_manifest
from covenant.build import release
from covenant.sqltext import literal, quote

WAREHOUSE = "warehouse.duckdb"
SERVED = "served.duckdb"
LATEST = f"builds/{release.LATEST}"
LOG = f"builds/{release.SERVING_LOG}"
PARTS = ("manifest.json", "dbt/manifest.json", SERVED)
_NAME = re.compile(rf"builds/(?:{release.LATEST}|[\w-]+/(?:{'|'.join(map(re.escape, PARTS))}))")


def names(build_id: str) -> list[str]:
    """The files that are kept of a build, beside LATEST and the log."""
    return [f"builds/{build_id}/{part}" for part in PARTS]


def is_name(file: str) -> bool:
    """Whether a file is LATEST or one kept of a build."""
    return _NAME.fullmatch(file) is not None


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
    warehouse, served = directory / WAREHOUSE, directory / SERVED
    return served if served.is_file() and not warehouse.is_file() else warehouse


def only_served(directory: Path) -> bool:
    """Whether a build is here without its warehouse, as a pull brings it."""
    return tables_file(directory).name == SERVED


def served(directory: Path, otherwise: Collection[str]) -> dict[str, Any]:
    """The digest of each table that a build served, as its manifest gives it. Covenant before
    0.4.0 did not write down which those are: they are then the ones named `otherwise`."""
    outputs = json.loads((directory / "manifest.json").read_text(encoding="utf-8")).get("outputs")
    if not outputs:
        raise ValueError(f"{directory.name} kept no digest of its tables, so build again first")
    return {name: outputs["tables"][name] for name in outputs.get("served", otherwise)}


def in_copy(directory: Path) -> dict[str, Any]:
    """The digest of each table that a build served, where its copy of them is all there is."""
    return served(directory, held(directory / SERVED))


def _differing(recorded: Mapping[str, Any], file: Path, limit: str) -> list[str]:
    """The served tables that `file` lacks, or holds with other rows than the manifest says."""
    found = build_manifest.digests(file, among=recorded, memory_limit=limit)
    return sorted(
        name
        for name, table in recorded.items()
        if name not in found or found[name]["sha256"] != table["sha256"]
    )


def write(directory: Path, today: Collection[str], memory_limit: str) -> None:
    """Copy the served tables of a build out of its warehouse, unless that was done. `today` are
    those that the contracts serve now, for a build that did not write down its own."""
    import duckdb

    target = directory / SERVED
    if target.is_file():
        return
    tables = served(directory, today)
    with tempfile.TemporaryDirectory(dir=directory) as folder:
        made = Path(folder) / SERVED
        with duckdb.connect(str(made)) as con:
            con.execute("SET TimeZone = 'UTC'")
            con.execute(f"SET memory_limit = '{memory_limit}'")
            con.execute(f"ATTACH {literal(str(directory / WAREHOUSE))} AS built (READ_ONLY)")
            for table in sorted(tables):
                schema, name = map(quote, table.split(".", 1))
                con.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
                con.execute(f"CREATE TABLE {schema}.{name} AS FROM built.{schema}.{name}")
        if other := _differing(tables, made, memory_limit):
            raise ValueError(
                f"{', '.join(other)} of {directory.name} read otherwise than when it was built, so "
                "no copy was kept. A served view is run anew each time it is read, and even a sum "
                "of DOUBLE can then end in another digit: build it as a table (materialized: table "
                "on its layer in covenant.yaml)"
            )
        made.chmod(0o444)
        made.replace(target)


def check(directory: Path, memory_limit: str) -> None:
    """Refuse a copy whose tables are not the ones that the build's manifest digested."""
    import duckdb

    try:
        json.loads((directory / "dbt/manifest.json").read_text(encoding="utf-8"))["nodes"]
        recorded = in_copy(directory)
        other = _differing(recorded, directory / SERVED, memory_limit)
        why = f"holds other rows of {', '.join(other)} than its manifest says"
        if lacking := sorted(recorded.keys() - held(directory / SERVED)):
            why = f"lacks {', '.join(lacking)}"
    except (duckdb.Error, build_manifest.BuildManifestError, KeyError, TypeError) as exc:
        other, why = ["?"], f"can't be read ({type(exc).__name__})"
    except json.JSONDecodeError:
        other, why = ["?"], "has a manifest that is cut short"
    if other:
        raise ValueError(f"the copy of {directory.name} {why}, so it is damaged and was not taken")
