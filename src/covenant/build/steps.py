"""Running dbt for a build: in one step, or with every test after every model, and then the nodes
that only report.

`build.tests: with`, the default, is one `dbt build`: a test runs right after its model, and what
depends on a failed one is skipped. `after` builds every model first and then runs every test, so
that a failed test leaves all tables there to look at; the gate judges the two runs as one.

`build.report_only` names a dbt tag. The nodes that carry it, and all that read them, are left out
of those steps and run last. How they ended is written down and never decides anything.

`build.unit_tests: false` leaves dbt's unit tests out of every step.

The first step reads the whole project anew. Each later one starts from what that one read: dbt
hashes every file again, and reads again what changed since. So one run never takes over what an
earlier one read.

From coffee-data-tracker's cli.dbt_build.
"""

import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, Any

import duckdb

from covenant.build.manifest import DBT_PARSED
from covenant.project import Project

# dbt's target folders inside a build's own: that of its tests, or of all it ran; that of its
# models, where they ran apart; and that of what only reports.
TARGET, MODELS, REPORT = "dbt", "dbt_models", "dbt_report"
UNIT_TESTS = ["--exclude-resource-type", "unit_test"]
TESTS = ["--exclude-resource-type", "test", *UNIT_TESTS]


class TimedOut(RuntimeError):
    """dbt was stopped, as it took longer than the project allows."""


def dbt_command(project: Project, *args: str, wordless: bool = False) -> list[str]:
    """dbt on this project, `wordless` where it may not repeat a value (wordless.py). -P keeps the
    folder it is started in off Python's path, where a file of the project's named calendar.py would
    stand in for Python's own."""
    run = "import sys; from dbt.cli.main import cli; sys.exit(cli())"
    if wordless:
        run = "from covenant.build.wordless import main; main()"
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


def reported(project: Project) -> str | None:
    """What dbt selects the nodes that only report by."""
    tag = project.config.build.report_only
    return f"tag:{tag}+" if tag else None


def _without_unit_tests(project: Project) -> list[str]:
    return [] if project.config.build.unit_tests else UNIT_TESTS


def _at_once(project: Project) -> list[str]:
    asked = project.config.build.threads
    return [] if asked is None else ["--threads", str(asked)]


def targets(project: Project, directory: Path) -> list[Path]:
    """The target folders of the runs that are judged, the one with the tests last."""
    apart = project.config.build.tests == "after"
    return [directory / MODELS] * apart + [directory / TARGET]


@contextlib.contextmanager
def _said(hidden: bool, directory: Path, target: str) -> Iterator[IO[str] | None]:
    """Where dbt's own words go: to the screen, or to a file where no value may be shown."""
    if not hidden:
        yield None
        return
    path = directory / "logs" / f"{target}.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as file:
        yield file


def _reading(first: Path, own: Path) -> list[str]:
    """How a step reads the project: anew, or from its own copy of what the first one left."""
    if own == first or not first.is_file():
        return ["--no-partial-parse"]
    own.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(first, own)
    # The file is named, as a variable of the environment could name another.
    return ["--partial-parse", "--partial-parse-file-path", str(own)]


def run(
    project: Project,
    directory: Path,
    env: Mapping[str, str],
    *,
    lock: int | None = None,
    given: Sequence[str] = (),
    leave_out: Sequence[str] = (),
    select: Sequence[str] = (),
    hidden: bool,
    wordless: str | None = None,
) -> int:
    """Run the steps of one build in `directory`: 0, or the status of the first that failed.
    `given` is what dbt is told beside its project. `select` names the nodes of a run that is only
    a part (part.py), which holds no lock. `hidden` keeps dbt's words off the screen, and
    `wordless` leaves out of them what may repeat a value, so that no file has it either. It is the
    key to the mark on what covenant itself says there (mark.py)."""
    limit = project.config.build.time_limit_s
    until = None if limit is None else time.monotonic() + limit
    first = targets(project, directory)[0] / DBT_PARSED

    def dbt(target: str, *command: str) -> int:
        folders = ("--target-path", str(directory / target), "--log-path", str(directory / "logs"))
        left = None if until is None else max(until - time.monotonic(), 0.001)
        with _said(hidden, directory, target) as to:
            # dbt runs in its own process, so DuckDB has closed and checkpointed the warehouse
            # before it is hashed. It holds the lock too: where this process is stopped dbt goes
            # on, and until it ends another build is refused.
            return subprocess.run(  # noqa: S603 - our own
                [
                    *dbt_command(project, "--quiet", *command, wordless=wordless is not None),
                    *folders,
                    *_reading(first, directory / target / DBT_PARSED),
                    *("--no-use-colors", *given),
                    *_at_once(project),
                    *_without_unit_tests(project),
                ],
                env=dict(env),
                check=False,
                cwd=project.root,
                timeout=left,
                input=wordless,
                text=True,
                pass_fds=() if lock is None else (lock,),
                stdout=to,
                stderr=to,
            ).returncode

    report = None if select else reported(project)
    exclude = ["--select", *select] if select else []
    exclude += _excluding([*leave_out, *([report] if report else [])])
    try:
        if project.config.build.tests == "after":
            # A model that failed stops no test of the others.
            ended = [dbt(MODELS, "build", *TESTS, *exclude), dbt(TARGET, "test", *exclude)]
        else:
            ended = [dbt(TARGET, "build", *exclude)]
    except subprocess.TimeoutExpired:
        raise TimedOut(f"dbt was stopped after {limit:g} seconds") from None
    if report:
        try:
            dbt(REPORT, "build", "--select", report, *_excluding(leave_out))
        except subprocess.TimeoutExpired:
            _settle(directory / "warehouse.duckdb")
    return next((status for status in ended if status), 0)


def _excluding(names: Sequence[str]) -> list[str]:
    return ["--exclude", *names] if names else []


def _settle(warehouse: Path) -> None:
    """Write into the file what a dbt that was stopped left beside it."""
    if warehouse.is_file():
        with duckdb.connect(str(warehouse)) as con:
            con.execute("CHECKPOINT")


def report(directory: Path) -> dict[str, Any]:
    """How the nodes that only report ended: `ok`, `failed`, or `did not run`."""
    try:
        record = json.loads((directory / REPORT / "run_results.json").read_text(encoding="utf-8"))
        nodes = {str(r["unique_id"]): str(r["status"]) for r in record["results"]}
        # A project's hooks, which dbt lists as well, are no node of the report.
        nodes = {uid: status for uid, status in nodes.items() if not uid.startswith("operation.")}
    except (OSError, ValueError, KeyError, TypeError):
        return {"status": "did not run", "nodes": {}}
    well = nodes and all(status in ("success", "pass", "warn") for status in nodes.values())
    return {"status": "ok" if well else "failed", "nodes": nodes}
