"""Build a served pin in two trusted checkouts, each in a new, disposable lake."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from covenant.build import compare, manifest, release, run
from covenant.contracts import Tables
from covenant.lake import store
from covenant.lake.sources import load_catalog, refuse_barred
from covenant.project import CONFIG_FILE, Project


def _pin(build: run.BuildManifest) -> dict[str, Any]:
    pin = build.pinned
    if not pin or manifest.build_id_of(pin) != build.build_id:
        raise ValueError("comparison needs a build with a verified input pin")
    if "staged" in pin or "served" in pin:
        raise ValueError("comparison cannot replay staged files or a previous warehouse")
    if pin["inputs"] != {
        k: [v.model_dump(mode="json") for v in vs] for k, vs in build.inputs.items()
    }:
        raise ValueError("the loads differ from the pin")
    return pin


def _copy(source: Path, lake: Path, build: run.BuildManifest) -> None:
    """Use only the manifests in the pin, even if newer loads have arrived."""
    raw = lake / "raw"
    raw.mkdir(parents=True)
    hashes: set[str] = set()
    for name, loads in build.inputs.items():
        if not re.fullmatch("[a-z][a-z0-9_-]+", name):
            raise ValueError("invalid source name in the pin")
        rejected = store.rejected(source, name)
        for load in loads:
            if load.dataset_version in rejected:
                raise ValueError("a pinned load was set aside")
            hashes.update(page.raw_sha256 for page in load.payloads)
            store.save_manifest(lake, name, load)
    for sha in hashes:
        shutil.copyfile(source / "raw" / sha, raw / sha)
        if manifest.sha256_file(raw / sha) != sha:
            raise ValueError("a file differs from its pinned hash")


def _draft(root: Path, python: Path, lake: Path) -> tuple[Path, run.BuildManifest]:
    """The checkout supplies its own installed covenant, adapters, dbt and engine."""
    env = os.environ.copy()
    for key in ("COVENANT_CONFIG", "COVENANT_BUILD_PIN", "COVENANT_WAREHOUSE", "PYTHONPATH"):
        env.pop(key, None)
    env.update(
        COVENANT_PROJECT=str(root), COVENANT_LAKE=str(lake), VIRTUAL_ENV=str(python.parent.parent)
    )
    env["PATH"] = str(python.parent) + os.pathsep + env.get("PATH", "")
    result = subprocess.run(  # noqa: S603
        [str(python), "-I", "-m", "covenant", "build", "--draft", "compare pinned inputs"],
        cwd=root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    builds = lake / "builds"
    files = list(builds.glob("*/manifest.json"))
    if result.returncode or len(files) != 1 or release.latest_id(builds):
        raise ValueError("expected one passing draft and no served build")
    directory = files[0].parent
    made = run.read_manifest(lake, directory.name)
    warehouse = directory / "warehouse.duckdb"
    if manifest.sha256_file(warehouse) != made.warehouse_sha256:
        raise ValueError("the draft warehouse differs from its manifest")
    return warehouse, made


def _folders(pin: dict[str, Any]) -> list[str]:
    folders = pin.get("folders")
    if (
        not isinstance(folders, list)
        or not folders
        or not all(isinstance(folder, str) and folder for folder in folders)
    ):
        raise ValueError("the pin does not name its input folders")
    return folders


def _verified(expected: dict[str, Any], made: run.BuildManifest) -> compare.Report:
    pin = _pin(made)
    if any(pin[key] != expected[key] for key in ("inputs", "environment")):
        raise ValueError("the draft read different inputs or environment settings")
    folders = _folders(expected)

    def under(record: dict[str, Any], folder: str) -> dict[str, str]:
        return {n: h for n, h in record["files"].items() if Path(n).is_relative_to(folder)}

    for folder in folders:
        if under(pin, folder) != under(expected, folder):
            raise ValueError("a seed or project input differs from the pin")
    return {"build": made.build_id, "engines": pin["engines"]}


def against(project: Project, tables: Tables, other: Path, build_id: str | None) -> compare.Report:
    """The other checkout is the baseline. The checkout running this command is the candidate."""
    source = project.lake()
    anchor = build_id or release.latest_id(source / "builds")
    if not anchor:
        raise ValueError("name a build to replay or serve one first")
    if project.config_path != project.root / CONFIG_FILE:
        raise ValueError("comparison requires covenant.yaml at the project root")
    build = run.read_manifest(source, anchor)
    expected = _pin(build)
    _folders(expected)
    catalog = load_catalog(project)
    if not build.inputs.keys() <= catalog.keys():
        raise ValueError("a pinned source is missing from the catalog")
    refuse_barred(catalog[name] for name in build.inputs)
    other = other.resolve()
    python = other / ".venv" / "bin" / "python"
    if not python.is_file():
        raise ValueError("prepare the other checkout's .venv with uv sync --locked first")
    with TemporaryDirectory() as tmp:
        pair = []
        drafts = {}
        for side, root, executable in (
            ("old", other, python),
            ("new", project.root, Path(sys.executable)),
        ):
            lake = Path(tmp) / side
            try:
                _copy(source, lake, build)
                warehouse, made = _draft(root, executable, lake)
                drafts[side] = _verified(expected, made)
                pair.append(warehouse)
            except ValueError as exc:
                raise ValueError(f"{side} checkout: {exc}") from None
        keys = {(t.schema, t.model_name): [c.name for c in t.key] for t in tables.values()}
        report = compare.warehouses(
            pair[0],
            pair[1],
            keys,
            project.config.build.memory_limit,
            project.config.build.diff_exclude,
        )
        return report | {"pin": anchor, "drafts": drafts}
