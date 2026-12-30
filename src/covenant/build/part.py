"""Running a few models and tests of a project over files it staged, for a check of its own.

A crawl that has not been taken in yet can be judged by the very rules that a build will hold it to:
the rules' models and tests are run over what is there so far, in a folder that nothing else reads.
It is no build. It has no id, moves nothing, and no gate reads it, so it never says that data may be
served; what it found is for the caller to judge.

From coffee-data-tracker's cli.dbt_build, as its fetch-health check calls it.
"""

import json
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from covenant import ephemeral
from covenant.build import looked, mark, steps
from covenant.build.manifest import BUILD_ID_ENV, BuildManifestError
from covenant.build.run import STORE_KEYS
from covenant.build.staged import FOLDER, Staged, prepare
from covenant.contracts import load_tables
from covenant.project import Project
from covenant.quality import hides_values


@dataclass(frozen=True)
class Part:
    """What a partial run left: whether dbt ended well, how each node that ran ended, by dbt's own
    name and word for it, and the file. `not_judged` says which tests passed and had nothing to
    judge, and why: whoever asked for them has no answer."""

    passed: bool
    statuses: dict[str, str]
    warehouse: Path
    not_judged: dict[str, looked.Unjudged] = field(default_factory=dict)


def run(
    project: Project,
    staged: Staged,
    select: Sequence[str],
    folder: Path,
    *,
    flags: Sequence[str] = (),
) -> Part:
    """Run what `select` names in `folder`, which is emptied first. A raw table that `staged` gives
    no files for is refused only if a selected model reads it, as dbt then finds no file."""
    if not select:
        raise ValueError("name the models and the tests to run; covenant build runs them all")
    tables = load_tables(project)
    raw = {t.id for t in tables.values() if t.is_raw}
    if unknown := staged.files.keys() - raw:
        raise BuildManifestError(f"no raw contract is named {', '.join(sorted(unknown))}")
    ready = prepare(staged, tables)
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    ready.lay_out(folder / FOLDER)
    warehouse = folder / "warehouse.duckdb"
    env = steps.dbt_environment(project, folder) | {
        "COVENANT_WAREHOUSE": str(warehouse),
        **ready.environment(folder / FOLDER),
        BUILD_ID_ENV: "",
        f"DBT_ENV_CUSTOM_ENV_{BUILD_ID_ENV}": "",
    }
    for key in STORE_KEYS:
        env.pop(key, None)
    passing = bool(ephemeral.every(tables))
    try:
        status = steps.run(
            project,
            folder,
            env,
            given=[*ready.arguments(), *flags],
            leave_out=sorted(staged.leave_out),
            select=select,
            hidden=hides_values(tables),
            wordless=mark.new_key() if passing else None,
        )
    finally:
        # A view here may still read the files. What is never stored stands in no folder either.
        if passing:
            shutil.rmtree(folder / FOLDER, ignore_errors=True)
    found: dict[str, str] = {}
    apart: dict[str, looked.Unjudged] = {}
    asking = looked.Asking(warehouse, project.config.build.may_skip)
    for target in steps.targets(project, folder):
        record = target / "run_results.json"
        if record.is_file():
            nodes = json.loads(record.read_text(encoding="utf-8"))["results"]
            found |= {str(node["unique_id"]): str(node["status"]) for node in nodes}
            found_apart = looked.at_nothing(target, asking).items()
            # One of which that can't be told passed, as its status says.
            apart |= {u: one for u, one in found_apart if one.outcome != "could_not_be_told"}
    return Part(status == 0, found, warehouse, apart)
