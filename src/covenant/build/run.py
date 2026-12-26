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
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import duckdb
import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from covenant.build import kept, lineage, release, rows
from covenant.build import manifest as build_manifest
from covenant.build.manifest import BuildManifestError, DbtProject
from covenant.build.manifest import sha256_file as file_sha256
from covenant.build.staged import FOLDER, Prepared, Staged, StagedFile, prepare
from covenant.contracts import Table, Tables, load_tables, named_sources, raw_sources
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
    # The files that a repository staged itself, by table.
    staged: dict[str, list[StagedFile]] = {}
    warehouse_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    quality: tuple[QualityResult, ...] = ()
    # Absent from builds made before the id was the hash of the pin.
    pinned: dict[str, Any] | None = None
    outputs: dict[str, Any] | None = None
    # What the contracts name as the sources of the raw tables; `inputs` lacks those of files that
    # a repository staged itself.
    sources: tuple[str, ...] = ()
    # The hash of what dbt_project.yml has dbt fill into the SQL.
    settings: str | None = None

    @property
    def read(self) -> Mapping[str, Sequence[Load | StagedFile]]:
        """Every file it read, by source or by table."""
        return {**self.inputs, **self.staged}

    def quality_for(self, contract_ids: set[str]) -> list[QualityResult]:
        """The rules of these tables that did not hold in this build."""
        return [r for r in self.quality if r.contract in contract_ids and r.broken]


def served_tables(tables: Tables) -> dict[str, Table]:
    """Each served table by its name in the warehouse."""
    return {f"{t.schema}.{t.model_name}": t for t in built(tables) if t.is_served}


def _expected(tables: Tables) -> dict[str, tuple[str, ...]]:
    """The columns of each served table that change with every build."""
    return {name: t.expected_to_change for name, t in served_tables(tables).items()}


def _checked(project: Project, staged: Staged | None) -> Tables:
    """The project's tables, once it is one this build can pin and its files are up to date."""
    typed = project.config.raw.read == "typed"
    if staged is None and (typed or project.config.catalog is None):
        raise BuildFailed(
            "covenant build pins the files covenant ingest brought in, which needs a catalog and "
            "raw.read: text. A project that loads its own files names them to "
            "covenant.build.run.build(staged=...), or runs dbt itself and then `covenant gate`"
        )
    if staged is not None and not typed:
        raise BuildFailed(
            "staged files are for raw.read: typed; covenant ingest brings in the rest"
        )
    tables = load_tables(project)
    if staged is not None:
        _check_staged(tables, staged)
    load_products(project, tables)
    if drift := sync(project, tables, generate(project, tables), write=False):
        raise BuildFailed(
            "Generated models differ from the contracts; run covenant generate: " + ", ".join(drift)
        )
    return tables


def _check_staged(tables: Tables, staged: Staged) -> None:
    """Each raw table is given its files, if only to say that it has none, and no contract's model
    is left out."""
    raw = {t.id for t in tables.values() if t.is_raw}
    if missing := raw - staged.files.keys():
        raise BuildFailed(
            f"no files were named for {', '.join(sorted(missing))}. A table that has none yet is "
            "given an empty mapping"
        )
    if unknown := staged.files.keys() - raw:
        raise BuildFailed(f"no raw contract is named {', '.join(sorted(unknown))}")
    if promised := {t.model_name for t in built(tables)} & {*staged.leave_out}:
        raise BuildFailed(
            f"{', '.join(sorted(promised))} can't be left out: a contract promises each of them"
        )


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


def _run_dbt(given: "_Inputs", directory: Path, build_id: str) -> int:
    project, staged = given.project, given.staged
    env = dbt_environment(project, given.lake) | {
        "COVENANT_WAREHOUSE": str(directory / "warehouse.duckdb"),
        "COVENANT_BUILD_PIN": str(directory / "pin.json"),
        f"DBT_ENV_CUSTOM_ENV_{build_manifest.BUILD_ID_ENV}": build_id,
    }
    command = dbt_command(project, "--quiet", "build")
    command += ["--target-path", str(directory / "dbt"), "--log-path", str(directory / "logs")]
    command += ["--no-partial-parse", "--no-use-colors"]
    if staged is not None:
        staged.lay_out(directory / FOLDER)
        env["COVENANT_STAGED"] = str(directory / FOLDER)
        command += staged.arguments()
    # dbt runs in its own process, so DuckDB has closed and checkpointed the warehouse before it is
    # hashed. It holds the lock too: where this process is stopped dbt goes on, and until it ends
    # another build is refused.
    limit = project.config.build.time_limit_s
    try:
        done = subprocess.run(  # noqa: S603 - our own
            command, env=env, check=False, cwd=project.root, timeout=limit, pass_fds=(given.lock,)
        )
    except subprocess.TimeoutExpired:
        raise BuildFailed(
            f"dbt was stopped after {limit:g} seconds, the build.time_limit_s of covenant.yaml; "
            "nothing was served"
        ) from None
    finally:
        # Links into this machine's lake, which say nothing once dbt has read them.
        shutil.rmtree(directory / FOLDER, ignore_errors=True)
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
    inputs: Mapping[str, Sequence[Load | StagedFile]]
    loads: dict[str, list[Load]]  # those covenant brought in
    built_at: datetime
    lock: int
    staged: Prepared | None = None


def _new_files(given: _Inputs, served: str | None) -> list[str]:
    """The files the served build did not read, each with the command that sets it aside."""
    try:
        held = read_manifest(given.lake, served).read if served else {}
    except ValueError:
        unknown = f"Which files are new cannot be told: {served} is not here to compare with"
        aside = "A bad one is set aside with covenant ingest SOURCE --reject VERSION --reason WHY"
        return [unknown if given.staged else f"{unknown}. {aside}"]
    known = {load.dataset_version for loads in held.values() for load in loads}
    new = [
        (source, load)
        for source, loads in given.inputs.items()
        for load in loads
        if load.dataset_version not in known
    ]
    lines = [
        f"New: {source} {load.period}"
        if isinstance(load, StagedFile)
        else f"New: {source} {load.period}. If it is a bad file: "
        f"covenant ingest {source} --reject {load.dataset_version} --reason WHY"
        for source, load in new[:NEW_FILES_SHOWN]
    ]
    more = len(new) - len(lines)
    return [*lines, f"New: {more} more file(s)"] if more else lines


def _pinned(
    project: Project,
    tables: Tables,
    lake: Path,
    now: datetime | None,
    lock: int,
    staged: Staged | None,
) -> _Inputs:
    """Everything a build of the lake as it is now reads, named by its hash."""
    code = build_manifest.code_state(
        project.checkout or project.root, git=git, adapters=project.config.adapters
    )
    if code["commit"] is None:
        print("No git commit found here, so the build records none", file=sys.stderr)
    ready = prepare(staged) if staged is not None else None
    loads = {} if ready else pin_inputs(project, tables, lake)
    inputs, dbt = ready.inputs if ready else loads, build_manifest.read_dbt(project)
    pinned = build_manifest.pin(
        project, inputs, code=code, dbt=dbt, staged=ready.pinned if ready else None
    )
    at = (now or datetime.now(UTC)).astimezone(UTC)
    return _Inputs(project, tables, lake, pinned, dbt, inputs, loads, at, lock, ready)


def _judged(directory: Path, given: _Inputs, build_id: str, status: int) -> release.Verdict:
    """The gate on the run in `directory`, whose dbt ended with `status`."""
    tables, target = given.tables, directory / "dbt"
    models = [t.model_name for t in built(tables)]
    warehouse = directory / "warehouse.duckdb"
    left_out = given.staged.given.leave_out if given.staged else ()
    verdict = release.judge(
        target, expected_tests(tables), build_id, models=models, left_out=left_out
    )
    if status != 0 and verdict.passed:
        verdict.incomplete.append(f"dbt exited with status {status}")
    if verdict.passed:
        found = build_manifest.unpinned(given.project, given.pinned, given.dbt, target)
        verdict.incomplete += found
    if verdict.passed and given.staged and warehouse.is_file():
        verdict.incomplete += _reading_outside(
            warehouse, [str(directory / FOLDER), *given.staged.places().values()]
        )
    if given.staged and (changed := given.staged.changed()):
        more = f" and {len(changed) - 1} more" if len(changed) > 1 else ""
        verdict.incomplete.append(f"{changed[0]}{more} changed while the build ran; build again")
    return verdict


def _reading_outside(warehouse: Path, places: Sequence[str]) -> list[str]:
    """The views that read what a project gave its build: files that are linked only while dbt
    runs, or that may change afterwards though the build says that it read them."""
    with duckdb.connect(str(warehouse), read_only=True) as con:
        views = con.execute(
            "SELECT schema_name || '.' || view_name, sql FROM duckdb_views() WHERE NOT internal"
        ).fetchall()
    # As a text in SQL has it: a quote in the path stands there twice.
    asked = [place.replace("'", "''") for place in places]
    return [
        f"{name} is a view of files that are there only while dbt runs, so it could not be read "
        "afterwards. Build it as a table (materialized: table under raw: or on its layer in "
        "covenant.yaml)"
        for name, sql in sorted(views)
        if any(place in sql for place in asked)
    ]


def _outputs(
    warehouse: Path, given: _Inputs, build_id: str, verdict: release.Verdict
) -> dict[str, Any]:
    """The digest of what a passed run wrote. A served table that is not there holds the build:
    nothing could tell what a later one lost of it."""
    served = served_tables(given.tables)
    limit = given.project.config.build.memory_limit
    outputs = build_manifest.output_digest(
        warehouse,
        build_id=build_id,
        memory_limit=limit,
        views=served,
        expected=_expected(given.tables),
    )
    if absent := sorted(served.keys() - outputs["tables"].keys()):
        verdict.incomplete.append(
            f"the warehouse holds no {', '.join(absent)}, which a contract says is served; "
            "build it as a table or a view of that name"
        )
    # The contracts may say otherwise by the time a copy of these is kept (kept.py).
    return outputs | {"served": sorted(served)}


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
    status = _run_dbt(given, directory, build_id)
    verdict = _judged(directory, given, build_id, status)
    warehouse = directory / "warehouse.duckdb"
    outputs = _outputs(warehouse, given, build_id, verdict) if verdict.passed else {}
    statuses = read_run_results(directory / "dbt" / "run_results.json")
    unread = [source for source, entries in given.inputs.items() if not entries]
    quality = results(tables, statuses, measure(warehouse, tables), unread)
    for said, statuses_held in (
        ("dbt passed rules that the warehouse breaks", HELD),
        ("contract rules never ran", ("not_run", "skipped")),
    ):
        if verdict.passed and (broken := [r for r in quality if r.status in statuses_held]):
            named = ", ".join(f"{r.contract}.{r.rule}" for r in broken)
            verdict.incomplete.append(f"{said}: {named}")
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
        inputs={} if given.staged else given.loads,
        staged=given.staged.inputs if given.staged else {},
        warehouse_sha256=file_sha256(warehouse),
        quality=tuple(quality),
        pinned=pinned,
        outputs=outputs,
        sources=tuple(sorted(named_sources(tables))),
        settings=_settings(given.project),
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
    if kept.only_served(directory):
        return _made_whole(directory, given)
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
    if not (directory / "manifest.json").is_file() or kept.only_served(directory):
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
    then = f"{then}: covenant rollback {build_id} --reason WHY"
    if kept.only_served(builds / build_id):
        then = (
            "It is the build in use, and only its served tables are here. To take the tables as "
            f"they came out here: move {builds / build_id} elsewhere and build again"
        )
    return BuildFailed(
        f"{why}; nothing was served. Look in {builds / f'{build_id}.rebuild'} for what changes by "
        f"itself: random(), the time, or an order left open. {then}"
    )


def _differing(passed: BuildManifest, given: _Inputs, again: BuildManifest) -> list[str]:
    """The tables that a second build of the same inputs made otherwise. A sum of DOUBLE may end
    in another digit each time, so a contract's table is compared as the shrink guard does it; of
    a build whose served tables alone are here, those are all that can be."""
    builds, tables = given.lake / "builds", given.tables
    old, new = ((m.outputs or {}).get("tables") or {} for m in (passed, again))
    if kept.only_served(builds / passed.build_id):
        among = kept.in_copy(builds / passed.build_id).keys()
        old, new = ({n: t for n, t in side.items() if n in among} for side in (old, new))
    found = release.compare_tables(old, new)
    rows.add(
        {"tables": found},
        kept.tables_file(builds / passed.build_id),
        builds / f"{passed.build_id}.rebuild" / "warehouse.duckdb",
        {f"{t.schema}.{t.model_name}": t for t in built(tables)},
        given.project.config.build.memory_limit,
    )

    def alike(change: Mapping[str, Any]) -> bool:
        past = change.get("past")
        if past is None:
            return bool(change["same"])
        kept_shape = change["rows"]["old"] == change["rows"]["new"]
        kept_shape &= not any(change["columns"].values())
        return kept_shape and not past["gone"] and not past["changed"]

    return [name for name, change in found.items() if not alike(change)]


def _same_again(passed: BuildManifest, given: _Inputs) -> Path:
    """Build a passed build's inputs again, beside it, and compare the digests. The folder of the
    second build, whose tables are the same."""
    build_id = passed.build_id
    scratch = given.lake / "builds" / f"{build_id}.rebuild"
    try:
        again = _run(scratch, given)
    except BuildFailed as exc:
        if broken := _broken_again(scratch):
            why = f"the same inputs passed once and then broke {', '.join(broken)}"
            raise _unlike(given, build_id, why, broken) from exc
        raise
    if again.outputs != passed.outputs and (differ := _differing(passed, given, again)):
        why = f"the same inputs gave another result: {', '.join(differ)}"
        raise _unlike(given, build_id, why, differ)
    release.repeated(given.lake / "builds", build_id)
    return scratch


def _made_whole(directory: Path, given: _Inputs) -> BuildManifest:
    """Build what a pull brought only the served tables of. It is the build in use, so it has to
    come out as it did where it was served."""
    passed = read_manifest(given.lake, directory.name)
    beside = _same_again(passed, given)
    # Where a sum ended in another digit, the copy is not what the new manifest says.
    if json.loads((beside / "manifest.json").read_text(encoding="utf-8"))["outputs"] == (
        passed.outputs
    ):
        (directory / kept.SERVED).replace(beside / kept.SERVED)
    shutil.rmtree(directory)
    beside.rename(directory)
    return read_manifest(given.lake, directory.name)


def _repeat(passed: BuildManifest, given: _Inputs) -> None:
    """The kept build is never rewritten."""
    scratch = _same_again(passed, given)
    (scratch / "warehouse.duckdb").chmod(0o644)
    shutil.rmtree(scratch)


def _set_aside(lake: Path, left: str, back: str) -> bool:
    """Whether a file that the build `left` read, and the one gone `back` to did not, has been
    rejected since. Without both manifests nothing says so."""
    try:
        read, before = (read_manifest(lake, build_id).read for build_id in (left, back))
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
        {name: marks for name, marks in _held(lake, build_id, tables).items() if name in served},
        lambda other, logged: {**logged, **_held(lake, other, tables)},
        partial(_set_aside, lake),
    )
    aside = "with covenant ingest SOURCE --reject VERSION --reason WHY"
    if manifest.staged:
        aside = "in your own code, so that the next build is not given it"
    return undone or "", f"Set the bad file aside {aside}, or serve this build after all"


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
def _one_at_a_time(lake: Path) -> Iterator[int]:
    """Hold builds/.lock: two builds would write one folder, or move LATEST by turns. What dbt is
    started with holds it as well."""
    builds = lake / "builds"
    builds.mkdir(parents=True, exist_ok=True)
    with (builds / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BuildFailed("another build of this lake is running") from None
        yield lock.fileno()


def build(
    project: Project,
    lake: Path | None = None,
    now: datetime | None = None,
    *,
    rebuild: bool = False,
    accept_shrink: str | None = None,
    accept_id: str | None = None,
    staged: Staged | None = None,
) -> BuildManifest:
    """Build (or reuse) the warehouse for the lake's current inputs and serve it.

    `staged` names the files of a project that loads its own (staged.py), which are then the inputs.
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
    lake, tables = lake or project.lake(), _checked(project, staged)
    builds = lake / "builds"
    with _one_at_a_time(lake) as lock:
        if lost := release.lost(builds):
            raise BuildFailed(lost)
        try:
            given = _pinned(project, tables, lake, now, lock, staged)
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
    log = release.serving_log(builds)
    # Where the log went on without LATEST, this says which of the two is right.
    settled = release.latest_id(builds) == build_id and (not log or log[-1]["to"] == build_id)
    if settled and not release.differed(builds, build_id):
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


def _held(lake: Path, build_id: str, tables: Tables) -> dict[str, list[str]]:
    """What tells each table of a build again, as far as its folder still says: going back is never
    refused for the state of the build that is left."""
    found: dict[str, Any] = {}
    now: dict[str, Any] = {}
    try:
        manifest = read_manifest(lake, build_id)
        found = (manifest.outputs or {}).get("tables") or {}
        found = _digests(tables, lake, manifest)
        now = _as_expected_now(tables, lake, build_id, found)
    except ValueError:
        pass  # what it recorded, or nothing
    marks = {name: build_manifest.marks(table) for name, table in found.items()}
    for name, table in now.items():
        marks[name] = list(dict.fromkeys(marks[name] + build_manifest.marks(table)))
    return marks


def _as_expected_now(
    tables: Tables, lake: Path, build_id: str, found: Mapping[str, Any]
) -> dict[str, Any]:
    """The digest of each table that was made when its contract expected other columns to change
    than it does now. Else an edit of that alone would make it another table."""
    expected = _expected(tables)
    other = {
        name
        for name, columns in expected.items()
        if name in found and {*columns} != {*found[name].get("expected", ())}
    }
    if not other:
        return {}
    limit = next(iter(tables.values())).project.config.build.memory_limit
    file = kept.tables_file(lake / "builds" / build_id)
    return build_manifest.digests(
        file, views=other, among=other, expected=expected, memory_limit=limit
    )


def _digests(tables: Tables, lake: Path, manifest: BuildManifest) -> dict[str, Any]:
    """The digest of each table of a build. What an older covenant recorded none for, a served view
    or the whole warehouse, is digested now."""
    recorded = (manifest.outputs or {}).get("tables")
    served = served_tables(tables).keys()
    missing = None if recorded is None else served - recorded.keys()
    if missing is not None and not missing:
        return dict(recorded or {})
    file = kept.tables_file(lake / "builds" / manifest.build_id)
    return (recorded or {}) | build_manifest.digests(file, views=served, among=missing)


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
            for source, entries in manifest.read.items()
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
    sides = (_side(tables, lake, old), _side(tables, lake, new))
    files = (kept.tables_file(builds / old), kept.tables_file(builds / new))
    if any(kept.only_served(builds / build_id) for build_id in (old, new)):
        # Only what is served was kept of one of them, so nothing else can be compared.
        for side, file in zip(sides, files, strict=True):
            among = kept.held(file) & served_tables(tables).keys()
            side["tables"] = {n: found for n, found in side["tables"].items() if n in among}
    changes = release.diff(*sides)
    rows.add(
        changes,
        *files,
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
        settings_too=_other_settings(lake, old, new),
    )
    for name, contracts in by.items():
        table = f"{models[name].schema}.{name}"
        if table in changes["tables"]:
            changes["tables"][table]["by"] = contracts
    return changes


def _settings(project: Project) -> str:
    """The hash of what dbt_project.yml has dbt fill into the SQL. The rest of it, such as its
    version, makes no table otherwise."""
    text = (project.dbt_dir / "dbt_project.yml").read_text(encoding="utf-8")
    said = {part: (yaml.safe_load(text) or {}).get(part) for part in ("vars", "models", "seeds")}
    return hashlib.sha256(json.dumps(said, sort_keys=True, default=str).encode()).hexdigest()


def _other_settings(lake: Path, old: str, new: str) -> bool:
    """Whether two builds were made with other settings, as far as both wrote them down."""
    then, now = (read_manifest(lake, build_id).settings for build_id in (old, new))
    return None not in (then, now) and then != now


def keep_served(project: Project, lake: Path) -> None:
    """Write the served tables of the build in use beside it, for a dataset to keep (kept.py)."""
    found = latest_build(lake)
    if found is not None:
        recorded = (found[0].outputs or {}).get("tables") or {}
        today = served_tables(load_tables(project)).keys() & recorded.keys()
        kept.write(lake / "builds" / found[0].build_id, today, project.config.build.memory_limit)
