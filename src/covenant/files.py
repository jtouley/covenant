"""The two ways this library writes files it is trusted with: kept equal to something else, as
generated files and packaged skills are, or only ever added to, as the owner's decisions are."""

import getpass
import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any


def who() -> str:
    """Who does this, for a record: whom $COVENANT_WHO names, as where a person asked a job for it,
    or who started the run of GitHub Actions, or the account this runs as, by its number where it
    has no name, as in a container started with a user id of its own."""
    for name in ("COVENANT_WHO", "GITHUB_ACTOR"):
        if given := os.environ.get(name, "").strip():
            return given
    try:
        return getpass.getuser()
    except OSError:
        return f"uid {os.getuid()}"


def run_url() -> dict[str, str]:
    """The job this runs in, for a record: $COVENANT_RUN, or the run of GitHub Actions."""
    given = os.environ.get("COVENANT_RUN", "").strip()
    parts = [os.environ.get(f"GITHUB_{name}") for name in ("SERVER_URL", "REPOSITORY", "RUN_ID")]
    if not given and all(parts):
        given = "{}/{}/actions/runs/{}".format(*parts)
    return {"run": given} if given else {}


def append_record(path: Path, entry: Mapping[str, Any]) -> None:
    """Add one JSON line, on disk before this returns. A line that was cut short keeps to itself."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, sort_keys=True).encode() + b"\n"
    with path.open("a+b") as log:
        if log.seek(0, os.SEEK_END):
            log.seek(-1, os.SEEK_END)
            if log.read(1) != b"\n":
                line = b"\n" + line
        log.write(line)
        log.flush()
        os.fsync(log.fileno())


def refuse_links(root: Path, names: Iterable[str]) -> None:
    """Nothing is written through a link: what it leads to is somebody else's, and no copy."""
    for name in names:
        steps = [root / name, *(root / parent for parent in Path(name).parents)]
        for path in steps[:-1]:  # the last is `root` itself
            if path.is_symlink():
                raise ValueError(
                    f"{path} is a link to {path.resolve()}, and nothing is written through one; "
                    "take the link away, or change the files where it leads"
                )


def read_records(path: Path) -> list[dict[str, Any]]:
    """Every line append_record added, oldest first."""
    if not path.is_file():
        return []
    found = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            found += [json.loads(line)] if line else []
        except ValueError:
            raise ValueError(
                f"{path}, line {number} is not a whole record, as a full disk leaves one. Take "
                "that line out by hand; the others stand"
            ) from None
    return found


def mirror(root: Path, wanted: Mapping[str, bytes], ours: Iterable[Path], write: bool) -> list[str]:
    """The paths under `root` that differ from `wanted`, or are `ours` and no longer wanted. With
    write, make them match."""
    drift = [
        name
        for name, content in wanted.items()
        if not (root / name).is_file() or (root / name).read_bytes() != content
    ]
    left = [name for p in ours if (name := p.relative_to(root).as_posix()) not in wanted]
    if write:
        refuse_links(root, [*drift, *left])
        for name in drift:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(wanted[name])
        for name in left:
            (root / name).unlink()
    return drift + left
