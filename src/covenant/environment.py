"""One environment for every repository: the versions covenant's own pyproject.toml names.

A repository gets the engines by depending on covenant and the development tools by naming
`odcs-covenant[dev]` in its dev group, so neither is chosen twice. `covenant check` fails where what
runs is something else: another Python, an engine overridden in the repository, no uv.lock.
"""

import json
import re
import sys
from importlib import metadata
from pathlib import Path

DISTRIBUTION = "odcs-covenant"
PIN = re.compile(r"^([A-Za-z0-9._-]+)==([^\s;,]+)")
PYTHON_FILE = ".python-version"


def python() -> str:
    """The one Python minor version, from the package's own requirement (`>=3.13,<3.14`)."""
    needs = metadata.metadata(DISTRIBUTION)["Requires-Python"] or ""
    lowest = re.search(r">=\s*(\d+\.\d+)", needs)
    if lowest is None:
        raise ValueError(f"{DISTRIBUTION} names no Python version")
    return lowest[1]


def pins() -> dict[str, str]:
    """Every engine and tool held at one version."""
    found = (PIN.match(line) for line in metadata.requires(DISTRIBUTION) or [])
    return {pin[1]: pin[2] for pin in found if pin}


def installed(name: str) -> str | None:
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None  # a tool of the dev group, in an install without it


def commit() -> str | None:
    """The covenant commit this one was installed from, as uv records it for a git source."""
    record = metadata.distribution(DISTRIBUTION).read_text("direct_url.json")
    found = json.loads(record or "{}").get("vcs_info", {}).get("commit_id")
    return str(found) if found else None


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
