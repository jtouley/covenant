"""The two ways this library writes files it is trusted with: kept equal to something else, as
generated files and packaged skills are, or only ever added to, as the owner's decisions are."""

import json
import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any


def append_record(path: Path, entry: Mapping[str, Any]) -> None:
    """Add one JSON line, on disk before this returns."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as log:
        log.write(json.dumps(entry, sort_keys=True) + "\n")
        log.flush()
        os.fsync(log.fileno())


def mirror(root: Path, wanted: Mapping[str, bytes], ours: Iterable[Path], write: bool) -> list[str]:
    """The paths under `root` that differ from `wanted`, or are `ours` and no longer wanted. With
    write, make them match."""
    drift = []
    for name, content in wanted.items():
        path = root / name
        if path.is_file() and path.read_bytes() == content:
            continue
        drift.append(name)
        if write:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    left = [p for p in ours if p.relative_to(root).as_posix() not in wanted]
    for path in left:
        if write:
            path.unlink()
    return drift + [p.relative_to(root).as_posix() for p in left]
