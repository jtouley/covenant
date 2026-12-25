"""The check every load passes before it gets a manifest, whatever its adapter type.

- Every contracted field is in every table the raw contracts read, and the files read as their
  declared format.
- The load has rows.
- A source that says `judged: true` keeps every error rule of its contracts (typed.py).
- It has not lost most of the rows the accepted copy of its period holds (covenant.yaml,
  ingest.row_drop_refuse_fraction). When the drop is right, the owner takes the load with
  `covenant ingest --reparse <source> <load> --accept-drop WHY`.

A load that fails keeps its bytes and its landing file, and no build can read it.
"""

import tempfile
from pathlib import Path

import duckdb
from pydantic import HttpUrl

from covenant.contracts import Table
from covenant.lake import store
from covenant.lake.formats import Format, Unreadable, Wanted, count, member_sizes
from covenant.lake.sources import Context, Scope
from covenant.lake.store import Load, RawFetch, RawPayload


def wanted(table: Table) -> Wanted:
    return Wanted(
        member=str(table.custom("member")),
        fields={c.name: c.source_field for c in table.columns},
        may_be_absent=frozenset(c.name for c in table.columns if c.custom("mayBeAbsent")),
    )


def _rows(context: Context, fmt: Format, fetches: list[RawFetch]) -> int:
    """Rows over every table and response, each table holding some."""
    with (
        tempfile.TemporaryDirectory(prefix="covenant-check-") as folder,
        duckdb.connect() as con,
    ):
        return sum(_table_rows(con, t, fmt, fetches, Path(folder)) for t in context.tables)


def _table_rows(
    con: duckdb.DuckDBPyConnection, table: Table, fmt: Format, fetches: list[RawFetch], folder: Path
) -> int:
    want, rows, seen = wanted(table), 0, set[str]()
    for number, fetch in enumerate(fetches):
        target = folder / f"{number}.{fmt.format}"
        about = want.about(fetch.retrieved_at, fetch.last_modified)
        try:
            here, fields = count(con, fetch.content, fmt, about, target)
        except Unreadable as exc:
            raise ValueError(f"{table.id}: {exc}") from exc
        rows, seen = rows + here, seen | fields
        target.unlink(missing_ok=True)
    if rows == 0:
        raise ValueError(f"{table.id}: {want.member} holds no rows")
    if lacks := set(want.fields) - seen - want.may_be_absent:
        named = ", ".join(sorted(want.fields[name] for name in lacks))
        raise ValueError(f"{table.id}: no record has {named}")
    return rows


def check_drop(context: Context, period: str, records: int) -> None:
    held = {e.period: e for e in store.newest_per_period(context.lake, context.source.id)}
    before = held[period].records if period in held else None
    if before and records < before * context.ingest.row_drop_refuse_fraction:
        raise ValueError(
            f"{period} holds {records:,} rows and the accepted copy {before:,}; rows may be "
            "missing. If the drop is right, take it with --reparse and --accept-drop WHY"
        )


def accept_load(context: Context, scope: Scope, data: list[RawFetch], fmt: Format) -> Load:
    """Check the responses that hold data (not an index page), then write the manifest."""
    if not context.tables:
        raise ValueError(f"no raw contract reads {context.source.id}, so nothing can check it")
    records = _rows(context, fmt, data)
    if "accept_drop" not in scope:
        check_drop(context, scope["period"], records)
    return save_load(
        context,
        scope["period"],
        data,
        records=records,
        members=member_sizes(data[0].content) if fmt.zip else {},
        accept_drop="accept_drop" in scope,
    )


def save_load(
    context: Context,
    period: str,
    data: list[RawFetch],
    *,
    records: int | None = None,
    members: dict[str, int] | None = None,
    accept_drop: bool = False,
) -> Load:
    """Write the manifest of a load that passed its adapter type's own checks, and for a judged
    source those of its contracts."""
    payloads = tuple(
        RawPayload(
            source_url=HttpUrl(f.url),
            retrieved_at=f.retrieved_at,
            raw_sha256=f.sha256,
            last_modified=f.last_modified,
        )
        for f in data
    )
    for fetch in data:
        store.write_raw(context.lake, fetch)
    first = payloads[0]
    entry = Load(
        source_url=first.source_url,
        retrieved_at=first.retrieved_at,
        raw_sha256=first.raw_sha256,
        last_modified=first.last_modified,
        period=period,
        dataset_version=store.new_version(first.retrieved_at),
        pages=() if members else payloads,
        records=records,
        members=members or {},
    )
    if context.source.judged:
        from covenant.lake.typed import judge  # it reads contracts as this module does

        judge(context, entry, accept_drop)
    return store.save_manifest(context.lake, context.source.id, entry)
