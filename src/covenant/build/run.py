"""Build the warehouse from the lake (`covenant build`).

A build pins the newest file of each period of every source a contract reads, with the
contracts, the dbt project, the code and engine versions. The build id is the hash of that pin
(manifest.py), so the same inputs always give the same id, and a build that already passed is
checked against the digest it recorded and reused, not rebuilt, unless --rebuild asks.

`dbt build` then runs every model and every contract test against the pinned files only, and the
gate (release.judge) reads dbt's run record: every model must have built and every test passed or
warned. A build that passes writes builds/<id>/manifest.json with the pin, the quality results
and a digest of every table, and a diff against the build LATEST names (diff.json). A build that
fails writes builds/<id>/failure.json with what was pinned and what failed, and LATEST stays
where it was, so a reader never sees a warehouse whose tests did not pass.

LATEST moves only through release.serve, which logs every move in builds/serving_log.jsonl. A
build is held until the owner serves it with --accept-shrink --reason when more than
build.shrink_limit of the rows a served table already had are gone, or changed with no contract
to explain it (rows.py). A build that was rolled back is held too: only --rollback serves it
again. One build runs at a time.

From QuantFlux's build.py; its parts name the repositories they came from.
"""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from covenant.build import manifest as build_manifest
from covenant.build import release, rows
from covenant.build.manifest import BuildManifestError
from covenant.build.manifest import sha256_file as file_sha256
from covenant.contracts import Table, Tables, load_tables, raw_sources
from covenant.generate import generate, sync
from covenant.lake import store
from covenant.lake.store import Load
from covenant.products import load_products
from covenant.project import Project
from covenant.quality import (
    QualityResult,
    built,
    expected_tests,
    failures,
    measure,
    read_run_results,
    results,
)
from covenant.versions import git

PINNED_ID = r"build-[0-9a-f]{64}"
# A build made before its id was the hash of its pin is named by its time and a random suffix.
# It is still read, compared and served again.
BUILD_ID = rf"^([0-9]{{8}}T[0-9]{{6}}Z-[0-9a-f]{{12}}|{PINNED_ID})$"

# How many new files a refusal names; a first build of a long history has hundreds.
NEW_FILES_SHOWN = 5


class BuildFailed(RuntimeError):
    pass


class BuildHeld(RuntimeError):
    """The build passed its tests, but LATEST was not moved to it."""

    def __init__(self, build_id: str, message: str) -> None:
        super().__init__(message)
        self.build_id = build_id


class BuildManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    build_id: str = Field(pattern=BUILD_ID)
    built_at: AwareDatetime
    # Table to the version of its contract.
    contracts: dict[str, str]
    inputs: dict[str, list[Load]]
    warehouse_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    quality: tuple[QualityResult, ...] = ()
    # Absent from builds made before the id was the hash of the pin.
    pinned: dict[str, Any] | None = None
    outputs: dict[str, Any] | None = None

    def quality_for(self, contract_ids: set[str]) -> list[QualityResult]:
        """The rules of these tables that did not pass in this build."""
        return [r for r in self.quality if r.contract in contract_ids and r.status != "pass"]


def served_tables(tables: Tables) -> dict[str, Table]:
    """Each served table by its name in the warehouse."""
    return {f"{t.schema}.{t.model_name}": t for t in built(tables) if t.is_served}


def _checked(project: Project) -> Tables:
    """The project's tables, once it is one this build can pin and its files are up to date."""
    if project.config.raw.read != "text" or project.config.catalog is None:
        raise BuildFailed(
            "covenant build pins the files covenant ingest brought in, which needs a catalog and "
            "raw.read: text. A project that loads its own files runs dbt itself, then "
            "`covenant gate` on the run"
        )
    tables = load_tables(project)
    load_products(project, tables)
    if drift := sync(project, tables, generate(project, tables), write=False):
        raise BuildFailed(
            "Generated models differ from the contracts; run covenant generate: " + ", ".join(drift)
        )
    return tables


def pin_inputs(project: Project, tables: Tables, lake: Path) -> dict[str, list[Load]]:
    """The newest file of each period of each source a contract reads."""
    return {source: store.newest_per_period(lake, source) for source in raw_sources(tables)}


def dbt_command(project: Project, *args: str) -> list[str]:
    run = "import sys; from dbt.cli.main import cli; sys.exit(cli())"
    folder = str(project.dbt_dir)
    return [sys.executable, "-c", run, *args, "--project-dir", folder, "--profiles-dir", folder]


def dbt_environment(project: Project, lake: Path) -> dict[str, str]:
    """What profiles.yml and the dbt plugin read."""
    return {
        **os.environ,
        "COVENANT_PROJECT": str(project.root),
        "COVENANT_LAKE": str(lake),
        "COVENANT_MEMORY_LIMIT": project.config.build.memory_limit,
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }


def _run_dbt(project: Project, directory: Path, lake: Path, build_id: str) -> int:
    env = dbt_environment(project, lake) | {
        "COVENANT_WAREHOUSE": str(directory / "warehouse.duckdb"),
        "COVENANT_BUILD_PIN": str(directory / "pin.json"),
        f"DBT_ENV_CUSTOM_ENV_{build_manifest.BUILD_ID_ENV}": build_id,
    }
    command = dbt_command(project, "--quiet", "build")
    command += ["--target-path", str(directory / "dbt"), "--log-path", str(directory / "logs")]
    command += ["--no-partial-parse", "--no-use-colors"]
    # dbt runs in its own process, so DuckDB has closed and checkpointed the warehouse before
    # it is hashed.
    done = subprocess.run(command, env=env, check=False, cwd=project.root)  # noqa: S603 - our own
    return done.returncode


def _write_json(path: Path, document: Any) -> None:
    path.write_text(json.dumps(document, indent=2))


@dataclass(frozen=True)
class _Inputs:
    project: Project
    tables: Tables
    lake: Path
    pinned: dict[str, Any]
    inputs: dict[str, list[Load]]
    built_at: datetime


def _new_files(given: _Inputs, served: str | None) -> list[str]:
    """The files the served build did not read, each with the command that sets it aside."""
    held = read_manifest(given.lake, served).inputs if served else {}
    known = {load.dataset_version for loads in held.values() for load in loads}
    new = [
        (source, load)
        for source, loads in given.inputs.items()
        for load in loads
        if load.dataset_version not in known
    ]
    lines = [
        f"New: {source} {load.period}. If it is a bad file: "
        f"covenant ingest {source} --reject {load.dataset_version} --reason WHY"
        for source, load in new[:NEW_FILES_SHOWN]
    ]
    more = len(new) - len(lines)
    return [*lines, f"New: {more} more file(s)"] if more else lines


def _run(directory: Path, given: _Inputs) -> BuildManifest:
    """Run dbt in `directory` and judge it. A pass writes manifest.json; a
    failure writes failure.json and raises BuildFailed."""
    tables, pinned = given.tables, given.pinned
    build_id = build_manifest.build_id_of(pinned)
    if directory.exists():  # what an earlier run that failed left behind
        shutil.rmtree(directory)
    directory.mkdir(parents=True)
    _write_json(directory / "pin.json", {"build_id": build_id, **pinned})
    status = _run_dbt(given.project, directory, given.lake, build_id)
    verdict = release.judge(directory / "dbt", expected_tests(tables), build_id)
    if status != 0 and verdict.passed:
        verdict.incomplete.append(f"dbt exited with status {status}")
    warehouse = directory / "warehouse.duckdb"
    statuses = read_run_results(directory / "dbt" / "run_results.json")
    quality = results(tables, statuses, measure(warehouse, tables))
    quality_json = [r.model_dump(mode="json") for r in quality]
    _write_json(directory / "quality.json", quality_json)
    if not verdict.passed:
        record = {
            "build_id": build_id,
            "failed_at": given.built_at.isoformat(),
            "pinned": pinned,
            "verdict": verdict.record(),
            "quality": quality_json,
        }
        why = [*failures(quality, tables, warehouse), f"dbt: {verdict.reason()}"]
        _write_json(directory / "failure.json", {**record, "why": why})
        served = release.latest_id(directory.parent)
        raise BuildFailed(
            "\n  ".join(
                [
                    f"{f'{served} is still served' if served else 'nothing is served yet'}.",
                    *why,
                    *_new_files(given, served),
                    f"Record: {directory / 'failure.json'}",
                ]
            )
        )
    manifest = BuildManifest(
        build_id=build_id,
        built_at=given.built_at,
        contracts={t.id: t.version for t in tables.values()},
        inputs=given.inputs,
        warehouse_sha256=file_sha256(warehouse),
        quality=tuple(quality),
        pinned=pinned,
        outputs=build_manifest.output_digest(
            warehouse, build_id=build_id, memory_limit=given.project.config.build.memory_limit
        ),
    )
    warehouse.chmod(0o444)
    (directory / "manifest.json").write_text(
        manifest.model_dump_json(indent=2, exclude_defaults=True)
    )
    return manifest


def _reuse(lake: Path, build_id: str) -> BuildManifest:
    """A build that already passed, once its warehouse is still the file it
    recorded and still gives the digest it recorded."""
    manifest = read_manifest(lake, build_id)
    warehouse = lake / "builds" / build_id / "warehouse.duckdb"
    found = build_manifest.output_digest(warehouse, build_id=build_id)
    if (
        manifest.outputs is None
        or found["sha256"] != manifest.outputs["sha256"]
        or file_sha256(warehouse) != manifest.warehouse_sha256
    ):
        raise BuildFailed(
            f"{build_id} already passed, but its warehouse no longer gives the "
            "digest its manifest recorded, so it was changed after it was built; "
            "nothing was served"
        )
    return manifest


def _rebuild(kept: BuildManifest, given: _Inputs) -> BuildManifest:
    """Build a passed build's inputs again, beside it, and compare the digests. The kept build
    is never rewritten."""
    scratch = given.lake / "builds" / f"{kept.build_id}.rebuild"
    again = _run(scratch, given)
    if again.outputs != kept.outputs:
        raise BuildFailed(
            f"the same inputs gave another result: {kept.build_id} was rebuilt "
            f"in {scratch} and its tables differ from the ones first built; "
            "nothing was served. Compare the two with their manifests"
        )
    (scratch / "warehouse.duckdb").chmod(0o644)
    shutil.rmtree(scratch)
    return kept


def _promote(
    project: Project, tables: Tables, lake: Path, manifest: BuildManifest, accept_shrink: str | None
) -> None:
    """Serve a build that passed, unless a served table shrank and nobody accepted it."""
    builds = lake / "builds"
    current = release.latest_id(builds)
    if current == manifest.build_id:
        return
    if current is None:
        release.serve(builds, manifest.build_id, reason="the first build that passed")
        return
    undone = release.rolled_back(builds, manifest.build_id)
    if undone:
        why = f"it was rolled back: {undone}"
        release.hold(builds, manifest.build_id, why)
        raise BuildHeld(
            manifest.build_id,
            f"LATEST stays on {current}: this gives {manifest.build_id} again, and "
            f"{why}. Set the bad file aside with covenant ingest --reject, or "
            "serve this build after all with covenant rollback",
        )
    changes = build_diff(project, tables, lake, current, manifest.build_id)
    _write_json(builds / manifest.build_id / "diff.json", changes)
    limit = project.config.build.shrink_limit
    lost = "; ".join(release.shrunk(changes, limit, served_tables(tables)))
    if lost and accept_shrink is None:
        release.hold(builds, manifest.build_id, lost)
        raise BuildHeld(
            manifest.build_id,
            f"{manifest.build_id} passed its tests, but LATEST stays on {current}: "
            f"{lost}. The limit is {limit:.0%} of a table's rows. "
            "If that is right, run covenant build --accept-shrink --reason WHY",
        )
    if lost:
        reason = f"{accept_shrink} [{lost}]"
        release.serve(builds, manifest.build_id, action="accept_shrink", reason=reason)
    else:
        release.serve(builds, manifest.build_id, reason="passed its tests")


@contextmanager
def _one_at_a_time(lake: Path) -> Iterator[None]:
    """Hold builds/.lock: two builds would write one folder, or move LATEST by turns."""
    builds = lake / "builds"
    builds.mkdir(parents=True, exist_ok=True)
    with (builds / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BuildFailed("another build of this lake is running") from None
        yield


def build(
    project: Project,
    lake: Path | None = None,
    now: datetime | None = None,
    *,
    rebuild: bool = False,
    accept_shrink: str | None = None,
) -> BuildManifest:
    """Build (or reuse) the warehouse for the lake's current inputs and serve it.

    `rebuild` builds inputs that already passed again and checks the result is the same.
    `accept_shrink` is the owner's reason to serve a build in which a served table lost more rows
    than the shrink guard allows.
    """
    lake, tables = lake or project.lake(), _checked(project)
    inputs = pin_inputs(project, tables, lake)
    code = build_manifest.code_state(
        project.checkout or project.root, git=git, adapters=project.config.adapters
    )
    if code["commit"] is None:
        print("No git commit found here, so the build records none", file=sys.stderr)
    pinned = build_manifest.pin(project, inputs, code=code)
    build_id = build_manifest.build_id_of(pinned)
    directory = lake / "builds" / build_id
    given = _Inputs(
        project, tables, lake, pinned, inputs, (now or datetime.now(UTC)).astimezone(UTC)
    )
    with _one_at_a_time(lake):
        try:
            if not (directory / "manifest.json").is_file():
                manifest = _run(directory, given)
            elif rebuild:
                manifest = _rebuild(read_manifest(lake, build_id), given)
            else:
                manifest = _reuse(lake, build_id)
        except BuildManifestError as exc:
            raise BuildFailed(str(exc)) from exc
        _promote(project, tables, lake, manifest, accept_shrink)
    return manifest


def read_manifest(lake: Path, build_id: str) -> BuildManifest:
    """The manifest of a build that passed, checked against its own id."""
    if not re.fullmatch(BUILD_ID, build_id):
        raise ValueError(f"{build_id!r} is not a build id")
    path = lake / "builds" / build_id / "manifest.json"
    if not path.is_file():
        raise ValueError(f"no build {build_id} that passed its tests")
    manifest = BuildManifest.model_validate_json(path.read_bytes())
    if manifest.build_id != build_id:
        raise ValueError(f"the manifest in builds/{build_id} names another build")
    if re.fullmatch(PINNED_ID, build_id) and (
        manifest.pinned is None or build_manifest.build_id_of(manifest.pinned) != build_id
    ):
        raise ValueError(
            f"{build_id} is not the hash of what its manifest says it read, so "
            "the manifest was changed after it was written"
        )
    return manifest


def latest_build(lake: Path) -> tuple[BuildManifest, Path] | None:
    """The build LATEST names and its warehouse file, or None before the first build."""
    build_id = release.latest_id(lake / "builds")
    if build_id is None:
        return None
    if not re.fullmatch(BUILD_ID, build_id):
        raise ValueError("builds/LATEST does not name a build")
    manifest = read_manifest(lake, build_id)
    return manifest, lake / "builds" / build_id / "warehouse.duckdb"


def rollback(lake: Path, build_id: str, reason: str) -> BuildManifest:
    """Serve an earlier build that passed, once its warehouse is the one it
    recorded."""
    builds = lake / "builds"
    manifest = read_manifest(lake, build_id)
    if release.latest_id(builds) == build_id:
        raise ValueError(f"{build_id} is already the build LATEST names")
    if file_sha256(builds / build_id / "warehouse.duckdb") != manifest.warehouse_sha256:
        raise ValueError(f"the warehouse of {build_id} differs from the one its build recorded")
    with _one_at_a_time(lake):
        release.serve(builds, build_id, action="rollback", reason=reason)
    return manifest


def _side(tables: Tables, lake: Path, build_id: str) -> dict[str, Any]:
    """One build as release.diff reads it. A build from before digests were recorded has its
    warehouse digested now."""
    manifest = read_manifest(lake, build_id)
    # A table's contract is the file it is in now, whose hash each build pinned: by its path, or
    # in a build made before covenant by the contract's id.
    pinned = (manifest.pinned or {}).get("contracts") or {}
    files = {
        t.id: (pinned.get(t.relative_path) or pinned.get(t.id) or {}).get("sha256")
        for t in tables.values()
    }
    outputs = manifest.outputs or build_manifest.output_digest(
        lake / "builds" / build_id / "warehouse.duckdb", build_id=build_id
    )
    return {
        "build_id": build_id,
        "contracts": {
            table: {"version": version, "sha256": files.get(table)}
            for table, version in manifest.contracts.items()
        },
        "inputs": {
            source: [entry.model_dump(mode="json") for entry in entries]
            for source, entries in manifest.inputs.items()
        },
        "tables": outputs["tables"],
    }


def build_diff(
    project: Project, tables: Tables, lake: Path, old: str | None = None, new: str | None = None
) -> dict[str, Any]:
    """What changed between two builds that passed: by default the build LATEST names against
    the one it replaced; given one id, that build against LATEST."""
    builds = lake / "builds"
    new = new or release.latest_id(builds)
    old = old or (release.replaced_by(builds, new) if new else None)
    if not (old and new):
        raise ValueError("need two builds to compare; name them, or serve a second build first")
    changes = release.diff(_side(tables, lake, old), _side(tables, lake, new))
    rows.add(
        changes,
        builds / old / "warehouse.duckdb",
        builds / new / "warehouse.duckdb",
        served_tables(tables),
        project.config.build.memory_limit,
    )
    return changes
