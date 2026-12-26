"""What a repository's own readers take from a build: files that `covenant push` writes into the
dataset beside the kept tables, each time a build was served or run.

    remote:
      datasets:
        shop-lake:
          served: true
          exports:
            - {path: "marts/{table}.parquet", tables: ["marts.*"]}
            - {path: "personal/{table}.parquet", tables: ["own.*"], with: run}
            - {files: "shop.release:files", with: release}

`with: release`, the default, goes in the same commit as LATEST and the line of the serving log that
says so, so no reader finds one without the other. Its tables are those of the build that LATEST
names as the push goes: one that was served and left again before any push is not written out.

`with: run` goes after every run of dbt, one that failed too, with the tables that it could build.
Those of a draft are not written.

`files` names a function of the project's own that gives more files, for a layout that is only its
own. It is called for everything that happened since the last push, so that it may keep a record:
for each run, a draft's too (`event.entry["draft"]`), and for each time a build was served, whether
that build is still the one in use (`event.in_use`) or not. Nothing here is told of a build that was
served without a test that `build.servable_if` asks for, nor of the second run of `--rebuild`.

They are written over and never read back: a reader's own process may change one, as when a person
asks for their rows to be deleted, and nothing here takes that for damage or puts it back.

From coffee-data-tracker's quality.serve and record_build, which write
marts/, releases/ and builds/.
"""

import json
import sys
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import Any

from covenant.build import kept, release
from covenant.project import Export, load_named
from covenant.sqltext import literal, quote


@dataclass(frozen=True)
class Event:
    """One thing that happened to a build: it was served (`release`), or dbt ran (`run`)."""

    kind: str
    build_id: str
    # builds/<id>/ on this machine, or where it would be.
    directory: Path
    # The line of the serving log, or of the log of runs.
    entry: Mapping[str, Any]
    # Whether it is the build that LATEST names as the push goes.
    in_use: bool


def _records(own: Path, there: bytes) -> Iterator[tuple[dict[str, Any], bool]]:
    """The records of a log here, each with whether the dataset's copy of the log lacks it."""
    known = {*there.splitlines()}
    lines = own.read_bytes().splitlines() if own.is_file() else []
    return ((json.loads(line), line not in known) for line in lines if line)


def _moves(log: Iterable[tuple[dict[str, Any], bool]]) -> Iterator[dict[str, Any]]:
    """What the dataset has not heard of a build that was served, but for one that was served
    without a test it has to pass: that one stays on this machine, also once another is in use."""
    without = False
    for entry, is_new in log:
        if entry["action"] not in release.MOVES:
            continue
        if entry["action"] != "reexport":  # which serves what is in use as it is
            without = bool(entry.get("without"))
        if is_new and not without:
            yield entry


def events(lake: Path, log: bytes, runs: bytes) -> list[Event]:
    """What happened here since the dataset's logs were last written."""
    builds = lake / "builds"
    latest = release.latest_id(builds)

    def event(kind: str, build_id: str, entry: dict[str, Any]) -> Event:
        return Event(kind, build_id, builds / build_id, entry, build_id == latest)

    ran = [event("run", e["build_id"], e) for e, new in _records(lake / kept.RUNS, runs) if new]
    moved = _moves(_records(lake / kept.LOG, log))
    return ran + [event("release", e["to"], e) for e in moved]


def _written(event: Event, export: Export, folder: Path, limit: str) -> dict[str, Path]:
    """The tables of a build that an export asks for, each as a file under `folder`."""
    import duckdb

    source = kept.tables_file(event.directory)
    names = sorted(kept.held(source)) if source.is_file() else []
    found = {}
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        if not any(fnmatch(name, pattern) for pattern in export.tables):
            continue
        schema, table = name.split(".", 1)
        day = str(event.entry["at"])[:10]
        path = export.path.format(schema=schema, table=table, build=event.build_id, date=day)
        target = folder / f"{name}.parquet"
        try:
            with duckdb.connect(str(source), read_only=True) as con:
                con.execute("SET TimeZone = 'UTC'")
                con.execute(f"SET memory_limit = '{limit}'")
                con.execute(
                    f"COPY (FROM {quote(schema)}.{quote(table)}) TO {literal(str(target))} "
                    "(FORMAT parquet, COMPRESSION zstd)"
                )
        except duckdb.Error as exc:
            # A run that failed may hold a view of what was never built.
            if event.kind == "release":
                raise ValueError(f"{name} of {event.build_id} can't be exported: {exc}") from None
            print(f"{name}: not exported ({type(exc).__name__})", file=sys.stderr)
            continue
        found[path] = target
    return found


def _refuse_others(paths: Iterable[str], own_folders: Collection[str]) -> None:
    for name in paths:
        path = PurePosixPath(name)
        ours = kept.is_name(name) or name in (kept.LOG, kept.RUNS)
        if path.is_absolute() or ".." in path.parts or ours or path.parts[0] in own_folders:
            raise ValueError(f"remote: exports: {name} is not a path that an export may write")


def files(
    happened: Iterable[Event],
    exports: Iterable[Export],
    folder: Path,
    *,
    own_folders: Collection[str],
    memory_limit: str,
) -> dict[str, Path]:
    """What to send for what happened. Of several runs the last one's tables stand, where they are
    written to one path."""
    found: dict[str, Path] = {}
    for n, event in enumerate(happened):
        for m, export in enumerate(e for e in exports if e.when == event.kind):
            into = folder / f"export-{n}-{m}"
            if export.files:
                into.mkdir(parents=True, exist_ok=True)
                made = load_named(export.files, "remote")(event, into)
                found |= {str(name): Path(path) for name, path in made.items()}
            elif event.in_use if event.kind == "release" else not event.entry.get("draft"):
                found |= _written(event, export, into, memory_limit)
    _refuse_others(found, own_folders)
    return found
