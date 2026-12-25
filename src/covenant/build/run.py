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
than build.shrink_limit of the rows a served table already had are gone, or changed (rows.py) with
no contract that explains it (lineage.py). Two more wait for `covenant rollback ID`: one that was
rolled back, or that holds a table again as a rollback took it back, and one that --rebuild gave
another result for, until it gives the same. One build runs at a time.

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
from functools import partial
from pathlib import Path
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from covenant.build import lineage, release, rows
from covenant.build import manifest as build_manifest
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
    try:
        held = read_manifest(given.lake, served).inputs if served else {}
    except ValueError:
        return [
            f"Which files are new cannot be told: {served} is not here to compare with. A bad one "
            "is set aside with covenant ingest SOURCE --reject VERSION --reason WHY"
        ]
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
    if directory.exists():
        shutil.rmtree(directory)  # what an earlier run that failed left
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


def _run_new(directory: Path, given: _Inputs) -> BuildManifest:
    """Build these inputs in their folder. That of the build in use is never removed, as its
    warehouse may be open or be the only copy, and never holds a run that has not passed."""
    if release.latest_id(directory.parent) != directory.name:
        return _run(directory, given)
    if directory.exists():
        raise BuildFailed(
            f"LATEST names {directory.name}, whose folder holds no whole manifest.json, so nothing "
            "says that it passed. Its warehouse may still be read, so the folder was left as it "
            f"is. Move {directory} elsewhere and build again"
        )
    beside = directory.with_name(f"{directory.name}.rebuild")
    manifest = _run(beside, given)
    beside.rename(directory)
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
            f"nothing was served. Move {directory} elsewhere and build again"
        )
    return manifest


def _broken_again(scratch: Path) -> list[str]:
    """The rules that a second build of the same inputs broke, as dbt or its warehouse says, if
    that is what held it. A run that was stopped, or ran out of room, says nothing of the tables."""
    failure = scratch / "failure.json"
    if not failure.is_file():
        return []
    record = json.loads(failure.read_text())
    return [rule["node"] for rule in record["verdict"]["rule_failures"]] or [
        f"{rule['contract']}.{rule['rule']}"
        for rule in record["quality"]
        if rule["status"] == "fail"
    ]


def _until_it_repeats(project: Project) -> str:
    command = project.config.build.command or "covenant build"
    return f"It is held until {command} --rebuild gives the same tables twice. To serve it as it is"


def _unlike(given: _Inputs, build_id: str, why: str, differs: list[str]) -> BuildFailed:
    """Log that a build did not repeat, so that no later one serves it unasked, and say so."""
    builds = given.lake / "builds"
    release.hold(builds, build_id, why, differs=differs)
    in_use = release.latest_id(builds) == build_id
    then = "It is the build in use. To keep it" if in_use else _until_it_repeats(given.project)
    return BuildFailed(
        f"{why}; nothing was served. Look in {builds / f'{build_id}.rebuild'} for what changes by "
        "itself: random(), the time, or an order left open. "
        f"{then}: covenant rollback {build_id} --reason WHY"
    )


def _repeat(kept: BuildManifest, given: _Inputs) -> None:
    """Build a passed build's inputs again, beside it, and compare the digests. The kept build
    is never rewritten."""
    build_id = kept.build_id
    scratch = given.lake / "builds" / f"{build_id}.rebuild"
    try:
        again = _run(scratch, given)
    except BuildFailed as exc:
        if broken := _broken_again(scratch):
            why = f"the same inputs passed once and then broke {', '.join(broken)}"
            raise _unlike(given, build_id, why, broken) from exc
        raise
    if again.outputs != kept.outputs:
        sides = ((m.outputs or {}).get("tables") or {} for m in (kept, again))
        found = release.compare_tables(*sides)
        differ = [name for name, change in found.items() if not change["same"]]
        why = f"the same inputs gave another result: {', '.join(differ)}"
        raise _unlike(given, build_id, why, differ)
    release.repeated(given.lake / "builds", build_id)
    (scratch / "warehouse.duckdb").chmod(0o644)
    shutil.rmtree(scratch)


def _set_aside(lake: Path, left: str, back: str) -> bool:
    """Whether a file that the build `left` read, and the one gone `back` to did not, has been
    rejected since. Without both manifests nothing says so."""
    try:
        read, before = (read_manifest(lake, build_id).inputs for build_id in (left, back))
    except ValueError:
        return False
    known = {load.dataset_version for loads in before.values() for load in loads}
    return any(
        load.dataset_version in store.rejected(lake, source).keys() - known
        for source, loads in read.items()
        for load in loads
    )


def _barred(
    project: Project, tables: Tables, lake: Path, manifest: BuildManifest
) -> tuple[str, str]:
    """Why only the owner serves a build, by its id, and what else can be done; empty if anyone
    may."""
    builds, build_id, served = lake / "builds", manifest.build_id, served_tables(tables)
    if why := release.differed(builds, build_id):
        return why, _until_it_repeats(project)
    undone = release.rolled_back(
        builds,
        build_id,
        {name: sha256 for name, sha256 in _held(lake, build_id, tables).items() if name in served},
        lambda other, logged: {**logged, **_held(lake, other, tables)},
        partial(_set_aside, lake),
    )
    return undone or "", (
        "Set the bad file aside with covenant ingest SOURCE --reject VERSION --reason WHY, "
        "or serve this build after all"
    )


def _since(
    project: Project, tables: Tables, lake: Path, current: str | None, build_id: str
) -> dict[str, Any] | None:
    """What changed from the build in use, kept in diff.json; None if it is not here."""
    builds = lake / "builds"
    if current is None or not (builds / current / "manifest.json").is_file():
        return None
    changes = build_diff(project, tables, lake, current, build_id)
    _write_json(builds / build_id / "diff.json", changes)
    return changes


def _promote(
    project: Project, tables: Tables, lake: Path, manifest: BuildManifest, accept_shrink: str | None
) -> None:
    """Serve a build that passed, unless a served table shrank and nobody accepted it."""
    builds, build_id = lake / "builds", manifest.build_id
    current = release.latest_id(builds)
    if current == build_id:
        return
    barred, instead = _barred(project, tables, lake, manifest)
    limit, served = project.config.build.shrink_limit, served_tables(tables)
    changes = _since(project, tables, lake, current, build_id)
    lost = "; ".join(release.shrunk(changes, limit, served)) if changes else ""
    if barred:
        # The owner may serve it by its id, so what that would lose is said here or nowhere.
        why = f"{barred}. Next to {current}, {lost}" if lost else barred
        release.hold(builds, build_id, why)
        raise BuildHeld(
            build_id,
            f"{f'LATEST stays on {current}' if current else 'nothing is served'}: {build_id} "
            f"passed its tests, but {why}. {instead}: covenant rollback {build_id} --reason WHY",
        )
    if current is None:
        alone = "no earlier build is here to compare with"
        release.serve(builds, build_id, reason=f"passed its tests; {alone}")
        print(f"N{alone[1:]}, so lost or changed rows would not show", file=sys.stderr)
        return
    if changes is None:
        gone = f"LATEST names {current}, which is gone, so nothing could be compared"
        release.hold(builds, build_id, gone)
        raise BuildHeld(
            build_id,
            f"{build_id} passed its tests, but {gone}. "
            f"To serve it as it is: covenant rollback {build_id} --reason WHY",
        )
    if lost and accept_shrink is None:
        release.hold(builds, build_id, lost)
        command = project.config.build.command or "covenant build"
        raise BuildHeld(
            build_id,
            f"{build_id} passed its tests, but LATEST stays on {current}: "
            f"{lost}. The limit is {limit:.0%} of a table's rows. "
            f"If that is right: {command} --accept-shrink {build_id} --reason WHY",
        )
    through = "; ".join(release.let_through(changes, limit, served))
    more = f" [let through: {through}]" if through else ""
    if lost:
        reason = f"{accept_shrink} [{lost}]{more}"
        release.serve(builds, build_id, action="accept_shrink", reason=reason)
    else:
        release.serve(builds, build_id, reason=f"passed its tests{more}")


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
    refusal named it: another build may have lost something else, so it is not made. The two go
    together.
    """
    if (accept_shrink, accept_id) != (None, None) and not (
        accept_id and (accept_shrink or "").strip()
    ):
        raise ValueError(
            "a build is accepted by its id and with a reason; give both accept_id and accept_shrink"
        )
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
            manifest = _kept(lake, build_id) or _run_new(builds / build_id, given)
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
            f"used. Move {path.parent} elsewhere and build again"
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


def rollback(lake: Path, build_id: str, reason: str, tables: Tables | None = None) -> BuildManifest:
    """Serve an earlier build that passed, once its warehouse is the one it recorded. The log keeps
    the digests of both builds' tables, so what was left stays out when its folder is deleted. The
    build in use can be named to keep it though it did not repeat.

    `tables`, where the contracts can be read, name the served views that an older covenant kept no
    digest of."""
    builds = lake / "builds"
    manifest = read_manifest(lake, build_id)
    if release.latest_id(builds) == build_id and not release.differed(builds, build_id):
        raise ValueError(f"{build_id} is already the build LATEST names")
    warehouse = builds / build_id / "warehouse.duckdb"
    if not warehouse.is_file() or file_sha256(warehouse) != manifest.warehouse_sha256:
        raise ValueError(
            f"the warehouse of {build_id} differs from the one its build recorded, or is gone. "
            f"Move {warehouse.parent} elsewhere; the same inputs build it anew"
        )
    with _one_at_a_time(lake):
        left = release.latest_id(builds)
        held = {name: _held(lake, name, tables or {}) for name in (left, build_id) if name}
        unknown = served_tables(tables or {}).keys() - held[left].keys() if left else set()
        if left and (unknown or not held[left]):
            print(
                f"The log keeps no digest of {', '.join(sorted(unknown)) or 'any table'} in "
                f"{left}, so another build that gives the same there would be served",
                file=sys.stderr,
            )
        release.serve(builds, build_id, action="rollback", reason=reason, tables=held)
    return manifest


def _held(lake: Path, build_id: str, tables: Tables) -> dict[str, str]:
    """The digest of each table of a build, as far as its folder still tells: going back is never
    refused for the state of the build that is left."""
    found: dict[str, Any] = {}
    try:
        manifest = read_manifest(lake, build_id)
        found = (manifest.outputs or {}).get("tables") or {}
        found = _digests(tables, lake, manifest)
    except ValueError:
        pass  # what it recorded, or nothing
    return {name: table["sha256"] for name, table in found.items()}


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
    models = {t.model_name: t for t in built(tables)}
    edited = changes["contracts"]["added"].keys() | changes["contracts"]["changed"].keys()
    by = lineage.explained(
        builds / old / "dbt",
        builds / new / "dbt",
        models,
        {name: t.id for name, t in models.items() if t.id in edited},
    )
    for name, contracts in by.items():
        table = f"{models[name].schema}.{name}"
        if table in changes["tables"]:
            changes["tables"][table]["by"] = contracts
    return changes
