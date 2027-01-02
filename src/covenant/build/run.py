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

LATEST moves only through release.serve, which logs every move in builds/serving_log.jsonl. A build
is held until the owner serves it by its id, with --accept-shrink ID --reason WHY, when more than
build.shrink_limit of the rows a served table already had are gone, or changed (rows.py) with no
contract that explains it (lineage.py), or when a column lost every value it had. Two more wait for
`covenant rollback ID`: one that was rolled back, or that holds a table again as a rollback took it
back, and one that --rebuild gave another result for, until it gives the same. One build runs at a
time.

From QuantFlux's build.py; its parts name the repositories they came from.
"""

import fcntl
import hashlib
import json
import re
import shutil
import sys
import tempfile
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import duckdb
import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from covenant import (
    bands,
    broken_rows,
    compare,
    ephemeral,
    incremental,
    only_into,
    pairs,
    seeds,
    settings,
    taken_out,
)
from covenant.build import (
    carry,
    earlier,
    kept,
    lineage,
    looked,
    mark,
    moved,
    old_sources,
    past_loads,
    questions,
    release,
    rows,
    steps,
    timing,
)
from covenant.build import manifest as build_manifest
from covenant.build.manifest import BuildManifestError, DbtProject
from covenant.build.manifest import sha256_file as file_sha256
from covenant.build.staged import (
    FOLDER,
    Prepared,
    Staged,
    StagedFile,
    document_hash,
    prepare,
)
from covenant.contracts import Column, Table, Tables, load_tables, named_sources
from covenant.files import append_record, read_records, run_url, who
from covenant.generate import generate, sync
from covenant.history import loads_read
from covenant.lake import store
from covenant.lake.sources import load_catalog
from covenant.lake.store import Load
from covenant.placed import where_built
from covenant.products import load_products
from covenant.project import EARLIER, Project, dbt_variables
from covenant.quality import (
    HELD,
    QualityResult,
    broken_checks,
    broken_promises,
    built,
    expected_tests,
    failures,
    hides_values,
    measure,
    read_run_results,
    results,
    unmeasurable,
    without_a_past,
    without_rows,
)
from covenant.sqltext import DISK_FULL, MEMORY_FULL, SPILL_FULL, file_literal, literal, no_room
from covenant.versions import git

PINNED_ID = r"build-[0-9a-f]{64}"
# A build made before its id was the hash of its pin is named by its time, in UTC with a Z or
# without, and a random suffix.
# It is still read, compared and served again.
BUILD_ID = rf"^([0-9]{{8}}T[0-9]{{6}}Z?-(?:[0-9a-f]{{6}}){{1,2}}|{PINNED_ID})$"

# The keys of the store that `remote:` names. dbt is given one only where a file of its project asks
# for it by name.
STORE_KEYS = {"HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"}

# What ends the name of the folder that a build's inputs are built in once more.
REBUILD = ".rebuild"

# How many new files a refusal names; a first build of a long history has hundreds.
NEW_FILES_SHOWN = 5
LISTS = "lists"  # the folder of a build that holds the project's own while dbt runs


class BuildFailed(RuntimeError):
    pass


class BuildHeld(RuntimeError):
    """The build passed its tests, but LATEST was not moved to it."""

    def __init__(self, build_id: str, message: str) -> None:
        super().__init__(message)
        self.build_id = build_id


class ManifestUnreadable(ValueError):
    """A build's manifest.json holds no whole manifest."""


class ManifestNewer(ValueError):
    """A newer covenant wrote this manifest.json."""


# Of manifest.json. One with a higher number was written by a newer covenant.
FORMAT = 2


class BuildManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # 1 is what covenant wrote before it wrote down which.
    format: int = Field(default=1, ge=1, le=FORMAT)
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
    # How each test that `build.servable_if` named ended.
    servable: dict[str, str] = {}
    # The tests that passed and had nothing to judge, each with how that came (looked.py).
    not_judged: dict[str, dict[str, str]] = {}
    # How the nodes of `build.report_only` ended (steps.report).
    report: dict[str, Any] | None = None
    # dbt's unit tests, where `build.unit_tests: false` left them out.
    unit_tests_left_out: tuple[str, ...] = ()
    # The documents that a repository gave the build, such as the owner's decisions it applied. The
    # pin holds the hash of each.
    attached: dict[str, Any] = {}
    # What the repository wants remembered of the run; no part of the build's id.
    notes: dict[str, Any] = {}
    # The hash of what dbt_project.yml has dbt fill into the SQL.
    settings: str | None = None
    # Each incremental table: from which build its rows were taken over, how many were kept and how
    # many worked out, and why none were (carry.py). No part of the build's id, nor of its outputs.
    carried: dict[str, dict[str, Any]] = {}
    # What decided the rows of each of these tables beside its input, with a hash (decided.py).
    decided_by: dict[str, dict[str, str | None]] = {}
    # Each table of `pairs`: the rows of its source, the pairs, and the most for one row (pairs.py).
    pairs: dict[str, dict[str, int]] = {}
    # Each setting that a `takenOut` names: how many names this build may lose, or why none
    # (taken_out.py).
    may_take: dict[str, int | str] = {}
    # The source tables of which every load in `inputs` has been judged (past_loads.py).
    loads_judged: tuple[str, ...] = Field(default=(), exclude_if=lambda names: not names)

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


def never_copied(tables: Tables, names: Collection[str]) -> dict[str, list[str]]:
    """Which of these served tables never leave this machine, with the incremental ones. The
    contracts may say otherwise by the time a build is copied (kept.py)."""
    served = served_tables(tables)
    without = sorted(
        {n for n in names if served[n].custom("keepNoCopy") is not None}
        | {*carry.never_copied(tables)}
        # What stands beside such a table holds its rows as well.
        | {
            name
            for one in incremental.every(tables)
            if one.table.custom("keepNoCopy") is not None
            for name in (*one.hidden, one.beside(incremental.CHANGES))
        }
    )
    return {"no_copy": without} if without else {}


def never_copied_now(tables: Tables) -> set[str]:
    """The tables that these contracts keep out of every copy, whatever they said at a build."""
    return {*never_copied(tables, served_tables(tables)).get("no_copy", ())}


def _allowed(tables: Tables) -> release.Allowed:
    return {name: table.moves for name, table in served_tables(tables).items()}


def _may_empty(column: Column, gaps: Collection[str]) -> str | None:
    """Why a column may come to hold nothing. That of a reason empties once no value is missing:
    none of those that it explains is among the `gaps`, the columns with a missing value."""
    none_left = column.reason_for and not {*column.reason_for} & {*gaps}
    return column.custom("mayEmpty") or ("no value is missing any more" if none_left else None)


def _emptied(
    changes: Mapping[str, Any], tables: Tables, limit: float, built_now: Mapping[str, Any]
) -> None:
    """Judge each column that may be empty in a row by what it held before. Where a rule of the
    contract says how full it has to be, a fall within that is none to warn of. `built_now` is each
    table of the new build, with how many rows have a value in each column that is not full."""
    for name, table in served_tables(tables).items():
        gaps = built_now.get(name, {}).get("filled", {})
        optional = {c.name: _may_empty(c, gaps) for c in table.columns if not c.never_empty}
        ruled = {
            column.name
            for column, rule in table.rules()
            if column and rule.says_how_full and rule.severity == "error"
        }
        warns = {column for column, why in optional.items() if not why} - ruled
        if name in changes["tables"]:
            release.judge_emptied(changes["tables"][name], limit, warns, optional)


def _expected(tables: Tables) -> dict[str, tuple[str, ...]]:
    """The columns of each served table that change with every build."""
    return {name: t.expected_to_change for name, t in served_tables(tables).items()}


def _checked(project: Project, staged: Staged | None) -> Tables:
    """The project's tables, once it is one this build can pin and its files are up to date."""
    typed = project.config.raw.read == "typed"
    if project.config.build.reuse_sql:
        raise BuildFailed(
            "build.reuse_sql is for a program that runs dbt itself, into the same warehouse each "
            "time. covenant build makes a new one, so dbt makes all SQL anew; take it out"
        )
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
    raw_layer = next(iter(tables.values())).project.config.raw
    names = (f"{table}/{name}" for table, files in staged.files.items() for name in files)
    if raw_layer.macro is None and (
        other := sorted(n for n in names if not n.endswith(".parquet"))
    ):
        raise BuildFailed(
            f"{', '.join(other)}: covenant reads Parquet, by the ending .parquet. Read another "
            "kind of file by a macro of your own, under raw.macro"
        )
    if promised := {t.model_name for t in built(tables)} & {*staged.leave_out}:
        raise BuildFailed(
            f"{', '.join(sorted(promised))} can't be left out: a contract promises each of them"
        )


def _run_dbt(given: "_Inputs", directory: Path, build_id: str) -> int:
    project, staged = given.project, given.staged
    env = steps.dbt_environment(project, given.lake) | {
        "COVENANT_WAREHOUSE": str(directory / "warehouse.duckdb"),
        "COVENANT_BUILD_PIN": str(directory / "pin.json"),
        "COVENANT_CARRIED": carry.names(given.carried),
        "COVENANT_SEEDS": str(directory / LISTS),
        "COVENANT_SERVED": str(directory / earlier.FOLDER),
        # For a model that writes into its rows which build made them.
        build_manifest.BUILD_ID_ENV: build_id,
        f"DBT_ENV_CUSTOM_ENV_{build_manifest.BUILD_ID_ENV}": build_id,
    }
    # Every file is here by now, so nothing that dbt runs needs the key to where they came from.
    for key in STORE_KEYS - set(given.pinned["environment"]):
        env.pop(key, None)
    seeds.lay_out(given.tables, directory / LISTS, given.pinned["files"])
    if staged is not None:
        staged.lay_out(directory / FOLDER)
        env |= staged.environment(directory / FOLDER)
    try:
        status = steps.run(
            project,
            directory,
            env,
            lock=given.lock,
            given=staged.arguments() if staged else (),
            leave_out=sorted(staged.given.leave_out) if staged else (),
            hidden=hides_values(given.tables),
            wordless=given.key if ephemeral.every(given.tables) else None,
        )
        unstored = [table.model_name for table in ephemeral.every(given.tables)]
        targets = [*steps.targets(project, directory), directory / steps.REPORT]
        limit = project.config.build.memory_limit
        warehouse = directory / "warehouse.duckdb"
        given.idle.update(looked.without_rows(targets, warehouse, unstored, limit))
        return status
    finally:
        # Links into this machine's lake, which say nothing once dbt has read them.
        shutil.rmtree(directory / FOLDER, ignore_errors=True)
        shutil.rmtree(directory / LISTS, ignore_errors=True)
        shutil.rmtree(directory / earlier.FOLDER, ignore_errors=True)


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
    notes: Mapping[str, Any] = field(default_factory=dict)
    draft: bool = False
    in_full: bool = False  # nothing is carried from the build in use
    # What each incremental table holds of the build in use before dbt starts (carry.py).
    carried: carry.Found = field(default_factory=dict)
    clock: timing.Clock = field(default_factory=timing.Clock)
    key: str = field(default_factory=mark.new_key, repr=False)
    # The models that are never stored and gave no row, once dbt has run.
    idle: set[str] = field(default_factory=set)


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
        project.checkout or project.root,
        git=git,
        adapters=project.config.adapters,
        packages=project.config.build.packages,
        commit_from=(named := project.config.build.commit_from),
    )
    if code["commit"] is None:
        where = f"No git commit found here{f' or in {named}' if named else ''}"
        print(f"{where}, so the build records none", file=sys.stderr)
    ready = prepare(staged) if staged is not None else None
    loads = {} if ready else loads_read(tables, lake)
    inputs, dbt = ready.inputs if ready else loads, build_manifest.read_dbt(project)
    pinned = build_manifest.pin(
        project, inputs, code=code, dbt=dbt, staged=ready.pinned if ready else None
    )
    pinned |= earlier.pin(tables, lake, pinned)
    at = (now or datetime.now(UTC)).astimezone(UTC)
    return _Inputs(project, tables, lake, pinned, dbt, inputs, loads, at, lock, ready)


def _judged(directory: Path, given: _Inputs, build_id: str, status: int) -> release.Verdict:
    """The gate on the run in `directory`, whose dbt ended with `status`."""
    tables = given.tables
    *before, target = steps.targets(given.project, directory)
    reports = [t.model_name for t in built(tables) if t.reports_only]
    models = [t.model_name for t in built(tables) if not t.reports_only]
    warehouse = directory / "warehouse.duckdb"
    left_out = given.staged.given.leave_out if given.staged else ()
    verdict = release.judge(
        target,
        expected_tests(tables),
        build_id,
        models=models,
        left_out=left_out,
        before=before,
        report_only=given.project.config.build.report_only,
        reports=reports,
        never_stored=[t.model_name for t in ephemeral.every(tables)],
        unit_tests=given.project.config.build.unit_tests,
        asked=given.project.config.build.servable_if,
        hidden=hides_values(tables),
        key=given.key,
        asking=looked.Asking(warehouse, given.project.config.build.may_skip),
    )
    if status != 0 and verdict.passed:
        verdict.incomplete.append(f"dbt exited with status {status}")
    if verdict.passed:
        for run in (*before, target):
            verdict.incomplete += build_manifest.unpinned(
                given.project, given.pinned, given.dbt, run
            )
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
    # As a text in SQL has it, and as covenant's own macros write it.
    asked = [text[1:-1] for place in places for text in (literal(place), file_literal(place))]
    return [
        f"{name} is a view of files that are there only while dbt runs, so it could not be read "
        "afterwards. Build it as a table (materialized: table under raw: or on its layer in "
        "covenant.yaml)"
        for name, sql in sorted(views)
        if any(place in sql for place in asked)
    ]


def _outputs(
    directory: Path, given: _Inputs, build_id: str, verdict: release.Verdict
) -> dict[str, Any]:
    """The digest of what a passed run wrote. A served table that is not there holds the build:
    nothing could tell what a later one lost of it."""
    warehouse = directory / "warehouse.duckdb"
    served = served_tables(given.tables)
    limit = given.project.config.build.memory_limit
    try:
        outputs = build_manifest.output_digest(
            warehouse,
            build_id=build_id,
            memory_limit=limit,
            views=served,
            expected=_expected(given.tables),
            without=[*verdict.reported, *carry.hidden(given.tables)],
        )
    except BuildManifestError as exc:
        verdict.incomplete.append(str(exc))
        return {}
    if absent := sorted(served.keys() - outputs["tables"].keys()):
        verdict.incomplete.append(
            f"the warehouse holds no {', '.join(absent)}, which a contract says is served; "
            "build it as a table or a view of that name"
        )
    # What a later build may go on from (carry.py).
    kept_on = [name for name in carry.kept_tables(given.tables) if name in outputs["tables"]]
    goes_on = {"incremental": kept_on} if kept_on else {}
    if verdict.passed:
        goes_on |= _queries(directory, given, build_id, verdict)
    return outputs | {"served": sorted(served)} | never_copied(given.tables, served) | goes_on


def _queries(
    directory: Path, given: _Inputs, build_id: str, verdict: release.Verdict
) -> dict[str, Any]:
    """The digest of each query that this build writes for an app. One that does not give the rows
    of its table holds the build."""
    models, *_ = steps.targets(given.project, directory)
    try:
        found = questions.write(
            given.project, given.tables, directory / "warehouse.duckdb", models, directory, build_id
        )
    except questions.QueryRefused as exc:
        verdict.incomplete.append(str(exc))
        return {}
    except duckdb.Error as exc:
        why = "" if hides_values(given.tables) else f": {exc}"
        verdict.incomplete.append(f"queries: DuckDB refused one ({type(exc).__name__}){why}")
        return {}
    return {"queries": found} if found else {}


def _refusal(directory: Path, given: _Inputs, verdict: release.Verdict, why: list[str]) -> str:
    served = release.latest_id(directory.parent)
    # Only a rule judges a file. A model that did not build says nothing about one.
    broken = verdict.rule_failures or verdict.rule_errors or verdict.not_evaluated
    return "\n  ".join(
        [
            f"{f'{served} is still served' if served else 'nothing is served yet'}.",
            *why,
            *(_new_files(given, served) if broken else []),
            f"Record: {directory / 'failure.json'}",
        ]
    )


def _failed(
    directory: Path,
    given: _Inputs,
    verdict: release.Verdict,
    why: list[str],
    quality: Sequence[QualityResult] = (),
    report: dict[str, Any] | None = None,
) -> BuildFailed:
    """Write down a run that did not pass, in the log and in its folder, and say why."""
    _log_run(directory, given, verdict)
    record = {
        "build_id": build_manifest.build_id_of(given.pinned),
        "failed_at": given.built_at.isoformat(),
        "pinned": given.pinned,
        "sources": sorted(named_sources(given.tables)),
        "verdict": verdict.record(),
        "quality": [r.model_dump(mode="json") for r in quality],
        "report": report,
        "attached": dict(given.staged.given.attached) if given.staged else {},
        "notes": dict(given.notes),
        "why": why,
    }
    without = never_copied(given.tables, served_tables(given.tables))
    _write_json(directory / "failure.json", record | without)
    return BuildFailed(_refusal(directory, given, verdict, why))


def _may_take(given: _Inputs) -> dict[str, int | str]:
    """How many names each setting of a `takenOut` says this build may lose (taken_out.py)."""
    if not taken_out.settings_named(given.tables):  # else the project's variables are not ours
        return {}
    staged = given.pinned.get("staged") or {}
    return taken_out.counts(given.tables, settings.variables(given.project.dbt_dir, staged))


def _run(directory: Path, given: _Inputs) -> BuildManifest:
    """Run dbt in `directory` and judge it. A pass writes manifest.json; a
    failure writes failure.json and raises BuildFailed."""
    tables, pinned = given.tables, given.pinned
    build_id = build_manifest.build_id_of(pinned)
    if directory.exists():
        shutil.rmtree(directory)  # what an earlier run that failed left
    directory.mkdir(parents=True)
    _write_json(directory / "pin.json", {"build_id": build_id, **pinned})
    limit = given.project.config.build.memory_limit
    earlier.lay(tables, given.lake, pinned, directory / earlier.FOLDER, limit)
    given = replace(given, clock=timing.Clock())
    found = carry.plan(
        given.project,
        tables,
        given.lake,
        pinned,
        given.loads,
        build_id,
        in_full=given.in_full,
    )
    carry.lay(found, tables, given.lake, directory, limit)
    may_take = _may_take(given)  # before dbt: not what the project says once it is done
    try:
        given = replace(given, carried=found)
        free = shutil.disk_usage(directory).free
        status = _run_dbt(given, directory, build_id)
    except steps.TimedOut as exc:
        late = [f"{exc}, the build.time_limit_s of covenant.yaml"]
        raise _failed(directory, given, release.Verdict(incomplete=late), late) from None
    verdict = _judged(directory, given, build_id, status)
    warehouse = directory / "warehouse.duckdb"
    if verdict.passed:
        *_, target = steps.targets(given.project, directory)
        verdict.incomplete += carry.judged(found, tables, directory, target, verdict.reported)
    # From here on a table is asked where dbt built it. What is served stands where covenant.yaml
    # puts it, or _outputs refuses the build.
    outputs = _outputs(directory, given, build_id, verdict) if verdict.passed else {}
    tables = where_built(tables, warehouse)
    statuses = {
        name: status
        for target in (steps.REPORT, steps.TARGET)
        for name, status in read_run_results(directory / target / "run_results.json").items()
    }
    unread = [source for source, entries in given.inputs.items() if not entries]
    values = measure(warehouse, tables, statuses)
    verdict.incomplete += _unmeasured(unmeasurable(warehouse, tables, statuses, values))
    empty = without_rows(warehouse, tables) | without_a_past(warehouse, tables)
    empty |= {table.id for table in ephemeral.every(tables) if table.model_name in given.idle}
    quality = results(tables, statuses, values, unread, empty)
    judged = [r for r in quality if not r.reported]
    for said, statuses_held in (
        ("dbt passed rules that the warehouse breaks", HELD),
        ("contract rules never ran", ("not_run", "skipped")),
    ):
        if verdict.passed and (unmet := [r for r in judged if r.status in statuses_held]):
            named = ", ".join(f"{r.contract}.{r.rule}" for r in unmet)
            verdict.incomplete.append(f"{said}: {named}")
    verdict.refused_loads += _past_loads(given, warehouse, judged)
    verdict.incomplete += _compared(directory, tables, warehouse, verdict)
    report = _report(directory, given) if given.project.config.build.report_only else None
    _write_json(directory / "quality.json", [r.model_dump(mode="json") for r in quality])
    broken = _broken(directory, tables, quality, verdict)
    if not verdict.passed:
        why = [
            *_no_room(verdict, given.project, free),
            *broken,
            *verdict.refused_loads,
            *_unevaluated(verdict),
            f"dbt: {verdict.reason()}",
            *(_unsaid(directory, verdict, tables) if hides_values(tables) else []),
        ]
        raise _failed(directory, given, verdict, why, quality, report)
    manifest = BuildManifest(
        build_id=build_id,
        built_at=given.built_at,
        contracts={t.id: t.version for t in tables.values() if not t.is_earlier},
        inputs={} if given.staged else given.loads,
        staged=given.staged.inputs if given.staged else {},
        warehouse_sha256=file_sha256(warehouse),
        quality=tuple(quality),
        pinned=pinned,
        outputs=outputs,
        sources=tuple(sorted(named_sources(tables))),
        format=FORMAT,
        attached=dict(given.staged.given.attached) if given.staged else {},
        notes=dict(given.notes),
        servable=verdict.asked,
        not_judged=verdict.not_judged,
        report=report,
        unit_tests_left_out=tuple(verdict.unit_tests_left_out),
        settings=_settings(given.project),
        carried={name: carried.record() for name, carried in found.items()},
        decided_by={name: carried.decided_by for name, carried in found.items()},
        pairs=pairs.counted(tables, warehouse, {*verdict.reported} - kept.held(warehouse)),
        may_take=may_take,
        loads_judged=tuple(sorted(past_loads.histories(tables))),
    )
    warehouse.chmod(0o444)
    _log_run(directory, given, verdict)
    sys.stderr.writelines(f"{line}\n" for line in looked.told(verdict.not_judged))
    # Last and whole: its being there is what says that the build passed.
    store.atomic_write(
        directory / "manifest.json", manifest.model_dump_json(indent=2, exclude_defaults=True)
    )
    return manifest


def _compared(
    directory: Path, tables: Tables, warehouse: Path, verdict: release.Verdict
) -> list[str]:
    """What holds the build of comparing each table with its source (compare.py). What could not
    be compared is said, and written beside the build. A build that is already held is not."""
    if not verdict.passed:
        return []
    results = compare.compare(tables, warehouse)
    _write_json(directory / compare.FILE, [asdict(result) for result in results])
    sys.stderr.writelines(f"{line}\n" for line in compare.told(results))
    return compare.differences(results)


def _past_loads(given: _Inputs, warehouse: Path, quality: Sequence[QualityResult]) -> list[str]:
    """What a history would take in that a rule refuses. Where the newest file of a source breaks
    one itself, that says nothing of an older load, and is to be mended first."""
    held = {r.contract for r in quality if r.status in HELD}
    asked = past_loads.histories(given.tables).keys() - held
    if given.staged or not asked or not warehouse.is_file():
        return []
    judged: dict[str, set[str]] = {}
    if served := release.latest_id(given.lake / "builds"):
        # Without its manifest nothing says what it judged, so every load is judged.
        with suppress(ValueError):
            before = read_manifest(given.lake, served)
            judged = {
                name: {
                    load.dataset_version
                    for load in before.inputs.get(
                        str(given.tables[name].custom("catalogSource")), []
                    )
                }
                for name in before.loads_judged
                if name in given.tables
            }
    catalog = load_catalog(given.project)
    refused, said = past_loads.refused(
        given.tables, warehouse, given.loads, judged, asked, given.lake, catalog
    )
    sys.stderr.writelines(f"WARN {line}\n" for line in said)
    return refused


def _report(directory: Path, given: _Inputs) -> dict[str, Any]:
    """How what only reports ended. A test of it that looked at nothing says so in dbt's place."""
    said = steps.report(directory)
    asking = looked.Asking(directory / "warehouse.duckdb", given.project.config.build.may_skip)
    for uid, found in looked.at_nothing(directory / steps.REPORT, asking).items():
        said["nodes"][uid] = found.outcome
    return said


def _no_room(verdict: release.Verdict, project: Project, free: int) -> list[str]:
    """What the machine had too little of, if a model or a test failed for that. `free` is the room
    on the disk when dbt began, as DuckDB has taken its own files away by now."""
    given, found = project.config.build, []
    now = f"; now it is {given.threads}" if given.threads else ""
    fewer = f", or lower build.threads in covenant.yaml, so that fewer run at once{now}"
    room = f"{free / 1e9:.1f} GB were free when dbt began"
    spill = "Raise it where profiles.yml sets it; where not, it is 90% of the free disk: free some"
    for full, what, mend in (
        (DISK_FULL, room, "Free some"),
        (SPILL_FULL, room, spill),
        (MEMORY_FULL, f"build.memory_limit is {given.memory_limit}", "Raise it"),
    ):
        failed = (*verdict.model_errors, *verdict.rule_errors)
        if names := [item["node"] for item in failed if no_room(item["message"]) == full]:
            also = "" if given.threads == 1 else fewer
            found.append(f"{full}: {what}, and {', '.join(names)} needed more. {mend}{also}")
    return found


def _unevaluated(verdict: release.Verdict) -> list[str]:
    """Each test of the project's own that held a build because it had looked at nothing."""
    return [
        f"{item['node']} passed and was not evaluated: {item['message']}. Give it what it needs, "
        "or name it with the reason under build.may_skip in covenant.yaml, where a build may do "
        "without it"
        for item in verdict.not_evaluated
        if item["node"] in verdict.not_judged
    ]


def _unsaid(directory: Path, verdict: release.Verdict, tables: Tables) -> list[str]:
    """What dbt would have said on the screen of what did not run, less the values."""
    lines = [
        f"{item['node']}: {next(iter(item['message'].splitlines()), item['status'])}"
        for item in (*verdict.model_errors, *verdict.rule_errors, *verdict.not_evaluated)
    ]
    less = "less what" if ephemeral.every(tables) else "which"
    return [*lines, f"dbt's own words, {less} may repeat a value, are in {directory / 'logs'}"]


def _unmeasured(found: Sequence[tuple[Table, str]]) -> list[str]:
    """What holds the build of it. A report that can't be measured is said and holds nothing."""
    lines = []
    for table, why in found:
        line = f"{table.id}: {why}, so its rules could not be measured"
        if table.reports_only:
            print(f"WARN {line}", file=sys.stderr)
        else:
            lines.append(line)
    return lines


def _banded(given: _Inputs, warehouse: Path) -> dict[str, dict[str, Any]]:
    return bands.measured(where_built(given.tables, warehouse), warehouse)


def _log_run(directory: Path, given: _Inputs, verdict: release.Verdict) -> None:
    """One line for each run of dbt, passed or not; a failed build's folder is replaced when the
    same inputs run again. Names and numbers only: no value of any row. `rebuild` marks a run
    beside a build that is there or was, by --rebuild or to make a pulled one whole."""
    banded = verdict.passed and bands.every(given.tables, over_builds=True)
    record = {
        "at": given.built_at.isoformat(timespec="seconds"),
        "who": who(),
        **run_url(),
        "build_id": directory.name.removesuffix(REBUILD),
        "outcome": "passed" if verdict.passed else "failed",
        "why": verdict.reason(),
        "models": verdict.models_built,
        "tests_passed": verdict.tests_passed,
        "warned": sorted(w["node"] for w in verdict.warnings),
        "commit": given.pinned["code"]["commit"],
        **({"not_judged": apart} if (apart := looked.outcomes(verdict.not_judged)) else {}),
        **({"unit_tests_left_out": len(units)} if (units := verdict.unit_tests_left_out) else {}),
        **({"bands": _banded(given, directory / kept.WAREHOUSE)} if banded else {}),
        **({"draft": True} if given.draft else {}),
        **({"rebuild": True} if directory.suffix == REBUILD else {}),
        **({"notes": dict(given.notes)} if given.notes else {}),
        timing.TOOK: _took(directory, given),
    }
    log = directory.parent / release.RUNS
    if verdict.passed and (slow := timing.slower(_took_before(log), record[timing.TOOK])):
        print(f"WARN {slow}", file=sys.stderr)
    append_record(log, record)


def _took(directory: Path, given: _Inputs) -> dict[str, Any]:
    """What a run cost. One that goes on from the build in use does other work than a whole one, and
    so does one that leaves a part out."""
    parts = ["goes on" if given.carried else "whole"]
    if given.staged and (out := given.staged.given.leave_out):
        parts.append(f"without {', '.join(sorted(out))}")
    return given.clock.took(steps.targets(given.project, directory), ", ".join(parts))


def _took_before(log: Path) -> list[dict[str, Any]]:
    """What the runs before cost that passed, as far as they say."""
    runs = read_records(log)
    return [
        run[timing.TOOK] for run in runs if run.get("outcome") == "passed" and timing.TOOK in run
    ]


def _run_new(directory: Path, given: _Inputs) -> BuildManifest:
    """Build these inputs in their folder. That of the build in use is never removed, as its
    warehouse may be open or be the only copy, and never holds a run that has not passed."""
    if release.latest_id(directory.parent) != directory.name:
        return _run(directory, given)
    if kept.only_served(directory):
        if why := earlier.unrepeatable(given.lake, given.pinned):
            print(f"{directory.name} is in use, and nothing changed. Here {why}", file=sys.stderr)
            return read_manifest(given.lake, directory.name)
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


def _broken(
    directory: Path, tables: Tables, quality: list[QualityResult], verdict: release.Verdict
) -> list[str]:
    """Each rule and promise that broke, in the contract's words, and the file that says in which
    rows."""
    if verdict.passed and not verdict.warnings:
        return []
    warehouse = directory / "warehouse.duckdb"
    # Of a run that passed there are none: dbt asked each, and one that only warns is a check.
    promises = [] if verdict.passed else broken_promises(tables, warehouse)
    broken = [*broken_checks(quality, tables), *((table, check) for table, check, _ in promises)]
    listed = broken_rows.write(directory, tables, broken, warehouse)
    said = failures(quality, tables, warehouse, promises)
    return [*said, f"The keys of the first rows that break them: {listed}"] if listed else said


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


def _by_carrying(given: _Inputs, build_id: str) -> str:
    """Which tables of a build that did not repeat had rows of the build before it."""
    carried = read_manifest(given.lake, build_id).carried
    if not (named := [name for name, said in carried.items() if said.get("from")]):
        return ""
    return (
        f" ({', '.join(named)} kept rows of an earlier build, and a row that is kept may depend on "
        "nothing but its input)"
    )


def _unlike(given: _Inputs, build_id: str, why: str, differs: list[str]) -> BuildFailed:
    """Log that a build did not repeat, so that no later one serves it unasked, and say so."""
    builds = given.lake / "builds"
    why = f"{why}{_by_carrying(given, build_id)}"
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
        among = kept.served(builds / passed.build_id).keys()
        old, new = ({n: t for n, t in side.items() if n in among} for side in (old, new))
    found = release.compare_tables(old, new)
    rows.add(
        {"tables": found},
        kept.tables_file(builds / passed.build_id),
        builds / f"{passed.build_id}.rebuild" / "warehouse.duckdb",
        {
            f"{t.schema}.{t.relation_name}": t
            for t in built(where_built(tables, builds / passed.build_id / kept.WAREHOUSE))
        },
        given.project.config.build.memory_limit,
    )

    def alike(change: Mapping[str, Any]) -> bool:
        past = change.get("past")
        if past is None:
            return bool(change["same"])
        kept_shape = change["rows"]["old"] == change["rows"]["new"]
        kept_shape &= not any(change["columns"].values())
        return kept_shape and not any(past.get(what) for what in ("gone", "changed", "ended"))

    return [name for name, change in found.items() if not alike(change)]


def _same_again(passed: BuildManifest, given: _Inputs) -> Path:
    """Build a passed build's inputs again, beside it, and compare the digests. The folder of the
    second build, whose tables are the same."""
    build_id = passed.build_id
    scratch = given.lake / "builds" / f"{build_id}.rebuild"
    try:
        again = _run(scratch, replace(given, in_full=True))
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
        shutil.copy2(directory / kept.SERVED, beside / kept.SERVED)
        shutil.copytree(directory / kept.TABLES, beside / kept.TABLES)
    # Whenever this is stopped, the folder is there whole or not at all, and then it is built again.
    with tempfile.TemporaryDirectory(dir=directory.parent, prefix=".pulled-") as old:
        directory.rename(Path(old) / directory.name)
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
    if current is None or not kept.is_here(builds / current):
        return None
    changes = build_diff(project, tables, lake, current, build_id)
    for line in release.told_empty(changes):
        print(f"WARN {line}", file=sys.stderr)
    _write_json(builds / build_id / "diff.json", changes)
    return changes


def _unproven(manifest: BuildManifest, asked: Collection[str]) -> dict[str, str]:
    """The tests that have to pass before this build is served and did not, as each ended: those
    that the project asks for now, and those it asked for then."""
    ended = {**dict.fromkeys(asked, "not asked for when it was built"), **manifest.servable}
    return {name: status for name, status in ended.items() if status != "pass"}


def _ended(tests: Mapping[str, str]) -> str:
    return ", ".join(f"{name} ({status})" for name, status in tests.items())


def _promote(
    project: Project,
    tables: Tables,
    lake: Path,
    manifest: BuildManifest,
    accept_shrink: str | None,
    draft: str | None = None,
) -> None:
    """Serve a build that passed, unless a served table shrank and nobody accepted it. `draft` is
    the owner's reason to serve one that was made as a draft."""
    builds, build_id = lake / "builds", manifest.build_id
    current = release.latest_id(builds)
    if current == build_id:
        return
    limit, served = project.config.build.shrink_limit, _allowed(tables)
    held, changes, lost = _untested(project, manifest, current), None, ""
    off: list[bands.Off] = []
    if held is None:
        changes = _since(project, tables, lake, current, build_id)
        off = _off(tables, builds, build_id)
        lost = _lost(changes, limit, served, off)
        held = _taken_back(project, tables, lake, manifest, current, lost)
    if held is None and current and changes is None:
        gone = f"LATEST names {current}, which is gone, so nothing could be compared"
        held = (
            gone,
            f"{build_id} passed its tests, but {gone}. Where a dataset keeps that one: covenant "
            f"pull --build {current}, and build again. "
            f"To serve it as it is: covenant rollback {build_id} --reason WHY",
        )
    # A draft that lost rows stays one, to be served once that is accepted. For all else the owner
    # names the build to `covenant rollback`, which takes no draft.
    stays = draft is not None and held is None
    accepted = sorted({one.band for one in off})
    if held is None and lost and accept_shrink is None:
        command = f"{project.config.build.command or 'covenant build'} --accept-shrink {build_id}"
        if draft is not None:
            command = f"covenant serve {build_id} --accept-shrink"
        held = (
            lost,
            f"{build_id} passed its tests, but LATEST stays on {current}: "
            f"{lost}. The limit is {limit:.0%} of a table's rows, or what its contract allows. "
            f"{_leave(changes)}"
            f"To see the rows: covenant diff {current} {build_id} --rows TABLE. "
            f"If that is right: {command} --reason WHY",
        )
    if held is not None:
        if not stays:
            release.hold(builds, build_id, held[0], bands=accepted)
        raise BuildHeld(build_id, held[1])
    action, reason = _how_served(changes, limit, served, (lost, accept_shrink, draft))
    release.serve(builds, build_id, action=action, reason=reason, bands=accepted)


def _lost(
    changes: Mapping[str, Any] | None,
    limit: float,
    served: release.Allowed,
    off: Collection[bands.Off],
) -> str:
    """Why somebody has to accept a build before it is served; empty if nobody has to."""
    shrunk = release.shrunk(changes, limit, served) if changes else ()
    return "; ".join([*shrunk, *(one.line for one in off)])


def _off(tables: Tables, builds: Path, build_id: str) -> list[bands.Off]:
    """What a band over builds holds this one for. What only warns is told here."""
    found = bands.judged(tables, builds, build_id)
    held = [one for one in found if one.severity == "error"]
    sys.stderr.writelines(f"WARN {one.line}\n" for one in found if one.severity != "error")
    return held


def _leave(changes: Mapping[str, Any] | None) -> str:
    """How a column that lost all it had is let through, now and later."""
    empty = (change.get("empty", {}) for change in (changes or {"tables": {}})["tables"].values())
    if not any(None in found.values() for found in empty):
        return ""
    return "A column that is to stay empty says why in its contract, under mayEmpty. "


# Why a build is not served: for the log, and as the owner is told, with what to do.
Held = tuple[str, str]


def _stays(current: str | None) -> str:
    return f"LATEST stays on {current}" if current else "nothing is served"


def _untested(project: Project, manifest: BuildManifest, current: str | None) -> Held | None:
    """What holds a build where a test of build.servable_if did not pass."""
    unproven = _unproven(manifest, project.config.build.servable_if)
    if not unproven:
        return None
    why = f"it is not served before these tests pass: {_ended(unproven)}"
    without = " ".join(f"--without {name}" for name in unproven)
    return why, (
        f"{_stays(current)}: {manifest.build_id} passed its rules, but {why} (build.servable_if). "
        "To serve it on this machine alone: "
        f"covenant rollback {manifest.build_id} {without} --reason WHY"
    )


def _taken_back(
    project: Project,
    tables: Tables,
    lake: Path,
    manifest: BuildManifest,
    current: str | None,
    lost: str,
) -> Held | None:
    """What holds a build with a table that a rollback took back."""
    barred, instead = _barred(project, tables, lake, manifest)
    if not barred:
        return None
    # The owner may serve it by its id, so what that would lose is said here or nowhere.
    why = f"{barred}. Next to {current}, {lost}" if lost else barred
    return why, (
        f"{_stays(current)}: {manifest.build_id} passed its tests, but {why}. {instead}: "
        f"covenant rollback {manifest.build_id} --reason WHY"
    )


def _how_served(
    changes: Mapping[str, Any] | None,
    limit: float,
    served: release.Allowed,
    given: tuple[str, str | None, str | None],
) -> tuple[str, str]:
    """The action and the words that the log gets. `given` is what the build lost, the owner's
    reason to accept that, and their reason for a draft."""
    lost, accept_shrink, draft = given
    if changes is None:
        alone = "no earlier build is here to compare with"
        print(f"N{alone[1:]}, so lost or changed rows would not show", file=sys.stderr)
        return _move(draft, f"passed its tests; {alone}")
    through = "; ".join(release.let_through(changes, limit, served))
    more = f" [let through: {through}]" if through else ""
    if lost:
        return "accept_shrink", f"{accept_shrink} [{lost}]{more}"
    return _move(draft, f"passed its tests{more}")


def _move(draft: str | None, why: str) -> tuple[str, str]:
    """How the log calls serving a build: `serve_draft` where it was one, with the owner's words."""
    if draft is None:
        return "serve", why
    return "serve_draft", f"{draft} [{why}]"


@contextmanager
def one_at_a_time(lake: Path) -> Iterator[int]:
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


def _keeps_builds(project: Project) -> bool:
    """Whether a dataset keeps the served tables, so that a lake without a build has one to pull."""
    remote = project.config.remote
    return remote is not None and any(held.served for held in remote.datasets.values())


def _check_asked(accept_shrink: str | None, accept_id: str | None, draft: str | None) -> None:
    if (accept_shrink, accept_id) != (None, None) and not (
        accept_id and (accept_shrink or "").strip()
    ):
        raise ValueError(
            "a build is accepted by its id and with a reason; give both accept_id and accept_shrink"
        )
    if draft is not None and (accept_shrink or not draft.strip()):
        raise ValueError(
            "a draft is made with a reason, and what it lost is accepted when it is served"
        )


def _noted(notes: Mapping[str, Any]) -> dict[str, Any]:
    """The notes as the log will have them. What it can't hold is refused before dbt has run."""
    try:
        return dict(json.loads(json.dumps(dict(notes), allow_nan=False)))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"notes can't be written as JSON: {exc}") from None


def build(
    project: Project,
    lake: Path | None = None,
    now: datetime | None = None,
    *,
    rebuild: bool = False,
    accept_shrink: str | None = None,
    accept_id: str | None = None,
    staged: Staged | None = None,
    draft: str | None = None,
    notes: Mapping[str, Any] | None = None,
) -> BuildManifest:
    """Build (or reuse) the warehouse for the lake's current inputs and serve it.

    `staged` names the files of a project that loads its own (staged.py), which are then the inputs.
    `rebuild` builds the inputs once more and checks the result is the same.
    `accept_shrink` is the owner's reason to serve a build in which a served table lost more rows
    than the shrink guard allows. `accept_id` is the build that reason was given for, as the
    refusal named it: another build may have lost something else, so it is not made. The two go
    together.
    `draft` says what a build is for that is to be looked at first: it is logged and not served,
    and `serve` serves it.
    `notes` are kept with the run and the build, and are no part of its id.
    """
    _check_asked(accept_shrink, accept_id, draft)
    noted = _noted(notes or {})
    lake, tables = lake or project.lake(), _checked(project, staged)
    builds = lake / "builds"
    with one_at_a_time(lake) as lock:
        if elsewhere := only_into.refusal(project, lake):
            raise BuildFailed(elsewhere)
        if lost := release.lost(builds, alone=draft is not None or not _keeps_builds(project)):
            raise BuildFailed(lost)
        try:
            given = _pinned(project, tables, lake, now, lock, staged)
            given = replace(given, notes=noted, draft=draft is not None)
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
        _say_old_sources(given, builds / build_id)
        if draft is None:
            _promote(project, tables, lake, manifest, accept_shrink)
        elif release.latest_id(builds) != build_id:
            _since(project, tables, lake, release.latest_id(builds), build_id)
            release.draft(builds, build_id, draft)
    return manifest


def _say_old_sources(given: _Inputs, directory: Path) -> None:
    """Warn of each source whose newest load was refused, so that an older one was read."""
    project = given.project
    catalog = load_catalog(project) if project.config.catalog else {}
    found = old_sources.lines(
        given.lake,
        directory,
        given.loads,
        served_tables(given.tables),
        given.built_at,
        {name for name, source in catalog.items() if source.access != "public"},
    )
    for line in old_sources.say(directory, found):
        print(f"WARN {line}", file=sys.stderr)


def serve(
    project: Project,
    build_id: str,
    reason: str,
    lake: Path | None = None,
    *,
    accept_shrink: bool = False,
) -> BuildManifest:
    """Serve a draft, once the guard has judged it as any other build. It was looked at next to the
    build in use then, so it is refused if LATEST has moved since. One that is served already stays
    so, and what came after it may be tried again."""
    lake, tables = lake or project.lake(), load_tables(project)
    builds = lake / "builds"
    manifest = read_manifest(lake, build_id)
    with one_at_a_time(lake):
        if lost := release.lost(builds, alone=True):
            raise ValueError(lost)
        current = release.latest_id(builds)
        if current == build_id:
            return manifest
        entry = release.is_draft(builds, build_id)
        if entry is None:
            raise ValueError(
                f"{build_id} is no draft. A build that was held, or served before: covenant "
                f"rollback {build_id} --reason WHY"
            )
        if entry["from"] != current:
            raise ValueError(
                f"{build_id} was made next to {entry['from'] or 'no build'}, and {current} is in "
                "use now, so what it would change was never looked at. Build the draft again"
            )
        _whole_warehouse(lake, manifest)
        accepted = reason if accept_shrink else None
        _promote(project, tables, lake, manifest, accepted, draft=reason)
    return manifest


def previous(lake: Path, asked: Collection[str], bring: Callable[[str], None]) -> str:
    """The build to go back to: the newest that was in use before this one and may be served.
    `bring` has it here, or raises."""
    passed_over = []
    for build_id in release.earlier(lake / "builds"):
        try:
            bring(build_id)
            why = _amiss(lake, read_manifest(lake, build_id), asked)
        except kept.NotKept:
            why = "of which no copy is kept"
        if not why:
            return build_id
        passed_over.append(f"{build_id}, {why}")
        print(f"Passed over: {passed_over[-1]}", file=sys.stderr)
    more = f". Passed over: {'; '.join(passed_over)}" if passed_over else ""
    raise ValueError(f"no build was in use before this one that can be served again{more}")


def _amiss(lake: Path, manifest: BuildManifest, asked: Collection[str]) -> str:
    """Why an earlier build is not one to go back to unasked; empty if it is."""
    if unproven := _unproven(manifest, asked):
        return f"without {_ended(unproven)}"
    for source, loads in manifest.inputs.items():
        if aside := {e.dataset_version for e in loads} & store.rejected(lake, source).keys():
            return f"with a file of {source} that was set aside since: {min(aside)}"
    return ""


def is_here(lake: Path, build_id: str) -> None:
    if not kept.is_here(lake / "builds" / build_id):
        raise ValueError(
            f"{build_id} is not here: covenant pull --build {build_id}. If the dataset has no copy "
            "of it: covenant pull --build previous, which names the one before it, and then "
            "covenant rollback with that id"
        )


def reexport(lake: Path, reason: str) -> str:
    """Log that the build in use is served once more, so that a push writes its exports again."""
    with one_at_a_time(lake):
        found = latest_build(lake)
        if found is None:
            raise ValueError("no build is in use yet")
        _whole_warehouse(lake, found[0])
        release.serve(lake / "builds", found[0].build_id, action="reexport", reason=reason)
        return found[0].build_id


def _whole_warehouse(lake: Path, manifest: BuildManifest, memory_limit: str = "6GB") -> None:
    """Refuse a build whose warehouse, or whose copy of what it served, is not as it was."""
    if kept.only_served(lake / "builds" / manifest.build_id):
        return kept.check(lake / "builds" / manifest.build_id, memory_limit)
    warehouse = lake / "builds" / manifest.build_id / "warehouse.duckdb"
    if not warehouse.is_file() or file_sha256(warehouse) != manifest.warehouse_sha256:
        raise ValueError(
            f"the warehouse of {manifest.build_id} differs from the one its build recorded, or is "
            f"gone. Move {warehouse.parent} elsewhere; the same inputs build it anew"
        )


def _format(path: Path) -> int:
    try:
        return int(json.loads(path.read_bytes()).get("format", 1))
    except (ValueError, AttributeError, TypeError):
        return 1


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
        if (written := _format(path)) > FORMAT:
            raise ManifestNewer(
                f"{path} was written by a newer covenant (format {written}, and this one reads "
                f"{FORMAT}); raise covenant here to the version that built it"
            ) from None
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
    hashes = ((manifest.pinned or {}).get("staged") or {}).get("attached") or {}
    if hashes != {name: document_hash(held) for name, held in manifest.attached.items()}:
        raise ValueError(
            f"a document that {build_id} was given is not the one its id was made from, so the "
            "manifest was changed after it was written"
        )
    return manifest


def latest_build(lake: Path) -> tuple[BuildManifest, Path] | None:
    """The build LATEST names and the file its tables are read from, or None before the first build:
    its warehouse, or the copy of what it served where a pull brought it."""
    build_id = release.latest_id(lake / "builds")
    if build_id is None:
        return None
    if not re.fullmatch(BUILD_ID, build_id):
        raise ValueError("builds/LATEST does not name a build")
    manifest = read_manifest(lake, build_id)
    return manifest, kept.tables_file(lake / "builds" / build_id)


def rollback(
    lake: Path,
    build_id: str,
    reason: str,
    tables: Tables | None = None,
    *,
    asked: Collection[str] = (),
    without: Collection[str] = (),
) -> BuildManifest:
    """Serve an earlier build that passed, once its warehouse is the one it recorded. The log keeps
    the digests of both builds' tables, so what was left stays out when its folder is deleted. The
    build in use can be named to keep it though it did not repeat.

    `tables`, where the contracts can be read, name the served views that an older covenant kept no
    digest of. `asked` are the tests that the project wants passed before a build is served, and
    `without` those that the owner does without this once, which the log names."""
    builds = lake / "builds"
    manifest = read_manifest(lake, build_id)
    log = release.serving_log(builds)
    # Where the log went on without LATEST, this says which of the two is right.
    settled = release.latest_id(builds) == build_id == (release.in_use(log) or build_id)
    if settled and not release.differed(builds, build_id):
        raise ValueError(f"{build_id} is already the build LATEST names")
    if release.is_draft(builds, build_id) and not without:
        raise ValueError(
            f"{build_id} is a draft that was never served: covenant serve {build_id} --reason WHY"
        )
    unproven = _unproven(manifest, asked)
    if left_over := {name: s for name, s in unproven.items() if name not in without}:
        raise ValueError(
            f"{build_id} can't be served before these tests pass: {_ended(left_over)}. To serve "
            "it on this machine alone, name each: --without TEST"
        )
    if unknown := {*without} - unproven.keys():
        raise ValueError(f"nothing is done without {', '.join(sorted(unknown))}: it is not amiss")
    _whole_warehouse(lake, manifest)
    with one_at_a_time(lake):
        left = release.latest_id(builds)
        held = {name: _held(lake, name, tables or {}) for name in (left, build_id) if name}
        unknown = served_tables(tables or {}).keys() - held[left].keys() if left else set()
        if left and (unknown or not held[left]):
            print(
                f"The log keeps no digest of {', '.join(sorted(unknown)) or 'any table'} in "
                f"{left}, so another build that gives the same there would be served",
                file=sys.stderr,
            )
        release.serve(
            builds, build_id, action="rollback", reason=reason, tables=held, without=unproven
        )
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
    old, new = _pair(builds, old, new)
    sides = (_side(tables, lake, old), _side(tables, lake, new))
    files = (kept.tables_file(builds / old), kept.tables_file(builds / new))
    if any(kept.only_served(builds / build_id) for build_id in (old, new)):
        # Only what is served was kept of one of them, so nothing else can be compared.
        for side in sides:
            among = served_tables(tables).keys()
            side["tables"] = {n: found for n, found in side["tables"].items() if n in among}
    for side in sides:  # what was read of the build before, which differs each time
        its_own = {
            n: t for n, t in side["tables"].items() if n.partition(".")[0] != EARLIER.schema_
        }
        side["tables"] = its_own
    changes = release.diff(*sides)
    placed = where_built(tables, builds / new / kept.WAREHOUSE)
    # Of a table that is never copied, only the number of its rows can be compared.
    there = kept.held(files[0]) & kept.held(files[1])
    rows.add(
        changes,
        *files,
        {name: table for name, table in served_tables(tables).items() if name in there},
        project.config.build.memory_limit,
        taken_out.of(placed, read_manifest(lake, new).may_take),
    )
    _emptied(changes, tables, project.config.build.fill_limit, sides[1]["tables"])
    models = {t.model_name: t for t in built(placed)}
    # Another list in Git is as much the project's own doing as another contract.
    lists = seeds.edited(tables, *(_files(lake, build_id) for build_id in (old, new)))
    edited = {*changes["contracts"]["added"], *changes["contracts"]["changed"], *lists}
    by = lineage.explained(
        builds / old / "dbt",
        builds / new / "dbt",
        models,
        {name: t.id for name, t in models.items() if t.id in edited},
        refilled={t.model_name for t in models.values() if t.id in lists},
        settings_too=_other_settings(lake, old, new),
    )
    for name, contracts in by.items():
        table = f"{models[name].schema}.{models[name].relation_name}"
        if table in changes["tables"]:
            changes["tables"][table]["by"] = contracts
    return changes


def list_moved(
    project: Project,
    tables: Tables,
    lake: Path,
    table: str,
    target: Path,
    old: str | None = None,
    new: str | None = None,
) -> list[str]:
    """Write the rows of one table that two builds hold otherwise (moved.py), and give its key.
    The builds are those that `build_diff` would compare."""
    old, new = _pair(lake / "builds", old, new)
    placed = where_built(tables, lake / "builds" / new / kept.WAREHOUSE)
    contract = {f"{t.schema}.{t.relation_name}": t for t in built(placed)}.get(table)
    if contract is None:
        raise ValueError(f"no contract promises {table}; name a table as covenant diff does")
    # As build_diff has it: a column is left out once both builds expected it to move.
    sides = (_side(tables, lake, build_id)["tables"].get(table, {}) for build_id in (old, new))
    apart = set.intersection(*({*side.get("expected", ())} for side in sides))
    key = [c.name for c in contract.key]
    before, after = (kept.tables_file(lake / "builds" / build_id) for build_id in (old, new))
    limit = project.config.build.memory_limit
    moved.write(before, after, table, key, target, apart=apart, memory_limit=limit)
    return key


def _pair(builds: Path, old: str | None, new: str | None) -> tuple[str, str]:
    new = new or release.latest_id(builds)
    old = old or (release.replaced_by(builds, new) if new else None)
    if not (old and new):
        raise ValueError("need two builds to compare; name them, or serve a second build first")
    return old, new


def _settings(project: Project) -> str:
    """The hash of what dbt_project.yml and vars.yml have dbt fill into the SQL. The rest of the
    former, such as its version, makes no table otherwise."""
    text = (project.dbt_dir / "dbt_project.yml").read_text(encoding="utf-8")
    said = {part: (yaml.safe_load(text) or {}).get(part) for part in ("vars", "models", "seeds")}
    said["vars"] = dbt_variables(project.dbt_dir, said) or said["vars"]
    try:
        held = json.dumps(said, sort_keys=True, default=str)
        if not build_manifest.keyed_by_text(said):
            held = repr(said)
    except (TypeError, ValueError):  # keys of several types, or a value that holds itself
        held = repr(said)
    return hashlib.sha256(held.encode()).hexdigest()


def _files(lake: Path, build_id: str) -> dict[str, str]:
    return dict((read_manifest(lake, build_id).pinned or {}).get("files") or {})


def _other_settings(lake: Path, old: str, new: str) -> bool:
    """Whether two builds were made with other settings, as far as both wrote them down."""
    then, now = (read_manifest(lake, build_id).settings for build_id in (old, new))
    return None not in (then, now) and then != now


def keep_served(project: Project, lake: Path) -> None:
    """Write the served tables of the build in use beside it, and of those that wait for the owner,
    for a dataset to keep (kept.py)."""
    builds = lake / "builds"
    found = latest_build(lake)
    limit, never = project.config.build.memory_limit, never_copied_now(load_tables(project))
    if found is not None:
        kept.leave_out(builds / found[0].build_id, never)
        kept.write(builds / found[0].build_id, limit)
        kept.write_incremental(builds / found[0].build_id, limit)
    for directory in (builds / build_id for build_id in release.waiting(builds)):
        if not kept.is_here(directory):
            continue
        kept.leave_out(directory, never)
        try:
            kept.write(directory, limit)
        except ValueError as exc:  # no reason to send nothing at all
            print(f"{directory.name} can be served on this machine alone: {exc}", file=sys.stderr)
