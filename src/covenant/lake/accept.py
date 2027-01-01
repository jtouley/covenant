"""The check every load passes before it gets a manifest, whatever its adapter type.

- Every contracted field is in every table the raw contracts read, and the files read as their
  declared format.
- The load has rows.
- A source that says `judged: true` keeps every error rule of its contracts (typed.py).
- No table of it has lost most of the rows the accepted copy of its period holds (covenant.yaml,
  ingest.row_drop_refuse_fraction). When the drop is right, the owner takes the load with
  `covenant ingest --reparse <source> <load> --accept-drop WHY`.
- An archive does not unpack to more than UNPACKED times what the source may download.

A load that fails keeps its bytes and its landing file, and no build can read it.
"""

import tempfile
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

import duckdb
from pydantic import HttpUrl

from covenant.contracts import Table
from covenant.lake import store
from covenant.lake.formats import (
    Format,
    Unreadable,
    Wanted,
    count,
    member_name,
    member_sizes,
)
from covenant.lake.reading import source_format
from covenant.lake.sources import Context, Scope
from covenant.lake.store import Load, RawFetch, RawPayload

UNPACKED = 20  # tables of text pack to a fifth or a tenth of their size, seldom to less


def wanted(table: Table) -> Wanted:
    return Wanted(
        member=str(table.custom("member")),
        fields={c.name: c.source_field for c in table.columns},
        may_be_absent=frozenset(c.name for c in table.columns if c.custom("mayBeAbsent")),
        texts=frozenset(c.name for c in table.columns if "BLOB" not in c.kind),
    )


def _rows(context: Context, fmt: Format, fetches: list[RawFetch]) -> dict[str, int]:
    """Each table's rows over every response. Each holds some."""
    with (
        tempfile.TemporaryDirectory(prefix="covenant-check-") as folder,
        duckdb.connect() as con,
    ):
        return {t.id: _table_rows(con, t, fmt, fetches, Path(folder)) for t in context.tables}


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


def _sizes(context: Context, members: Mapping[str, int]) -> dict[str, int]:
    """The bytes of each contracted table's file in an archive, of those it holds."""
    one_table, found = source_format(context.source).one_table, {}
    for table in context.tables:
        with suppress(Unreadable):
            found[table.id] = members[member_name(members, wanted(table).member, one_table)]
    return found


def _refuse_too_large(context: Context, archives: list[dict[str, int]]) -> None:
    """By the size an archive states for each file, before one is unpacked: zipfile gives no more
    bytes than that."""
    limit = UNPACKED * context.source.max_bytes
    for members in archives:
        for table, size in _sizes(context, members).items():
            if size > limit:
                raise ValueError(
                    f"{table}: its file unpacks to {size:,} bytes, and {UNPACKED} times the "
                    f"source's max_bytes is {limit:,}"
                )


def lost_too_much(here: int, there: int, least: float) -> bool:
    """Whether a load holds less than the share `least` of the rows of the copy accepted before."""
    return here < there * least


def check_drop(
    context: Context,
    period: str,
    records: int,
    rows: Mapping[str, int] | None = None,
    members: Mapping[str, int] | None = None,
) -> None:
    """Refuse a load that lost most of the accepted copy's rows, over all or in one table. A copy
    accepted before each table's rows were kept tells the size of an archive's files instead."""
    held = {e.period: e for e in store.newest_per_period(context.lake, context.source.id)}
    if period not in held:
        return
    copy, unit = held[period], "rows"
    now, before = rows or {}, copy.rows
    if not before:
        now, before, unit = _sizes(context, members or {}), _sizes(context, copy.members), "bytes"
    compared = [("rows", records, copy.records or 0)]
    compared += [(f"{unit} of {name}", now[name], before.get(name, 0)) for name in now]
    for what, here, there in compared:
        if lost_too_much(here, there, context.ingest.row_drop_refuse_fraction):
            raise ValueError(
                f"{period} holds {here:,} {what} and the accepted copy {there:,}; rows may be "
                "missing. If the drop is right, take it with --reparse and --accept-drop WHY"
            )


def accept_load(context: Context, scope: Scope, data: list[RawFetch], fmt: Format) -> Load:
    """Check the responses that hold data (not an index page), then write the manifest."""
    if not context.tables:
        raise ValueError(f"no raw contract reads {context.source.id}, so nothing can check it")
    archives = [member_sizes(fetch.content) for fetch in data] if fmt.zip else []
    _refuse_too_large(context, archives)
    rows, members = _rows(context, fmt, data), archives[0] if archives else {}
    records = sum(rows.values())
    if "accept_drop" not in scope:
        check_drop(context, scope["period"], records, rows, members)
    return save_load(
        context,
        scope["period"],
        data,
        records=records,
        rows=rows,
        members=members,
        accept_drop="accept_drop" in scope,
    )


def save_load(
    context: Context,
    period: str,
    data: list[RawFetch],
    *,
    records: int | None = None,
    rows: dict[str, int] | None = None,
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
        rows=rows or {},
        members=members or {},
        limits=dict(context.judged_by) if context.judged_by else None,
    )
    if context.source.judged:
        from covenant.lake.typed import judge  # it reads contracts as this module does

        judge(context, entry, accept_drop)
    return store.save_manifest(context.lake, context.source.id, entry)
