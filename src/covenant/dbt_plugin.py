"""The dbt-duckdb plugin that hands dbt each raw table from the lake (`covenant_raw`).

Each generated staging model reads `source('raw', <table>)`. The source's meta names the catalog
source, the member and, for each contract column, the publisher's field. This plugin resolves it
to the files the build pin names (COVENANT_BUILD_PIN, written by `covenant build` before dbt
runs), or, without a pin, the newest file of each period with a warning that such a run is never
served.

covenant.lake.reading reads the files. Every field arrives as the publisher's text; typing
happens in staging. Every row carries its file's dataset version, raw SHA-256 and period, so every
model built on it can name its source.

From QuantFlux's dbt_raw.py.
"""

import atexit
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any

import duckdb
import pyarrow
from dbt.adapters.duckdb.connections import DuckDBConnectionManager
from dbt.adapters.duckdb.plugins import BasePlugin
from dbt.adapters.duckdb.utils import SourceConfig

from covenant.incremental import KNOWN_LOADS
from covenant.lake.formats import Wanted
from covenant.lake.reading import PinnedLoadRefused, batches, schema
from covenant.lake.sources import load_catalog
from covenant.lake.store import Load, manifests, newest_per_period
from covenant.project import Project


def read_pin(path: Path) -> dict[str, list[Load]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        source: [Load.model_validate(entry) for entry in entries]
        for source, entries in data["inputs"].items()
    }


def read_known(pin: Path) -> dict[str, list[str]]:
    """The loads that each history carried from the build in use was made from (build/carry.py).
    None in a run of dbt by hand, which carries nothing."""
    carried = os.environ.get("COVENANT_CARRIED", "").split(",")
    path = pin.with_name(KNOWN_LOADS)
    known: dict[str, list[str]] = json.loads(path.read_text()) if path.is_file() else {}
    return {name: loads for name, loads in known.items() if name in carried}


def once(load: Callable[[str, SourceConfig], Any]) -> Callable[[str, SourceConfig], None]:
    """dbt-duckdb reads a source and writes its raw table for every model that names it, and two
    models at once would both create it. The first to ask writes it, and the others wait for it."""
    locks: dict[str, Lock] = {}
    written: set[str] = set()

    def load_once(plugin: str, source: SourceConfig) -> None:
        name = source.table_name()
        with locks.setdefault(name, Lock()):
            if name not in written:
                load(plugin, source)
                written.add(name)

    return load_once


class Plugin(BasePlugin):
    """Resolves `source('raw', <table>)` to the pinned files."""

    def initialize(self, plugin_config: dict[str, Any]) -> None:
        # `covenant --config FILE build` names the file, and dbt reads by the same one.
        config = os.environ.get("COVENANT_CONFIG")
        root = str(plugin_config.get("project") or ".")
        self.project = Project.load(root, Path(config) if config else None)
        lake = str(plugin_config.get("lake") or "")
        self.lake = Path(lake) if lake else self.project.lake()
        self.catalog = load_catalog(self.project)
        pin = str(plugin_config.get("pin") or "")
        self.inputs = read_pin(Path(pin)) if pin else None
        self.known = read_known(Path(pin)) if pin else {}
        if self.inputs is None:
            print(
                "WARNING: no build pin: reading the newest file of each period. Only covenant "
                "build makes a build that is served.",
                file=sys.stderr,
            )
        self.copies = Path(tempfile.mkdtemp(prefix="covenant-raw-"))
        atexit.register(shutil.rmtree, self.copies, True)
        # The plugin reads with its own in-memory DuckDB and streams Arrow batches to
        # dbt-duckdb, which writes them into the warehouse as raw.<table>.
        self._con = duckdb.connect()

    def configure_connection(self, conn: duckdb.DuckDBPyConnection) -> None:
        conn.execute("CREATE SCHEMA IF NOT EXISTS raw")
        env = DuckDBConnectionManager.env()
        env.__dict__.setdefault("load_source", once(env.load_source))

    def _entries(self, source: str, every: bool, new_for: str | None = None) -> list[Load]:
        """`every` load of each period, or its newest; less those that the history `new_for` holds
        by now."""
        if new_for in self.known:
            held = set(self.known[new_for])
            return [e for e in self._entries(source, every) if e.dataset_version not in held]
        if self.inputs is None:
            kept = manifests(self.lake, source) if every else newest_per_period(self.lake, source)
            return list(kept)
        if source not in self.inputs:
            raise PinnedLoadRefused(f"{source} is not in the build pin")
        if every:
            return self.inputs[source]
        # Oldest first in the pin, which names every load where a history is made from them.
        return list({entry.period: entry for entry in self.inputs[source]}.values())

    def load(self, source_config: SourceConfig) -> pyarrow.RecordBatchReader:
        meta = source_config.meta
        source = str(meta["catalog_source"])
        if source not in self.catalog:
            raise PinnedLoadRefused(f"the catalog has no source {source}")
        wanted = Wanted(
            member=str(meta["member"]),
            fields={str(k): str(v) for k, v in meta["columns"].items()},
            may_be_absent=frozenset(meta.get("may_be_absent") or []),
        )
        entries = self._entries(source, bool(meta.get("every_load")), meta.get("new_for"))
        if not entries and not meta.get("new_for"):
            print(f"WARNING: {source} has no files in the lake", file=sys.stderr)
        # dbt may load two tables at once, so each has a folder and a cursor of its own.
        folder = self.copies / source_config.identifier
        folder.mkdir(exist_ok=True)
        rows = batches(self._con.cursor(), self.lake, self.catalog[source], entries, wanted, folder)
        return pyarrow.RecordBatchReader.from_batches(schema(wanted), rows)
