"""The databases that a project may build into, and no other.

    build:
      only_into: [build/till.duckdb, build/till-build]

A path that ends in .duckdb is a database, as the dbt profile gives it. Any other is the folder that
`covenant.build.run.build` is given as its lake, and stands for the database of a build in it, while
that is made. The first hook of dbt_project.yml has to be the one that asks (macros/only_into.sql):

    on-run-start:
      - "{{ covenant_only_into() }}"

So dbt stops however it is started: by covenant, by hand, or with a profile that names the database
of another project.
"""

import json
import re
from collections.abc import Iterable
from pathlib import Path

from covenant.project import Project, read_yaml

HOOK = "{{ covenant_only_into() }}"
_BUILD = r"/builds/build-[0-9a-f]{64}([.]rebuild)?/warehouse[.]duckdb$"


def _building(allowed: Iterable[str]) -> str:
    """What the path of a build's own database looks like, or nothing where no folder is named."""
    folders = [re.escape(path) for path in allowed if not path.endswith(".duckdb")]
    return f"/({'|'.join(folders)}){_BUILD}" if folders else ""


def filled(macros: dict[str, str], project: Project, own: Iterable[str]) -> dict[str, str]:
    """A project's macros, with its guard filled in. `own` names the tables that covenant puts
    beside its models."""
    name = "macros/covenant/only_into.sql"
    if name not in macros:
        return macros
    if "macros/covenant/pinned_files.sql" in macros:
        own = [*own, "pinned_files"]
    return {**macros, name: macro(macros[name], project, own)}


def macro(text: str, project: Project, own: Iterable[str]) -> str:
    """The guard for one project."""
    allowed = project.config.build.only_into
    filled = {
        "__DATABASES__": json.dumps([path for path in allowed if path.endswith(".duckdb")]),
        "__BUILDING__": json.dumps(_building(allowed)),
        "__SAID__": ", ".join(allowed),
        "__OWN__": json.dumps(sorted(own)),
    }
    for name, value in filled.items():
        text = text.replace(name, value)
    return text


def fault(project: Project) -> str | None:
    """Why the guard would not be asked before anything else."""
    if not project.config.build.only_into:
        return None
    path = project.dbt_dir / "dbt_project.yml"
    asked = (read_yaml(path) or {}).get("on-run-start") or []
    first = asked if isinstance(asked, str) else next(iter(asked), "")
    if str(first).split() == HOOK.split():
        return None
    return (
        f"build.only_into holds only where dbt asks before all else. Put it first in "
        f'{project.relative(path)}:\non-run-start:\n  - "{HOOK}"'
    )


def refusal(project: Project, lake: Path) -> str | None:
    """Why no build may be made in a lake. dbt would stop too, in words that a private project has
    only in its log."""
    allowed, made = project.config.build.only_into, f"/builds/build-{'0' * 64}/warehouse.duckdb"
    building = _building(allowed)
    # A link would have the tables written elsewhere.
    named = (lake.absolute(), lake.resolve())
    if not allowed or (building and all(re.search(building, f"{at}{made}") for at in named)):
        return None
    return (
        f"{lake} is no folder that this project builds in: build.only_into in covenant.yaml names "
        f"{', '.join(allowed)}"
    )
