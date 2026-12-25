"""What the lake holds, what is late, and what the served build needs (`covenant status`).

It reads the lake and changes nothing. It judges this copy, not the publisher: a late source may
have nothing new. A source with no accepted load is not in use, so it is never late.
"""

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from covenant.build import release
from covenant.build.run import latest_build
from covenant.contracts import Tables, load_tables, raw_sources, stale
from covenant.lake import store
from covenant.lake.landing import landings
from covenant.lake.sources import Source, adapter_type, barred, context, load_catalog
from covenant.project import Project

SHOWN = 5


def load_problems(lake: Path, source: Source) -> list[str]:
    """Each thing asked for whose newest load has no manifest, and why."""
    newest: dict[str, dict[str, Any]] = {}
    for name, doc in landings(lake, source.id):
        if "list" in doc["scope"]:  # the publisher's index, fetched to be read
            continue
        # An item asked for over another range is the same thing to load.
        asked = {k: v for k, v in doc["scope"].items() if k not in ("start", "end")}
        newest[json.dumps(asked, sort_keys=True)] = {**doc, "load": name}
    return [
        f"{' '.join(doc['scope'].values())}: {doc['problem'] or 'never finished'} "
        f"(load {doc['load']})"
        for doc in newest.values()
        if doc["manifest"] is None
    ]


def _failed_since(lake: Path, passed: str) -> list[str]:
    """The newest failed build, unless one has passed or been served since."""
    failures = [json.loads(p.read_text()) for p in (lake / "builds").glob("*/failure.json")]
    newest = max(failures, key=lambda doc: doc["failed_at"], default=None)
    if newest is None or datetime.fromisoformat(newest["failed_at"]) <= datetime.fromisoformat(
        passed
    ):
        return []
    why = "; ".join(newest.get("why", ["see its failure.json"]))
    return [f"the last build, {newest['build_id']}, failed: {why}"]


def build_problems(tables: Tables, lake: Path) -> list[str]:
    """Why the served build is not the one the lake and the contracts would now give."""
    problems = []
    log = release.serving_log(lake / "builds")
    if log and log[-1]["action"] == "hold":
        problems.append(f"{log[-1]['build_id']} is held: {log[-1]['reason']}")
    problems += _failed_since(lake, log[-1]["at"] if log else "0001-01-01T00:00Z")
    found = latest_build(lake)
    if found is None:
        return [*problems, "no build has passed; build one"]
    manifest = found[0]
    if old := stale(manifest.contracts, tables.values()):
        problems.append(
            f"LATEST was built under other contracts; build again ({len(old)}: {old[0]})"
        )
    for source in raw_sources(tables):
        held = {entry.dataset_version for entry in manifest.inputs.get(source, [])}
        newer = {e.dataset_version for e in store.newest_per_period(lake, source)} - held
        if newer:
            problems.append(f"LATEST lacks {len(newer)} newer file(s) of {source}; build again")
    return problems


def _barred_line(lake: Path, source: Source, why: str) -> str:
    """Never late: it is not to be loaded again."""
    held = (lake / "manifests" / source.id).is_dir()
    return f"{why}{'; a copy is in this lake, delete it' if held else ''}"


def _source_line(project: Project, tables: Tables, lake: Path, source: Source, today: date) -> str:
    kind = adapter_type(source)
    held = list(store.manifests(lake, source.id, kind.manifest))
    if not held:
        said = f"{source.id}: not loaded"
    elif kind.read_by_builds:
        said = f"{source.id}: {len({e.period for e in held})} period(s) held"  # type: ignore
    else:
        said = f"{source.id}: {len(held)} load(s) held"
    if held:
        newest = max(e.retrieved_at for e in held)
        age = (datetime.now(UTC) - newest).days
        said += f", last loaded {newest:%Y-%m-%d}"
        if by_hand := sum(e.by_hand is not None for e in held):
            said += f", {by_hand} load(s) by hand"
        if source.refresh_days is not None and age > source.refresh_days:
            said += f", LATE ({age} days; due every {source.refresh_days})"
    missing = kind.missing(context(project, source, tables, lake), today)
    if missing:
        more = f" and {len(missing) - SHOWN} more" if len(missing) > SHOWN else ""
        said += f"; missing {', '.join(missing[:SHOWN])}{more}"
    return said


def lines(project: Project, today: date) -> list[str]:
    tables, lake, out = load_tables(project), project.lake(), []
    catalog = load_catalog(project) if project.config.catalog else {}
    for source in catalog.values():
        if why := barred(source):
            out.append(_barred_line(lake, source, why))
            continue
        out.append(_source_line(project, tables, lake, source, today))
        out += [f"  PROBLEM {problem}" for problem in load_problems(lake, source)]
    found = latest_build(lake)
    out.append(f"LATEST: {found[0].build_id if found else 'none'}")
    out += [f"  PROBLEM {problem}" for problem in build_problems(tables, lake)]
    if found:
        out += [
            f"  warning {r.contract}.{r.rule}: {r.value}, expected {r.condition}"
            for r in found[0].quality
            if r.status != "pass"
        ]
    return out
