"""One environment for every repository: the versions covenant's own pyproject.toml names.

A repository gets the engines by depending on covenant and the development tools by naming
`odcs-covenant[dev]` in its dev group, so neither is chosen twice. `covenant check` fails where what
runs is something else: another Python, an engine overridden in the repository, no uv.lock.
"""

import json
import sys
from importlib import metadata
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

DISTRIBUTION = "odcs-covenant"
PYTHON_FILE = ".python-version"


def python() -> str:
    """The one Python minor version, from the package's own requirement (`>=3.13,<3.14`)."""
    needs = metadata.metadata(DISTRIBUTION)["Requires-Python"] or ""
    for spec in SpecifierSet(needs):
        if spec.operator == ">=":
            return ".".join(spec.version.split(".")[:2])
    raise ValueError(f"{DISTRIBUTION} names no Python version")


def _applies(req: Requirement, extras: tuple[str, ...]) -> bool:
    if req.marker is None:
        return True
    return any(req.marker.evaluate({"extra": extra}) for extra in extras)


def _exact_pin(req: Requirement) -> str | None:
    specs = list(req.specifier)
    if len(specs) != 1:
        return None
    spec = specs[0]
    if spec.operator not in ("==", "===") or "*" in spec.version:
        return None
    return spec.version


def pins() -> dict[str, str]:
    """Every engine and tool held at one version."""
    extras = ("", *(metadata.metadata(DISTRIBUTION).get_all("Provides-Extra") or ()))
    found: dict[str, str] = {}
    for line in metadata.requires(DISTRIBUTION) or []:
        req = Requirement(line)
        if _applies(req, extras) and (version := _exact_pin(req)) is not None:
            found[canonicalize_name(req.name)] = version
    return found


def installed(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None  # a tool of the dev group, in an install without it


def pinned() -> tuple[str, str]:
    """How a new project names the covenant that makes it: the pin of its Git source in
    pyproject.toml, and what the workflows use covenant's actions at. A release is named by its tag,
    beside the commit in a workflow, since Dependabot reads the tag in both places."""
    record = metadata.distribution(DISTRIBUTION).read_text("direct_url.json")
    source = json.loads(record or "{}").get("vcs_info", {})
    commit, tag = source.get("commit_id"), f"v{metadata.version(DISTRIBUTION)}"
    if not commit:
        return f'tag = "{tag}"', "main"  # from a wheel, which does not know its commit
    if source.get("requested_revision") == tag:
        return f'tag = "{tag}"', f"{commit} # {tag}"
    return f'rev = "{commit}"', str(commit)


def problems(root: Path) -> list[str]:
    """What this repository runs that is not the shared environment."""
    want, found = python(), []
    runs = f"{sys.version_info.major}.{sys.version_info.minor}"
    if runs != want:
        found.append(f"this is Python {runs}; every repository runs {want}")
    path = root / PYTHON_FILE
    says = path.read_text(encoding="utf-8").strip() if path.is_file() else "nothing"
    if says != want:
        found.append(f"{PYTHON_FILE} says {says}; it must say {want}")
    if not (root / "uv.lock").is_file():
        found.append("there is no uv.lock; run uv lock and commit it")
    for name, version in pins().items():
        here = installed(name)
        if here not in (None, version):
            found.append(
                f"{name} is {here}; covenant holds it at {version}. Take out the repository's own "
                "version, or raise covenant's"
            )
    return found
