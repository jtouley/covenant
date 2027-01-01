"""What a build says where a source's newest load was refused, and it read an older one.

The build is as good as its rules find it, so it is served; but a table that rests on an old load
can be joined to newer rows, and only `covenant status` would say why. The lines are printed, and
kept beside the build in old_sources.json, which the next build of the same files writes anew.
"""

import json
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from covenant.build import steps
from covenant.lake import store
from covenant.lake.landing import Refused, refused
from covenant.lake.store import Load

FILE = "old_sources.json"


def lines(
    lake: Path,
    directory: Path,
    inputs: Mapping[str, Sequence[Load]],
    served: Collection[str],
    now: datetime,
) -> list[str]:
    """A line for each thing asked of a source that the build in `directory` has an old file of, or
    none. `served` names the served tables, as the warehouse does."""
    found = []
    for source, loads in inputs.items():
        for one in refused(lake, source):
            found.append(_line(source, one, loads, _resting(directory, source, served), now))
    return found


def _line(source: str, one: Refused, loads: Sequence[Load], resting: str, now: datetime) -> str:
    period = one.scope.get("period")
    read = [load for load in loads if load.period == period] or list(loads)
    instead = "no file of it"
    if read:
        load = max(read, key=lambda load: load.dataset_version)
        age = (now - load.retrieved_at).days
        instead = (
            f"the load {load.dataset_version} of {load.period}, fetched "
            f"{load.retrieved_at:%Y-%m-%d}, {age} days ago"
        )
    asked = [value for key, value in one.scope.items() if key != "by_hand"]
    return (
        f"{' '.join([source, *asked])}: old since {one.since}, when a newer file was "
        f"first refused. The build read {instead}. The newest was refused: {one.problem} "
        f"(load {one.load}). {resting}"
    )


def _resting(directory: Path, source: str, served: Collection[str]) -> str:
    """The served tables that are made from a source, as dbt's record of the build has them."""
    file = directory / steps.TARGET / "manifest.json"
    if not file.is_file():
        return "Which served tables rest on it can't be told here: dbt's record is not with it."
    record: dict[str, Any] = json.loads(file.read_text(encoding="utf-8"))
    todo = [
        uid
        for uid, node in record.get("sources", {}).items()
        if (node.get("meta") or {}).get("catalog_source") == source
    ]
    seen = set(todo)
    while todo:
        more = [uid for uid in record["child_map"].get(todo.pop(), []) if uid not in seen]
        seen |= {*more}
        todo += more
    nodes = [node for uid, node in record.get("nodes", {}).items() if uid in seen]
    named = {f"{node.get('schema')}.{node.get('alias') or node.get('name')}" for node in nodes}
    resting = sorted(named & {*served})
    return f"Served tables that rest on it: {', '.join(resting) or 'none'}."


def say(directory: Path, found: Sequence[str]) -> list[str]:
    """Keep the lines beside the build, or take away those of an earlier one, and give them back."""
    file = directory / FILE
    if found:
        store.atomic_write(file, json.dumps(list(found), indent=2))
    else:
        file.unlink(missing_ok=True)
    return list(found)
