"""Ingestion's record of what it got in: every response saved, one file a load.

`lake/landing/<source>/<load>.json` lists each response of one load (URL, time,
sha256, size), how many were expected where that is known, how many arrived,
whether all did, and the `problem` when the load was interrupted or its check
failed. It is written as each response arrives, before anything reads it, so
nothing that happens afterwards can stop or undo it.

Only an accepted load gets a manifest under manifests/<source>/, which the
landing file then names. Builds and readers see manifests only, so a load with
a problem can never be pinned. Reading the saved bytes again (ingest.reparse)
needs no network.

From QuantFlux's landing.py, itself ported from health-data-registry's.
"""

import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from covenant.lake.sources import Scope, Source
from covenant.lake.store import RawFetch, atomic_write, write_raw


class Landing:
    """One load's landing file, rewritten whole as each response arrives."""

    def __init__(
        self, lake: Path, source: Source, scope: Scope, expected: int | None = None
    ) -> None:
        self.lake = lake
        self.load = f"{datetime.now(UTC):%Y%m%dT%H%M%S.%fZ}-{os.getpid()}"
        self.path = lake / "landing" / source.id / f"{self.load}.json"
        self.doc: dict[str, Any] = {
            "dataset": source.id,
            "method": source.adapter,
            "scope": scope,
            "expected": expected,
            "got": 0,
            "fetched_all": False,
            "problem": None,
            "manifest": None,
            "fetches": [],
        }

    @classmethod
    def reopen(cls, lake: Path, source: Source, load: str) -> "Landing":
        """A load already landed, by the name `covenant ingest` printed for it."""
        self = cls.__new__(cls)
        self.lake, self.load = lake, load
        self.path = lake / "landing" / source.id / f"{load}.json"
        if "/" in load or not self.path.is_file():
            raise ValueError(f"{source.id} has no landed load named {load}")
        self.doc = json.loads(self.path.read_text(encoding="utf-8"))
        return self

    def keep(self, fetch: RawFetch) -> RawFetch:
        write_raw(self.lake, fetch)
        self.doc["fetches"].append(
            {
                "url": fetch.url,
                "retrieved_at": fetch.retrieved_at.astimezone(UTC).isoformat(),
                "sha256": fetch.sha256,
                "size": len(fetch.content),
            }
        )
        self.doc["got"] = len(self.doc["fetches"])
        self.save()
        return fetch

    def save(self, **changed: Any) -> None:
        """Write the file, with `fetched_all`, `problem` or `manifest` changed."""
        self.doc.update(changed)
        atomic_write(self.path, json.dumps(self.doc, indent=2) + "\n")


def landings(lake: Path, source_id: str) -> Iterator[tuple[str, dict[str, Any]]]:
    """Every load's name and landing file, oldest first."""
    for path in sorted((lake / "landing" / source_id).glob("*.json")):
        yield path.stem, json.loads(path.read_text(encoding="utf-8"))
