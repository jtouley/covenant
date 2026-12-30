"""Take in a release that a repository made before it used covenant, so that it can be compared
with and gone back to like any other.

The repository gives its tables as Parquet files, by the names that its contracts give them now.
They are copied, digested and logged once; nothing is said of what they were built from, since
nothing here can check it. A test that `build.servable_if` asks for is given as it ended then, and
left out it counts as one that never ran.

The release that is in use now stays so, whatever its tests said: covenant serves nothing by taking
it in. A push refuses only a build that was served here without a test, so it is sent too.
"""

import json
import shutil
import tempfile
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from covenant import parquet
from covenant.build import kept, release
from covenant.build import manifest as build_manifest
from covenant.build.manifest import sha256_file
from covenant.build.run import (
    FORMAT,
    BuildManifest,
    _expected,
    never_copied,
    one_at_a_time,
    served_tables,
)
from covenant.contracts import load_tables
from covenant.lake.store import atomic_write
from covenant.project import Project


def _cut_short(directory: Path) -> bool:
    """Whether a folder is what an earlier call made. One that was stopped before it had logged
    the release, or had it served, is done again."""
    path = directory / "manifest.json"
    if not path.is_file():
        return False
    return "adopted" in (json.loads(path.read_text(encoding="utf-8")).get("notes") or {})


def _refuse_a_second(builds: Path) -> None:
    """One build is in use at a time, also where LATEST is lost and only the log names it."""
    if current := release.latest_id(builds):
        raise ValueError(f"{current} is in use here already")
    if lost := release.lost(builds):
        raise ValueError(lost)


def adopt(
    project: Project,
    build_id: str,
    *,
    built_at: datetime,
    tables: Mapping[str, Path],
    reason: str,
    servable: Mapping[str, str] | None = None,
    dbt_manifest: Path | None = None,
    in_use: bool = False,
    lake: Path | None = None,
) -> BuildManifest:
    """Take in one release. Give them oldest first, and before covenant serves a build of its own:
    the log then has them in their order. `in_use` says that it is the one that is served now, so
    the first build here is compared with it. `dbt_manifest` is dbt's, where it was kept."""
    lake, contracts = lake or project.lake(), load_tables(project)
    builds, limit = lake / "builds", project.config.build.memory_limit
    if unknown := sorted(tables.keys() - served_tables(contracts).keys()):
        raise ValueError(f"no contract serves {', '.join(unknown)}")
    parquet.check_whole({path: name for name, path in tables.items()})
    with one_at_a_time(lake):
        directory, log = builds / build_id, release.serving_log(builds)
        known = any(e["action"] == "adopt" and e["build_id"] == build_id for e in log)
        if in_use:
            _refuse_a_second(builds)
        if directory.exists():
            if not _cut_short(directory) or (known and not in_use):
                raise ValueError(f"{directory} is there already")
            shutil.rmtree(directory)
        with tempfile.TemporaryDirectory(dir=builds, prefix=".adopt-") as folder:
            made = Path(folder) / build_id
            (made / kept.TABLES).mkdir(parents=True)
            for name, path in tables.items():
                shutil.copy(path, made / kept.TABLES / f"{name}.parquet")
            (made / "dbt").mkdir()
            text = dbt_manifest.read_text(encoding="utf-8") if dbt_manifest else '{"nodes": {}}'
            atomic_write(made / "dbt/manifest.json", text)
            kept.put_together(made, tables, made / kept.SERVED, limit)
            outputs = build_manifest.output_digest(
                made / kept.SERVED,
                build_id=build_id,
                memory_limit=limit,
                expected=_expected(contracts),
            )
            manifest = BuildManifest(
                format=FORMAT,
                build_id=build_id,
                built_at=built_at,
                contracts={},
                inputs={},
                warehouse_sha256=sha256_file(made / kept.SERVED),
                outputs=outputs | {"served": sorted(tables)} | never_copied(contracts, tables),
                servable=dict(servable or {}),
                notes={"adopted": reason},
            )
            text = manifest.model_dump_json(indent=2, exclude_defaults=True)
            atomic_write(made / "manifest.json", text)
            made.rename(directory)
        if not known:
            release.adopt(builds, build_id, reason)
        if in_use:
            release.serve(builds, build_id, reason=f"in use before covenant: {reason}")
    return manifest
