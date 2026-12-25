"""The dbt-duckdb plugin that hands dbt each raw table from the lake (`covenant_raw`).

Each generated staging model reads `source('raw', <table>)`. The source's meta names the catalog
source, the member and, for each contract column, the publisher's field. This plugin resolves it
to the files the build pin names (COVENANT_BUILD_PIN, written by `covenant build` before dbt
runs), or, without a pin, the newest file of each period with a warning that such a run is never
served.

Each file is read from the raw store into memory and its SHA-256 checked, and the member taken
from those same bytes: the bytes dbt reads are the bytes that were hashed. Every field arrives as
the publisher's text; typing happens in staging. Every row carries its file's dataset version,
raw SHA-256 and period, so every model built on it can name its source.

From QuantFlux's dbt_raw.py.
"""

import atexit
import json
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import duckdb
import pyarrow
from dbt.adapters.duckdb.plugins import BasePlugin
from dbt.adapters.duckdb.utils import SourceConfig

from covenant.lake.formats import Columns, Format, Wanted, read
from covenant.lake.sources import Source, load_catalog
from covenant.lake.store import Load, newest_per_period, read_raw
from covenant.project import Project
from covenant.sqltext import literal, quote

PROVENANCE = ("_snapshot_id", "_raw_sha256", "_period")


class PinnedLoadRefused(RuntimeError):
    """A pinned file is missing, or no longer holds the pinned bytes."""


def read_pin(path: Path) -> dict[str, list[Load]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return {
        source: [Load.model_validate(entry) for entry in entries]
        for source, entries in data["inputs"].items()
    }


def source_format(source: Source) -> Format:
    """How the source's files are read. A source whose settings hold no format sends JSON."""
    settings = source.source
    if isinstance(settings, Format):
        return Format.model_validate(settings.model_dump(include=set(Format.model_fields)))
    return Format(format="json")


class Plugin(BasePlugin):
    """Resolves `source('raw', <table>)` to the pinned files."""

    def initialize(self, plugin_config: dict[str, Any]) -> None:
        self.project = Project.load(str(plugin_config.get("project") or "."))
        lake = str(plugin_config.get("lake") or "")
        self.lake = Path(lake) if lake else self.project.lake()
        self.catalog = load_catalog(self.project)
        pin = str(plugin_config.get("pin") or "")
        self.inputs = read_pin(Path(pin)) if pin else None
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

    def _entries(self, source: str) -> list[Load]:
        if self.inputs is None:
            return newest_per_period(self.lake, source)
        if source not in self.inputs:
            raise PinnedLoadRefused(f"{source} is not in the build pin")
        return self.inputs[source]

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
        entries = self._entries(source)
        if not entries:
            print(f"WARNING: {source} has no files in the lake", file=sys.stderr)
        names = [*wanted.fields, *PROVENANCE]
        schema = pyarrow.schema([(name, pyarrow.string()) for name in names])
        batches = self._batches(source_config.identifier, source, entries, wanted, schema)
        return pyarrow.RecordBatchReader.from_batches(schema, batches)

    def _batches(
        self,
        table: str,
        source: str,
        entries: list[Load],
        wanted: Wanted,
        schema: pyarrow.Schema,
    ) -> Iterator[pyarrow.RecordBatch]:
        """The rows of every response of every load, one response in memory at a time."""
        fmt = source_format(self.catalog[source])
        con = self._con.cursor()
        for entry in entries:
            for payload in entry.payloads:
                sha256 = payload.raw_sha256
                target = self.copies / f"{table}.{sha256}"
                raw = read_raw(self.lake, sha256)
                try:
                    got = read(con, raw, fmt, wanted, target)
                except ValueError as exc:
                    raise PinnedLoadRefused(f"{table}, {entry.period}: {exc}") from exc
                stamp = (entry.dataset_version, sha256, entry.period)
                if isinstance(got, dict):
                    yield _json_batch(got, stamp, schema)
                else:
                    stamped = ", ".join(
                        f"{literal(v)} AS {quote(n)}"
                        for n, v in zip(PROVENANCE, stamp, strict=True)
                    )
                    sql = f"SELECT *, {stamped} FROM ({got})"
                    for batch in con.sql(sql).fetch_arrow_reader():
                        yield batch.cast(schema)
                target.unlink(missing_ok=True)


def _json_batch(got: Columns, stamp: tuple[str, ...], schema: pyarrow.Schema) -> Any:
    rows = len(next(iter(got.values()), []))
    columns = got | {n: [v] * rows for n, v in zip(PROVENANCE, stamp, strict=True)}
    return pyarrow.RecordBatch.from_pydict(columns, schema=schema)
