"""The `covenant` command.

covenant init NAME             start a project here: config, a source, contracts, dbt
covenant draft                 a first contract from a publisher's CSVW metadata
covenant generate              write the dbt models, tests and macros from the contracts
covenant check                 contracts, layers, products, generated files and skills
covenant ingest SOURCE         bring a source's files into the lake
covenant build                 build, test and serve the warehouse
covenant diff | rollback       compare two builds, serve an earlier one
covenant serve BUILD           serve a draft, or write the exports of LATEST once more
covenant gate                  judge a dbt run made without `covenant build`
covenant push | pull           keep the lake in private datasets off this machine
covenant status                what the lake holds, what is missing, what is served
covenant versions --base REF   every changed contract carries the version bump it needs
covenant skills                the skills for coding agents are here and current
covenant lint                  the code gates: complexity, types, sprawl, copies and the rest
"""

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from covenant import __version__
from covenant.project import Project

DESCRIPTION = "Data contracts in, a tested DuckDB warehouse out."

if TYPE_CHECKING:
    from covenant.build.run import BuildManifest
    from covenant.contracts import Tables
    from covenant.lake.sources import Context


def _project(args: argparse.Namespace) -> Project:
    return Project.load(args.root, args.config)


def _say(lines: list[str]) -> None:
    for line in lines:
        print(line, file=sys.stderr)


def _init(args: argparse.Namespace) -> int:
    from covenant.scaffold import scaffold

    written = scaffold(Path(args.root), args.name)
    print("\n".join(f"wrote {name}" for name in written))
    print(
        "Next:\n  uv sync\n"
        "  uv run covenant ingest shop-orders 2026-01 --file sample/2026-01.csv\n"
        "  uv run covenant build\n"
        "Keep lake/, transform/target/ and transform/logs/ out of Git."
    )
    return 0


def _draft(args: argparse.Namespace) -> int:
    import yaml

    from covenant.csvw import draft

    metadata = json.loads(args.metadata.read_text(encoding="utf-8"))
    drafted = draft(metadata, args.member, args.contract, args.source, args.date_format)
    print(yaml.safe_dump(drafted, sort_keys=False, width=100, allow_unicode=True), end="")
    return 0


def _generate(args: argparse.Namespace) -> int:
    from covenant import latency
    from covenant.contracts import load_tables, not_run
    from covenant.generate import generate, sync

    project = _project(args)
    tables = load_tables(project)
    drift = sync(project, tables, generate(project, tables), not args.check, args.adopt)
    verb = "out of date" if args.check else "changed"
    print(f"{len(tables)} tables; {len(drift)} generated files {verb}")
    _say([f"  {name}" for name in drift])
    if skipped := not_run(tables):
        print(f"{len(skipped)} rules of type custom or text are not run by covenant")
    if told := latency.for_people(tables):
        print(f"No check holds these levels of service (slaProperties): {', '.join(told)}")
    return int(args.check and bool(drift))


def _check(args: argparse.Namespace) -> int:
    from covenant import arrow, enforcers, environment, roads, rounding, skills_sync, untested
    from covenant.contracts import left_out, load_tables
    from covenant.generate import generate, sync
    from covenant.lake.reading import never_read
    from covenant.lake.remote import configured
    from covenant.lake.sources import adapter_type, load_catalog
    from covenant.layers import Medallion
    from covenant.products import load_products

    project = _project(args)
    tables = load_tables(project)
    drift = sync(project, tables, generate(project, tables), write=False)
    products = load_products(project, tables)
    problems = [f"{name} is out of date; run covenant generate" for name in drift]
    problems += environment.problems(project.root) + enforcers.problems(project)
    warned = []
    for judge in (roads, untested):
        refused, warnings = judge.told(project, tables)
        problems += refused
        warned += warnings
    differ, unjudged = arrow.compared(project)
    problems += differ
    if project.config.catalog:
        catalog = load_catalog(project)
        wanted = {t.custom("catalogSource") for t in tables.values() if t.reads_text}
        problems += [f"no catalog source is named {name}" for name in sorted(wanted - set(catalog))]
        problems += never_read(catalog, tables)
        if project.config.remote:
            configured(project)
        excused = set(project.config.uncontracted_sources)
        idle = {name for name in catalog if adapter_type(catalog[name]).read_by_builds} - wanted
        problems += [f"no raw contract reads {name}" for name in sorted(idle - excused)]
        problems += [
            f"uncontracted_sources excuses {name}, which needs no excuse"
            for name in sorted(excused - idle)
        ]
    if skills_sync.installed(project.root):
        stale = skills_sync.sync(project.root, write=False)
        problems += [f"{name} is out of date; run covenant skills --write" for name in stale]
    if none := left_out(project):
        print(f"Not checked, since these are no tables: {', '.join(none)}")
    if unjudged:
        print(f"Not compared with the Arrow schemas: {'; '.join(unjudged)}")
    _say([f"WARN {line}" for line in warned])
    _say([f"WARN {line}" for line in Medallion(project, tables).past_the_models()])
    _say([f"WARN {line}" for line in rounding.by_hand(project)])
    _say([f"FAIL {line}" for line in problems])
    if not problems:
        print(f"{len(tables)} tables and {len(products)} products hold")
    return int(bool(problems))


def _versions(args: argparse.Namespace) -> int:
    from covenant.versions import check

    found = check(_project(args), args.base)
    _say([f"FAIL {line}" for line in found])
    if not found:
        print("every changed contract carries the version bump it needs")
    return int(bool(found))


def _skills(args: argparse.Namespace) -> int:
    from covenant.skills_sync import sync

    drift = sync(_project(args).root, args.write)
    print(f"{len(drift)} skill files {'written' if args.write else 'out of date'}")
    _say([f"  {name}" for name in drift])
    return int(not args.write and bool(drift))


def _ingest(args: argparse.Namespace) -> int:
    from covenant.contracts import load_tables
    from covenant.lake import ingest
    from covenant.lake.sources import context, load_catalog

    project = _project(args)
    catalog = load_catalog(project)
    if args.source not in catalog:
        raise ValueError(f"unknown source; the catalog has {', '.join(catalog)}")
    _refuse_unused(args)
    given = context(project, catalog[args.source], load_tables(project))
    if args.reject is not None or args.restore is not None:
        _decide(given, args)
    elif args.reparse is not None:
        print(ingest.summary(ingest.reparse(given, args.reparse, args.accept_drop)))
    elif args.file:
        if len(args.items) != 1:
            raise ValueError("--file takes the one period it holds: ingest SOURCE PERIOD --file F")
        print(ingest.summary(ingest.load_file(given, args.items[0], args.file)))
    else:
        _fetch(given, args)
    return 0


# What each way of `covenant ingest` reads beside the source; the last is a plain load.
_READS = {
    "reject": {"reason"},
    "restore": {"reason"},
    "reparse": {"accept_drop"},
    "file": {"items"},
    "list": set(),
    "new": {"start", "end", "since"},
    "": {"items", "start", "end", "since"},
}


def _refuse_unused(args: argparse.Namespace) -> None:
    """An option nothing would act on is refused, not dropped."""
    said = {name for name, value in vars(args).items() if value not in (None, False, [])}
    way = next((name for name in _READS if name in said), "")
    if unused := sorted(set().union(*_READS.values()) & said - _READS[way]):
        names = ", ".join(f"--{name.replace('_', '-')}" for name in unused)
        named = names.replace("--items", "a named period")
        raise ValueError(f"{named} does nothing {f'with --{way}' if way else 'by itself'}")


def _decide(given: "Context", args: argparse.Namespace) -> None:
    """Set an accepted file aside, or take it back."""
    from covenant.lake import store
    from covenant.lake.sources import adapter_type

    action = "restore" if args.reject is None else "reject"
    version, reason = args.reject or args.restore or "", args.reason or ""
    model = adapter_type(given.source).manifest
    entry = store.decide(given.lake, args.source, version, action, reason, model)
    print(json.dumps(entry, sort_keys=True))


def _fetch(given: "Context", args: argparse.Namespace) -> None:
    """List what the publisher has, or load what was asked for."""
    import httpx

    from covenant.lake import ingest
    from covenant.lake.sources import Asked

    with httpx.Client(timeout=60) as client:
        if args.list:
            print("\n".join(ingest.listed(given, client)))
            return
        load = ingest.run_new if args.new else ingest.run
        refused = load(given, Asked(tuple(args.items), args.start, args.end, args.since), client)
    if refused:
        raise ValueError(f"{refused} load(s) were refused and have no manifest")


def _build(args: argparse.Namespace) -> int:
    from covenant import broken_rows
    from covenant.build import release
    from covenant.build.carry import describe
    from covenant.build.run import BuildFailed, BuildHeld, build

    if args.accept_shrink and not (args.reason or "").strip():
        raise ValueError("--accept-shrink needs --reason")
    project = _project(args)
    if own := project.config.build.command:
        raise ValueError(f"this project builds with `{own}`, which checks more; run that")

    def show(build_id: str) -> None:
        path = project.lake() / "builds" / build_id / "diff.json"
        if path.is_file():
            print("\n".join(release.describe(json.loads(path.read_text()))))

    started = datetime.now(UTC)
    try:
        accept = args.reason if args.accept_shrink else None
        manifest = build(
            project,
            rebuild=args.rebuild,
            accept_shrink=accept,
            accept_id=args.accept_shrink,
            draft=args.draft,
        )
    except BuildHeld as exc:
        show(exc.build_id)
        _say([f"Held: {exc}"])
        return 1
    except BuildFailed as exc:
        _say([f"Refused: {exc}"])
        return 1
    show(manifest.build_id)
    outputs = manifest.outputs or {}
    made = "Built the draft" if args.draft else "Built"
    print(f"{made} {manifest.build_id}; output digest {outputs.get('sha256')}")
    if args.rebuild:
        print(f"Built twice from these inputs: all {len(outputs['tables'])} tables are the same")
    print("".join(f"  {line}\n" for line in describe(manifest.carried)), end="")
    judged = [r for r in manifest.quality if not r.reported]
    warned = [r for r in judged if r.status == "warn"]
    print(f"{len(judged)} quality rules, {len(warned)} warned")
    print("\n".join(f"  {r.contract}.{r.rule}: {r.shown} ({r.condition})" for r in warned))
    if (listed := project.lake() / "builds" / manifest.build_id / broken_rows.FILE).is_file():
        print(f"  The keys of the first rows that break them: {listed}")
    unread = Counter(r.contract for r in judged if r.status == "no_data")
    nothing = "for want of rows, or of enough steps before the newest"
    _say([f"{name}: {n} rules judged nothing, {nothing}" for name, n in unread.items()])
    if told := [r for r in manifest.quality if r.reported]:
        print(f"{len(told)} more only report, {sum(r.broken for r in told)} of them broken")
    if units := manifest.unit_tests_left_out:
        print(f"{len(units)} unit tests of dbt were left out (build.unit_tests)")
    return _late(project, manifest, started)


def _late(project: Project, made: "BuildManifest", started: datetime) -> int:
    """A build of the same files is not made again, and grows older all the same."""
    from covenant.build.kept import tables_file
    from covenant.contracts import load_tables
    from covenant.quality import late

    if made.built_at >= started:
        return 0  # its own checks have just asked
    found = late(tables_file(project.lake() / "builds" / made.build_id), load_tables(project))
    _say([f"LATE {line}" for _, line in found])
    return int(any(severity == "error" for severity, _ in found))


def _diff(args: argparse.Namespace) -> int:
    from covenant.build import release
    from covenant.build.run import build_diff
    from covenant.contracts import load_tables

    project = _project(args)
    tables = load_tables(project)
    if args.against:
        from covenant.build.replay import against

        if args.new or args.out or args.rows or args.warehouses:
            raise ValueError("--against takes only an optional build id")
        report = against(project, tables, args.against, args.old, args.staged_from)
        print(json.dumps(report, indent=2))
        return 0 if report["same"] else 1
    if args.staged_from:
        raise ValueError("--staged-from needs --against")
    if args.warehouses:
        from covenant.build.compare import warehouses

        if args.rows or args.out or args.old or args.new:
            raise ValueError("--warehouses takes two files alone")
        keys = {(t.schema, t.model_name): [c.name for c in t.key] for t in tables.values()}
        old, new = args.warehouses
        report = warehouses(
            old, new, keys, project.config.build.memory_limit, project.config.build.diff_exclude
        )
        print(json.dumps(report, indent=2))
        return 0 if report["same"] else 1
    lake = project.lake()
    if args.rows:
        return _diff_rows(args, project, tables, lake)
    if args.out:
        raise ValueError("--out goes with --rows TABLE")
    changes = build_diff(project, tables, lake, args.old, args.new)
    print("\n".join(release.describe(changes)))
    return 0


def _diff_rows(args: argparse.Namespace, project: Project, tables: "Tables", lake: Path) -> int:
    from covenant.build import moved
    from covenant.build.run import list_moved

    with TemporaryDirectory(dir=lake) as folder:
        target = args.out or Path(folder) / "moved.parquet"
        key = list_moved(project, tables, lake, args.rows, target, args.old, args.new)
        print("\n".join([args.rows, *moved.describe(target, key)]))
    return 0


def _rollback(args: argparse.Namespace) -> int:
    from covenant.build.run import is_here, previous, rollback
    from covenant.contracts import load_tables

    project = _project(args)
    lake, asked = project.lake(), project.config.build.servable_if
    build_id = args.build_id
    if build_id == "previous":
        build_id = previous(lake, asked, partial(is_here, lake))
    try:
        tables = load_tables(project)
    except ValueError:
        tables = None  # a contract that cannot be read is no reason to stay on a bad build
    rollback(lake, build_id, args.reason, tables, asked=asked, without=args.without)
    print(f"LATEST now names {build_id}")
    return 0


def _serve(args: argparse.Namespace) -> int:
    from covenant.build.run import BuildHeld, reexport, serve

    if args.build_id == "LATEST":
        print(f"{reexport(_project(args).lake(), args.reason)} goes out again with the next push")
        return 0
    try:
        serve(_project(args), args.build_id, args.reason, accept_shrink=args.accept_shrink)
    except BuildHeld as exc:
        _say([f"Held: {exc}"])
        return 1
    print(f"LATEST names {args.build_id}")
    return 0


def _warehouse(named: Path | None) -> Path | None:
    """The database that a dbt run built, as far as somebody says where it is."""
    given = named or Path(os.environ.get("COVENANT_WAREHOUSE") or "none")
    if named and not named.is_file():
        raise ValueError(f"no database at {named}")
    return given if given.is_file() else None


def _gate(args: argparse.Namespace) -> int:
    from covenant.build import looked, release
    from covenant.build.manifest import not_as_read
    from covenant.contracts import load_tables
    from covenant.generate import generate, sync
    from covenant.project import read_yaml
    from covenant.quality import built, expected_tests, hides_values

    project = _project(args)
    tables = load_tables(project)
    files = generate(project, tables)
    if drift := sync(project, tables, files, write=False):
        raise ValueError(
            f"the dbt files differ from the contracts ({', '.join(drift)}), so a run of them says "
            "nothing about these; run covenant generate, then dbt, then this again"
        )
    target = args.target or project.dbt_dir / "target"
    name = str(read_yaml(project.dbt_dir / "dbt_project.yml").get("name"))
    build = project.config.build
    verdict = release.judge(
        target,
        expected_tests(tables),
        models=[t.model_name for t in built(tables) if not t.reports_only],
        project=name,
        report_only=build.report_only,
        reports=[t.model_name for t in built(tables) if t.reports_only],
        never_stored=[t.model_name for t in built(tables) if t.is_ephemeral],
        unit_tests=build.unit_tests,
        hidden=hides_values(tables),
        asking=looked.Asking(_warehouse(args.warehouse), build.may_skip),
    )
    if verdict.passed and (other := not_as_read(target, files)):
        verdict.incomplete.append(
            f"dbt ran on other files than these are now ({', '.join(other)}); run dbt again"
        )
    print(f"{verdict.models_built} models built, {verdict.tests_passed} tests passed")
    _say([f"  warning: {w['node']}: {w['message']}" for w in verdict.warnings])
    _say(looked.told(verdict.not_judged))
    if not verdict.passed:
        _say([f"HOLD {verdict.reason()}"])
    return int(not verdict.passed)


def _lint(args: argparse.Namespace) -> int:
    from covenant import lint

    root = Path(args.root).resolve()
    if args.config:
        if args.fix or args.accept_new:
            raise ValueError("--fix and --accept-new act on every project: leave --config out")
        return lint.run_on(root, args.config, args.gates)
    lint.prepare(root, args.gates, args.fix, args.accept_new)
    return lint.run(root, args.gates)


def _remote(args: argparse.Namespace) -> int:
    from covenant.lake.remote import bring, run

    project = _project(args)
    if args.command == "pull" and args.build:
        print(f"Here to go back to: {bring(project, project.lake(), args.build)}")
        return 0
    if args.command == "pull" and args.newer:
        return _newer(project, args.datasets)
    if_there = args.command == "pull" and args.if_there
    for line in run(project, project.lake(), args.command, args.datasets, if_there=if_there):
        print(line)
    return 0


def _newer(project: Project, datasets: list[str]) -> int:
    from covenant.lake.follow import Following

    if datasets:
        raise ValueError("--newer asks the dataset with served: true, so it takes no name")
    state = Following(project).look()
    print(f"In use here: {state.build_id or 'no build'}")
    if state.problem:
        _say([f"Nothing newer was taken: {state.problem}"])
    return int(state.problem is not None)


def _status(args: argparse.Namespace) -> int:
    from covenant.adapters.periods import today
    from covenant.status import lines

    found = lines(_project(args), today())
    print("\n".join(found))
    return int(args.check and any("  PROBLEM " in line or ", LATE (" in line for line in found))


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="covenant", description=DESCRIPTION)
    top.add_argument("--version", action="version", version=__version__)
    top.add_argument("--root", default=".", help="the project's folder (default: this one)")
    top.add_argument("--config", type=Path, help="another file than <root>/covenant.yaml")
    commands = top.add_subparsers(dest="command", required=True)

    def add(
        name: str, run: Callable[[argparse.Namespace], int], text: str
    ) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=text, description=text)
        command.set_defaults(run=run)
        return command

    c = add(
        "init",
        _init,
        "Start a project in this folder: config, an example source, contracts and dbt",
    )
    c.add_argument("name", help="snake_case name of the project")
    c = add("draft", _draft, "Print a draft raw contract from a publisher's CSVW metadata")
    c.add_argument("metadata", type=Path, help="the CSVW metadata, a JSON file")
    c.add_argument("member", help="the table, by the file name the metadata lists it under")
    c.add_argument("contract", help="the contract's id, in snake_case")
    c.add_argument("source", help="the catalog source it reads")
    c.add_argument("--date-format", default="%Y-%m-%d", help="how its dates are written")
    c = add("generate", _generate, "Write the dbt project's files from the contracts")
    c.add_argument("--check", action="store_true", help="only say what is out of date; exit 1")
    c.add_argument(
        "--adopt", action="store_true", help="replace files an earlier generator left in place"
    )
    add("check", _check, "Check contracts, layers, products, generated files and skills")
    c = add("versions", _versions, "Check that every changed contract has the bump it needs")
    c.add_argument("--base", required=True, help="the git ref to compare with")
    c = add("skills", _skills, "Compare .claude/skills with the packaged ones")
    c.add_argument("--write", action="store_true", help="install or update them")

    c = add("ingest", _ingest, "Bring a source's files into the lake")
    c.add_argument("source", help="a catalog source")
    c.add_argument("items", nargs="*", help="periods or file names (default: all not yet held)")
    c.add_argument("--start", type=date.fromisoformat, help="first day")
    c.add_argument("--end", type=date.fromisoformat, help="last day")
    c.add_argument("--since", type=date.fromisoformat, help="first day to look for what is missing")
    way = c.add_mutually_exclusive_group()
    way.add_argument("--list", action="store_true", help="print the files the index lists")
    way.add_argument("--new", action="store_true", help="fetch every listed file not yet held")
    way.add_argument("--file", type=Path, help="load a file on this machine as that period")
    way.add_argument("--reparse", metavar="LOAD", help="check a landed load again, offline")
    way.add_argument("--reject", metavar="VERSION", help="set an accepted file aside")
    way.add_argument("--restore", metavar="VERSION", help="take back a --reject")
    c.add_argument("--accept-drop", metavar="WHY", help="with --reparse: take a smaller load")
    c.add_argument("--reason", help="with --reject or --restore: why, for the record")

    c = add("build", _build, "Build, test and serve the warehouse")
    c.add_argument(
        "--rebuild", action="store_true", help="build twice, and check that every table repeats"
    )
    c.add_argument(
        "--accept-shrink",
        metavar="BUILD",
        help="serve this held build although rows or values went",
    )
    c.add_argument("--reason", help="why, for the serving log")
    c.add_argument("--draft", metavar="WHY", help="build and log it, and don't serve it yet")
    c = add("serve", _serve, "Serve a draft, unless LATEST moved since it was built")
    c.add_argument("build_id", help="a draft, or LATEST to write what is served out once more")
    c.add_argument("--reason", required=True, help="why, for the serving log")
    c.add_argument("--accept-shrink", action="store_true", help="although rows or values went")
    c = add("diff", _diff, "Compare two builds (default: the served one and the one before)")
    c.add_argument("old", nargs="?")
    c.add_argument("new", nargs="?")
    c.add_argument(
        "--against", type=Path, metavar="CHECKOUT", help="rebuild one pin in two checkouts"
    )
    c.add_argument(
        "--staged-from", type=Path, help="folder of pinned files and paths for --against"
    )
    c.add_argument(
        "--warehouses",
        nargs=2,
        type=Path,
        metavar=("OLD", "NEW"),
        help="compare two local DuckDB files and print JSON counts",
    )
    c.add_argument("--rows", metavar="TABLE", help="list the rows that moved, with their values")
    c.add_argument("--out", type=Path, metavar="FILE", help="write the whole list as Parquet")
    c = add("rollback", _rollback, "Serve an earlier build that passed")
    c.add_argument("build_id", help="its id, or `previous`")
    c.add_argument("--reason", required=True, help="why, for the serving log")
    c.add_argument(
        "--without",
        metavar="TEST",
        action="append",
        default=[],
        help="on this machine alone: although this test of build.servable_if did not pass",
    )
    c = add("gate", _gate, "Judge a dbt run this project made itself")
    c.add_argument("--target", type=Path, help="dbt's target folder")
    c.add_argument(
        "--warehouse",
        type=Path,
        metavar="FILE",
        help="the database that dbt built, to see which tests had something to judge "
        "(default: $COVENANT_WAREHOUSE)",
    )
    for name, text in (
        ("push", "Send what the private datasets under remote: lack"),
        ("pull", "Add what this lake lacks from the datasets; overwrites nothing"),
    ):
        c = add(name, _remote, text)
        c.add_argument("datasets", nargs="*", help="only these (default: all)")
    way = c.add_mutually_exclusive_group()
    way.add_argument("--build", metavar="BUILD", help="bring this kept build, or `previous`")
    way.add_argument(
        "--newer", action="store_true", help="take up the build now in use there, if it is newer"
    )
    way.add_argument(
        "--if-there", action="store_true", help="a dataset nobody has made yet is no fault"
    )
    c = add("lint", _lint, "Run the code gates every repository passes (default: all)")
    c.add_argument("gates", nargs="*", help="only these, such as complexity or types")
    c.add_argument(
        "--fix",
        action="store_true",
        help="first let ruff fix, and drop fixed debt, for these gates",
    )
    c.add_argument(
        "--accept-new",
        action="store_true",
        help="first add new findings to the baselines of these gates",
    )
    c = add("status", _status, "What the lake holds, what is missing, and what is served")
    c.add_argument("--check", action="store_true", help="exit 1 if a line says PROBLEM or LATE")
    return top


def _is_duckdbs(exc: Exception) -> bool:
    """Asked without loading DuckDB, which most commands do without."""
    return "duckdb" in sys.modules and isinstance(exc, sys.modules["duckdb"].Error)


def _duckdbs_words(args: argparse.Namespace, exc: Exception) -> str:
    """They may repeat a value, so where none may be shown it is the kind of error alone."""
    from covenant.contracts import load_tables
    from covenant.quality import hides_values

    kind = type(exc).__name__
    try:
        hidden = hides_values(load_tables(_project(args)))
    except (OSError, ValueError):
        hidden = True
    return kind if hidden else next(iter(str(exc).splitlines()), kind)


def main(argv: list[str] | None = None) -> int:
    from covenant.lake.checkpoint import TimeUp

    args = parser().parse_args(argv)
    try:
        return int(args.run(args))
    except TimeUp as exc:
        _say([f"Stopped: {exc}. Run it again to go on."])
    except (OSError, ValueError, RuntimeError) as exc:
        _say([f"covenant {args.command}: {exc}"])
    except Exception as exc:
        if not _is_duckdbs(exc):
            raise
        _say(
            [
                f"covenant {args.command}: DuckDB stopped ({_duckdbs_words(args, exc)}). If a "
                "build's file is damaged, move that build's folder elsewhere and build again"
            ]
        )
    return 1


def entry() -> None:
    sys.exit(main())
