"""What the lake holds, what is late, and what the served build needs (`covenant status`).

It reads the lake and changes nothing. It judges this copy, not the publisher: a late source may
have nothing new. A source with no accepted load is not in use, so it is never late.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from covenant.build import kept, looked, release
from covenant.build import manifest as build_manifest
from covenant.build.run import BuildManifest, latest_build
from covenant.contracts import Tables, load_tables, stale
from covenant.history import loads_read
from covenant.lake import store
from covenant.lake.landing import landings
from covenant.lake.sources import Source, adapter_type, barred, context, load_catalog
from covenant.project import Project
from covenant.quality import late

SHOWN = 5


def load_problems(lake: Path, source: Source) -> list[str]:
    """Each thing asked for whose newest load has no manifest, and why."""
    newest: dict[str, dict[str, Any]] = {}
    for name, doc in landings(lake, source.id):
        if "list" in doc["scope"]:  # the publisher's index, fetched to be read
            continue
        # An item asked for over another range, or given in another file, is the same to load.
        same = ("start", "end", "by_hand")
        asked = {k: v for k, v in doc["scope"].items() if k not in same}
        newest[json.dumps(asked, sort_keys=True)] = {**doc, "load": name}
    return [
        f"{' '.join(doc['scope'].values())}: {doc['problem'] or 'never finished'} "
        f"(load {doc['load']})"
        for doc in newest.values()
        if doc["manifest"] is None
    ]


@dataclass(frozen=True)
class _Now:
    """What a build made now would read. Its commit is left out, which changes the id of a build
    and none of its tables, and so is the environment, which is this shell's and not the build's."""

    inputs: dict[str, dict[str, str]]  # source -> version -> period
    contracts: dict[str, dict[str, str]]
    files: dict[str, str]

    @classmethod
    def of(cls, tables: Tables, lake: Path) -> "_Now":
        project = next(iter(tables.values())).project
        inputs = {
            source: {e.dataset_version: e.period for e in loads}
            for source, loads in loads_read(tables, lake).items()
        }
        files = build_manifest.project_files(project)
        return cls(inputs, build_manifest.contract_files(project), files)

    def is_what(self, pinned: Mapping[str, Any]) -> bool:
        """Whether a build that pinned this read the same, as far as its pin says."""
        read = {
            source: {e["dataset_version"]: e["period"] for e in loads}
            for source, loads in pinned["inputs"].items()
            if source in self.inputs  # what a repository stages itself, only its own code can tell
        }
        files = pinned.get("files", self.files)
        return self == _Now(read, pinned.get("contracts", self.contracts), files)


def _failed_since(lake: Path, passed: str) -> dict[str, Any] | None:
    """The record of the newest failed build, unless one has been served since."""
    failures = [json.loads(p.read_text()) for p in (lake / "builds").glob("*/failure.json")]
    newest = max(failures, key=lambda doc: doc["failed_at"], default=None)
    if newest is None or datetime.fromisoformat(newest["failed_at"]) <= datetime.fromisoformat(
        passed
    ):
        return None
    return dict(newest)


def _other_project(tables: Tables, manifest: BuildManifest, now: _Now) -> list[str]:
    """The contracts, or else the other project files, that changed since a build."""
    old, pinned = stale(manifest.contracts, tables.values()), manifest.pinned or {}
    if not old:
        # A build from before covenant pinned a contract by its id, not by its file.
        then = pinned.get("contracts") or {}
        edited = [n for n, held in now.contracts.items() if then.get(n, held) != held]
        old = [f"{name} was edited" for name in edited]
    if old:
        return [f"LATEST was built under other contracts; build again ({len(old)}: {old[0]})"]
    then = pinned.get("files") or now.files
    files = [n for n in sorted(then.keys() | now.files.keys()) if then.get(n) != now.files.get(n)]
    if files:
        return [f"LATEST was built from other files; build again ({len(files)}: {files[0]})"]
    return []


def _other_inputs(lake: Path, manifest: BuildManifest, now: _Now) -> list[str]:
    """The publishers' files a build lacks, and those it holds that the lake does not give."""
    problems = []
    for source, versions in now.inputs.items():
        held = {e.dataset_version: e.period for e in manifest.inputs.get(source, [])}
        # Where a history is worked out from every load, an older one counts as the newest does.
        every = any(len(_newest(side)) < len(side) for side in (held, versions))
        if lacking := _apart(versions, held, every):
            kind = "" if every else "newer "
            problems.append(f"LATEST lacks {len(lacking)} {kind}file(s) of {source}; build again")
        aside, gone = store.rejected(lake, source), _apart(held, versions, every)
        for version, period in held.items():
            if version in aside:
                why = f"set aside since: {aside[version]}"
            elif version in gone:
                why = "which is not in the lake any more"
            else:
                continue
            problems.append(f"LATEST still holds {source} {period}, {why}; build again")
    return problems


def _apart(ours: Mapping[str, str], theirs: Mapping[str, str], every: bool) -> list[str]:
    """The versions only one side has. Unless every one counts, those alone that are newer than the
    other side's of their period: a version begins with the time it was fetched."""
    newest = _newest(theirs)
    return [
        version
        for version, period in ours.items()
        if version not in theirs and (every or version > newest.get(period, ""))
    ]


def _newest(versions: Mapping[str, str]) -> dict[str, str]:
    """The last version of each period."""
    return {versions[version]: version for version in sorted(versions)}


def build_problems(tables: Tables, lake: Path) -> list[str]:
    """Why the served build is not the one the lake and the contracts would now give."""
    log = release.serving_log(lake / "builds")
    found = latest_build(lake)
    failed = _failed_since(lake, log[-1]["at"] if log else "0001-01-01T00:00Z")
    now = _Now.of(tables, lake) if found or failed else None
    problems = []
    if log and log[-1]["action"] == "hold":
        said = "is in use, though" if log[-1]["build_id"] == log[-1]["to"] else "is held:"
        problems.append(f"{log[-1]['build_id']} {said} {log[-1]['reason']}")
    # Once its bad file is set aside or its contract mended, a build would no longer fail so.
    if failed and now and ("pinned" not in failed or now.is_what(failed["pinned"])):
        why = "; ".join(failed.get("why", ["see its failure.json"]))
        problems.append(f"the last build, {failed['build_id']}, failed: {why}")
    if not found or not now:
        return [*problems, release.lost(lake / "builds") or "no build has passed; build one"]
    manifest, _ = found
    return problems + _other_project(tables, manifest, now) + _other_inputs(lake, manifest, now)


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
            f"  {'reported' if r.reported else 'warning'} {r.contract}.{r.rule}: {r.shown}, "
            f"expected {r.condition}"
            for r in found[0].quality
            if r.broken
        ]
        out += [f"  {line}" for line in looked.told(found[0].not_judged)]
        tables_of = kept.tables_file(lake / "builds" / found[0].build_id)
        once = {r.contract for r in found[0].quality if r.value_hidden}
        out += [f"  LATE {line}" for _, line in late(tables_of, tables, once)]
        diff = lake / "builds" / found[0].build_id / "diff.json"
        if diff.is_file():
            out += [
                f"  warning {line}" for line in release.told_empty(json.loads(diff.read_text()))
            ]
    return out
