"""The rows of stored loads, as the publisher's text with each row's provenance.

The one reader of the raw store, for dbt (dbt_plugin.py) and for a tool that reads a load without
a build (typed.py). Each file is read into memory, its SHA-256 checked, and its table taken from
those same bytes: what is read is what was hashed. One response is in memory at a time.
"""

from collections.abc import Iterable, Iterator
from pathlib import Path

import duckdb
import pyarrow

from covenant.lake.formats import Columns, Format, Wanted, read
from covenant.lake.sources import Source
from covenant.lake.store import Load, read_raw
from covenant.sqltext import literal, quote

PROVENANCE = ("_snapshot_id", "_raw_sha256", "_period")


class PinnedLoadRefused(ValueError):
    """A stored file is not what its contract reads."""


def source_format(source: Source) -> Format:
    """How the source's files are read. A source whose settings hold no format sends JSON."""
    settings = source.source
    if isinstance(settings, Format):
        return Format.model_validate(settings.model_dump(include=set(Format.model_fields)))
    return Format(format="json")


def schema(wanted: Wanted) -> pyarrow.Schema:
    return pyarrow.schema([(name, pyarrow.string()) for name in [*wanted.fields, *PROVENANCE]])


def batches(
    con: duckdb.DuckDBPyConnection,
    lake: Path,
    source: Source,
    entries: Iterable[Load],
    wanted: Wanted,
    folder: Path,
) -> Iterator[pyarrow.RecordBatch]:
    """The rows of one table in every response of every load."""
    fmt, columns = source_format(source), schema(wanted)
    for entry in entries:
        for payload in entry.payloads:
            sha256 = payload.raw_sha256
            target = folder / f"{wanted.member.replace('/', '_')}.{sha256}"
            here = wanted.about(payload.retrieved_at, payload.last_modified)
            raw = read_raw(lake, sha256)
            try:
                got = read(con, raw, fmt, here, target)
            except ValueError as exc:
                raise PinnedLoadRefused(f"{source.id}, {entry.period}: {exc}") from exc
            stamp = (entry.dataset_version, sha256, entry.period)
            if isinstance(got, dict):
                yield _json_batch(got, stamp, columns)
            else:
                stamped = ", ".join(
                    f"{literal(v)} AS {quote(n)}" for n, v in zip(PROVENANCE, stamp, strict=True)
                )
                for batch in con.sql(f"SELECT *, {stamped} FROM ({got})").to_arrow_reader():
                    yield batch.cast(columns)
            target.unlink(missing_ok=True)


def _json_batch(got: Columns, stamp: tuple[str, ...], columns: pyarrow.Schema) -> pyarrow.Table:
    rows = len(next(iter(got.values()), []))
    filled = got | {n: [v] * rows for n, v in zip(PROVENANCE, stamp, strict=True)}
    return pyarrow.RecordBatch.from_pydict(filled, schema=columns)
