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
    private: Collection[str] = (),
) -> list[str]:
    """A line for each thing asked of a source whose newest file the build in `directory` did not
    take. `served` names the served tables, as the warehouse does. Of a source in `private` the
    refusal's own words are not repeated: they may be an adapter's, and this is printed."""
    found = []
    for source, loads in inputs.items():
        for one in refused(lake, source, arrived=True):
            why = f"was refused: {one.problem} (load {one.load})"
            if source in private:
                why = (
                    "was refused by a check of the load; why stands in "
                    f"landing/{source}/{one.load}.json"
                )
            resting = _resting(directory, source, served)
            found.append(f"{_read(source, one, loads, now)} The newest {why}. {resting}")
    return found


def _read(source: str, one: Refused, loads: Sequence[Load], now: datetime) -> str:
    """What was asked for, and what the build read of it."""
    period = one.scope.get("period")
    asked = [v for k, v in one.scope.items() if k not in ("by_hand", "accept_drop")]
    named = " ".join([source, *asked])
    read = [load for load in loads if period is None or load.period == period]
    if not read:
        return f"{named}: refused since {one.since}. The build has no file of it."
    load = max(read, key=lambda load: load.dataset_version)
    age = (now - load.retrieved_at).days
    return (
        f"{named}: old since {one.since}, when a newer file was first refused. The build read "
        f"the load {load.dataset_version} of {load.period}, fetched "
        f"{load.retrieved_at:%Y-%m-%d}, {age} days ago."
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
