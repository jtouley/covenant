"""Build the warehouse from the lake (`covenant build`).

A build pins the newest file of each period of every source a contract reads, with the
contracts, the dbt project, the code and engine versions. The build id is the hash of that pin
(manifest.py), so the same inputs always give the same id, and a build that already passed is
reused once its warehouse is still the file it recorded. --rebuild builds the same inputs once
more beside it, a first build too, and compares every table before anything is served.

`dbt build` then runs every model and every contract test against the pinned files only, and the
gate (release.judge) reads dbt's run record: every model must have built and every test passed or
warned. A build that passes writes builds/<id>/manifest.json with the pin, the quality results
and a digest of every table and served view, and a diff against the build LATEST names
(diff.json). A build that fails writes builds/<id>/failure.json with what was pinned and what
failed, and LATEST stays where it was, so a reader never sees a warehouse whose tests did not pass.

LATEST moves only through release.serve, which logs every move in builds/serving_log.jsonl. A
build is held until the owner serves it by its id, with --accept-shrink ID --reason WHY, when more
than build.shrink_limit of the rows a served table already had are gone, or changed with no
contract to explain it (rows.py). A build that was rolled back is held too, and so is any other
whose served tables hold the same: only a rollback to it serves it. One build runs at a time.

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

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from covenant.build import manifest as build_manifest
from covenant.build import release, rows
from covenant.build.manifest import BuildManifestError, DbtProject
from covenant.build.manifest import sha256_file as file_sha256
from covenant.contracts import Table, Tables, load_tables, raw_sources
from covenant.generate import generate, sync
from covenant.lake import store
from covenant.lake.store import Load
from covenant.products import load_products
from covenant.project import Project
from covenant.quality import (
    HELD,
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


class ManifestUnreadable(ValueError):
    """A build's manifest.json holds no whole manifest."""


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
        """The rules of these tables that did not hold in this build."""
        return [r for r in self.quality if r.contract in contract_ids and r.broken]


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
    """dbt on this project. -P keeps the folder it is started in off Python's path, where a file
    of the project's named calendar.py would stand in for Python's own."""
    run = "import sys; from dbt.cli.main import cli; sys.exit(cli())"
    folder = ["--project-dir", str(project.dbt_dir), "--profiles-dir", str(project.dbt_dir)]
    return [sys.executable, "-P", "-c", run, *args, *folder]


def dbt_environment(project: Project, lake: Path) -> dict[str, str]:
    """What profiles.yml and the dbt plugin read."""
    given = {
        "COVENANT_PROJECT": str(project.root),
        "COVENANT_LAKE": str(lake),
        "COVENANT_MEMORY_LIMIT": project.config.build.memory_limit,
        "DBT_SEND_ANONYMOUS_USAGE_STATS": "false",
    }
    if project.config_path is not None:
        given["COVENANT_CONFIG"] = str(project.config_path.resolve())
    return {**os.environ, **given}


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
    store.atomic_write(path, json.dumps(document, indent=2))


@dataclass(frozen=True)
class _Inputs:
    project: Project
    tables: Tables
    lake: Path
    pinned: dict[str, Any]
    dbt: DbtProject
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


def _pinned(project: Project, tables: Tables, lake: Path, now: datetime | None) -> _Inputs:
    """Everything a build of the lake as it is now reads, named by its hash."""
    code = build_manifest.code_state(
        project.checkout or project.root, git=git, adapters=project.config.adapters
    )
    if code["commit"] is None:
        print("No git commit found here, so the build records none", file=sys.stderr)
    inputs, dbt = pin_inputs(project, tables, lake), build_manifest.read_dbt(project)
    pinned = build_manifest.pin(project, inputs, code=code, dbt=dbt)
    at = (now or datetime.now(UTC)).astimezone(UTC)
    return _Inputs(project, tables, lake, pinned, dbt, inputs, at)


def _judged(directory: Path, given: _Inputs, build_id: str, status: int) -> release.Verdict:
    """The gate on the run in `directory`, whose dbt ended with `status`."""
    tables, target = given.tables, directory / "dbt"
    models = [t.model_name for t in built(tables)]
    verdict = release.judge(target, expected_tests(tables), build_id, models=models)
    if status != 0 and verdict.passed:
        verdict.incomplete.append(f"dbt exited with status {status}")
    if verdict.passed:
        found = build_manifest.unpinned(given.project, given.pinned, given.dbt, target)
        verdict.incomplete += found
    return verdict


def _outputs(
    warehouse: Path, given: _Inputs, build_id: str, verdict: release.Verdict
) -> dict[str, Any]:
    """The digest of what a passed run wrote. A served table that is not there holds the build:
    nothing could tell what a later one lost of it."""
    served = served_tables(given.tables)
    limit = given.project.config.build.memory_limit
    outputs = build_manifest.output_digest(
        warehouse, build_id=build_id, memory_limit=limit, views=served
    )
    if absent := sorted(served.keys() - outputs["tables"].keys()):
        verdict.incomplete.append(
            f"the warehouse holds no {', '.join(absent)}, which a contract says is served; "
            "build it as a table or a view of that name"
        )
    return outputs


def _refusal(directory: Path, given: _Inputs, verdict: release.Verdict, why: list[str]) -> str:
    served = release.latest_id(directory.parent)
    # Only a rule judges a file. A model that did not build says nothing about one.
    broken = verdict.rule_failures or verdict.rule_errors
    return "\n  ".join(
        [
            f"{f'{served} is still served' if served else 'nothing is served yet'}.",
            *why,
            *(_new_files(given, served) if broken else []),
            f"Record: {directory / 'failure.json'}",
        ]
    )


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
    verdict = _judged(directory, given, build_id, status)
    warehouse = directory / "warehouse.duckdb"
    outputs = _outputs(warehouse, given, build_id, verdict) if verdict.passed else {}
    statuses = read_run_results(directory / "dbt" / "run_results.json")
    unread = [source for source, entries in given.inputs.items() if not entries]
    quality = results(tables, statuses, measure(warehouse, tables), unread)
    if verdict.passed and (broken := [r for r in quality if r.status in HELD]):
        named = ", ".join(f"{r.contract}.{r.rule}" for r in broken)
        verdict.incomplete.append(f"dbt passed rules that the warehouse breaks: {named}")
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
        raise BuildFailed(_refusal(directory, given, verdict, why))
    manifest = BuildManifest(
        build_id=build_id,
        built_at=given.built_at,
        contracts={t.id: t.version for t in tables.values()},
        inputs=given.inputs,
        warehouse_sha256=file_sha256(warehouse),
        quality=tuple(quality),
        pinned=pinned,
        outputs=outputs,
    )
    warehouse.chmod(0o444)
    # Last and whole: its being there is what says that the build passed.
    store.atomic_write(
        directory / "manifest.json", manifest.model_dump_json(indent=2, exclude_defaults=True)
    )
    return manifest


def _kept(lake: Path, build_id: str) -> BuildManifest | None:
    """The build of these inputs that already passed, once its warehouse is still the file it
    recorded; the same file holds the same tables, so they are not read. A manifest that cannot be
    read is a run that never finished, unless LATEST names it."""
    directory = lake / "builds" / build_id
    if not (directory / "manifest.json").is_file():
        return None
    try:
        manifest = read_manifest(lake, build_id)
    except ManifestUnreadable:
        if release.latest_id(lake / "builds") == build_id:
            raise
        return None
    warehouse = directory / "warehouse.duckdb"
    if not warehouse.is_file() or file_sha256(warehouse) != manifest.warehouse_sha256:
        raise BuildFailed(
            f"{build_id} already passed, but its warehouse no longer gives the "
            "digest its manifest recorded, so it was changed after it was built; "
            f"nothing was served. Delete {directory} and build again"
        )
    return manifest


def _repeat(kept: BuildManifest, given: _Inputs) -> None:
    """Build a passed build's inputs again, beside it, and compare the digests. The kept build
    is never rewritten."""
    scratch = given.lake / "builds" / f"{kept.build_id}.rebuild"
    again = _run(scratch, given)
    if again.outputs != kept.outputs:
        sides = ((m.outputs or {}).get("tables") or {} for m in (kept, again))
        found = release.compare_tables(*sides)
        differ = [name for name, change in found.items() if not change["same"]]
        raise BuildFailed(
            f"the same inputs gave another result: {kept.build_id} was rebuilt "
            f"in {scratch}, and {', '.join(differ)} came out otherwise; nothing was served. "
            "Look there for what changes by itself: random(), the time, or an order left open"
        )
    (scratch / "warehouse.duckdb").chmod(0o644)
    shutil.rmtree(scratch)


def _alike(tables: Tables, lake: Path, manifest: BuildManifest, other_id: str) -> bool:
    """Whether another build served the same content: each table served now that both hold."""
    try:
        there = _digests(tables, lake, read_manifest(lake, other_id))
    except ValueError:  # deleted since, or on another machine
        return False
    here = _digests(tables, lake, manifest)
    shared = served_tables(tables).keys() & here.keys() & there.keys()
    return bool(shared) and all(here[n]["sha256"] == there[n]["sha256"] for n in shared)


def _promote(
    project: Project, tables: Tables, lake: Path, manifest: BuildManifest, accept_shrink: str | None
) -> None:
    """Serve a build that passed, unless a served table shrank and nobody accepted it."""
    builds, build_id = lake / "builds", manifest.build_id
    current = release.latest_id(builds)
    if current == build_id:
        return
    undone = release.rolled_back(
        builds, build_id, lambda other: _alike(tables, lake, manifest, other)
    )
    if undone:
        why = f"its tables were rolled back: {undone}"
        release.hold(builds, build_id, why)
        stays = f"LATEST stays on {current}" if current else "nothing is served"
        raise BuildHeld(
            build_id,
            f"{stays}: {build_id} passed its tests, but {why}. Set the bad file aside with "
            "covenant ingest SOURCE --reject VERSION --reason WHY, or serve this build after "
            f"all: covenant rollback {build_id} --reason WHY",
        )
    if current is None:
        release.serve(builds, build_id, reason="the first build that passed")
        return
    if not (builds / current / "manifest.json").is_file():
        gone = f"LATEST names {current}, which is gone, so nothing could be compared"
        release.hold(builds, build_id, gone)
        raise BuildHeld(
            build_id,
            f"{build_id} passed its tests, but {gone}. "
            f"To serve it as it is: covenant rollback {build_id} --reason WHY",
        )
    changes = build_diff(project, tables, lake, current, build_id)
    _write_json(builds / build_id / "diff.json", changes)
    limit = project.config.build.shrink_limit
    lost = "; ".join(release.shrunk(changes, limit, served_tables(tables)))
    if lost and accept_shrink is None:
        release.hold(builds, build_id, lost)
        command = project.config.build.command or "covenant build"
        raise BuildHeld(
            build_id,
            f"{build_id} passed its tests, but LATEST stays on {current}: "
            f"{lost}. The limit is {limit:.0%} of a table's rows. "
            f"If that is right: {command} --accept-shrink {build_id} --reason WHY",
        )
    if lost:
        reason = f"{accept_shrink} [{lost}]"
        release.serve(builds, build_id, action="accept_shrink", reason=reason)
    else:
        release.serve(builds, build_id, reason="passed its tests")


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
    accept_id: str | None = None,
) -> BuildManifest:
    """Build (or reuse) the warehouse for the lake's current inputs and serve it.

    `rebuild` builds the inputs once more and checks the result is the same.
    `accept_shrink` is the owner's reason to serve a build in which a served table lost more rows
    than the shrink guard allows. `accept_id` is the build that reason was given for, as the
    refusal named it: another build may have lost something else, so it is not made.
    """
    lake, tables = lake or project.lake(), _checked(project)
    builds = lake / "builds"
    with _one_at_a_time(lake):
        if lost := release.lost(builds):
            raise BuildFailed(lost)
        try:
            given = _pinned(project, tables, lake, now)
            build_id = build_manifest.build_id_of(given.pinned)
            if accept_id not in (None, build_id):
                raise BuildFailed(
                    f"the reason was given for {accept_id}, but the files, the contracts and the "
                    f"code as they are now give {build_id}, which may have lost something else. "
                    "Build again without accepting, to see what"
                )
            manifest = _kept(lake, build_id) or _run(builds / build_id, given)
            if rebuild:
                _repeat(manifest, given)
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
    try:
        manifest = BuildManifest.model_validate_json(path.read_bytes())
    except ValidationError:
        raise ManifestUnreadable(
            f"{path} is not a whole manifest, as a full disk leaves one, so that build cannot be "
            f"used. Delete {path.parent} and build again"
        ) from None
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


def _digests(tables: Tables, lake: Path, manifest: BuildManifest) -> dict[str, Any]:
    """The digest of each table of a build. What an older covenant recorded none for, a served view
    or the whole warehouse, is digested now."""
    recorded = (manifest.outputs or {}).get("tables")
    served = served_tables(tables).keys()
    missing = None if recorded is None else served - recorded.keys()
    if missing is not None and not missing:
        return dict(recorded or {})
    warehouse = lake / "builds" / manifest.build_id / "warehouse.duckdb"
    return (recorded or {}) | build_manifest.digests(warehouse, views=served, among=missing)


def _side(tables: Tables, lake: Path, build_id: str) -> dict[str, Any]:
    """One build as release.diff reads it."""
    manifest = read_manifest(lake, build_id)
    # A table's contract is the file it is in now, whose hash each build pinned: by its path, or
    # in a build made before covenant by the contract's id.
    pinned = (manifest.pinned or {}).get("contracts") or {}
    files = {
        t.id: (pinned.get(t.relative_path) or pinned.get(t.id) or {}).get("sha256")
        for t in tables.values()
    }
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
        "tables": _digests(tables, lake, manifest),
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
