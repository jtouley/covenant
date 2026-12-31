"""Recreate only a build's declared extra inputs in an isolated lake."""

import json
import shutil
from pathlib import Path
from typing import Any

from covenant.build import manifest, release, run


def previous(source: Path, lake: Path, pin: dict[str, Any]) -> None:
    """Use the pinned predecessor even when the source lake serves a later build."""
    if not (before := pin.get("served", {}).get("build")):
        return
    prior = run.read_manifest(source, before)
    here = source / "builds" / before
    there = lake / "builds" / before
    there.mkdir(parents=True)
    warehouse = there / "warehouse.duckdb"
    if not (here / warehouse.name).is_file():
        raise ValueError("comparison needs the full pinned previous warehouse")
    shutil.copyfile(here / warehouse.name, warehouse)
    if manifest.sha256_file(warehouse) != prior.warehouse_sha256:
        raise ValueError("the previous warehouse differs from its manifest")
    (there / "manifest.json").write_text(prior.model_dump_json())
    (there.parent / release.LATEST).write_text(before)


def _inside(root: Path, name: str) -> Path:
    path = root / name
    if not name or Path(name).is_absolute() or ".." in Path(name).parts:
        raise ValueError("invalid staged input name")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("staged file outside its input folder")
    return path


def staged(root: Path, lake: Path, build: run.BuildManifest, settings: dict[str, Any]) -> bytes:
    """Never interpret a path on the machine that wrote the original manifest."""

    def copy(name: str, digest: str) -> str:
        origin, target = _inside(root, name), _inside(lake / "provided", name)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not origin.is_file():
            raise ValueError("missing pinned staged file")
        shutil.copyfile(origin, target)
        if manifest.sha256_file(target) != digest:
            raise ValueError("a staged file differs from its pinned hash")
        return str(target)

    files = {
        table: {f.name: copy(f"files/{table}/{f.name}", f.sha256) for f in entries}
        for table, entries in build.staged.items()
    }
    paths = {}
    for key, value in settings["paths"].items():
        name = f"paths/{key}"
        if isinstance(value, str):
            paths[key] = copy(name, value)
        else:
            folder = _inside(lake / "provided", name)
            folder.mkdir(parents=True, exist_ok=True)
            for relative, digest in value.items():
                copy(f"{name}/{relative}", digest)
            paths[key] = str(folder)
    return json.dumps(
        dict(
            files=files,
            paths=paths,
            vars=settings["vars"],
            leave_out=settings["leave_out"],
            attached=build.attached,
        )
    ).encode()


# Run with each checkout's installed API. Data goes via stdin, never into command text.
DRAFT = """
import json, sys
from pathlib import Path
from covenant.build.run import build
from covenant.build.staged import Staged
from covenant.project import Project

project = Project.load()
if project.config.build.command:
    raise ValueError("custom build command")
data = json.load(sys.stdin)
for files in [*data["files"].values(), data["paths"]]:
    files.update({k: Path(v) for k, v in files.items()})
build(project, staged=Staged(**data), draft="compare pinned inputs")
"""
