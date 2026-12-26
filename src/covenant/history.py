"""Every version a row has had, worked out from loads that each hold the whole table.

A model contract with `history: {from: snapshots}` gives one row per key and span of loads in which
the tracked columns stayed the same: when it began, when it ended, and what happened at both ends.
What changed between two days is then a filter on `valid_from` and `valid_to`.

It follows from the dated files alone, so every build gives the same rows and a rebuild loses none.
A load is one value of `seen`, or, for a source covenant ingests, one accepted file of a period.
A key that a load lacks ended with it; `per` names the part of the key that says whose load it is,
so that a shop nobody reached that day ends nothing.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from covenant.contracts import Allowance, Column, ContractError, Table, Tables, raw_sources
from covenant.lake.store import Load, manifests, newest_per_period
from covenant.sqltext import literal, quote
from covenant.staging import typed

FROM, TO = "valid_from", "valid_to"
# How a version began: in the first load there is, in a later one, with other values than before,
# or after loads that lacked it.
BEGAN = ("first_load", "added", "changed", "returned")
ENDED = ("changed", "removed")
MADE = {FROM, TO, "is_current", "change", "changed_columns", "ending"}
ASKED = {FROM, TO, "change", "ending"}
SHAPE = (
    "history is {from: snapshots, seen: <the source's column that dates a load>}, with, where "
    "needed, per: [columns of the key], tracks: [columns] and mayEnd: {limit, reason}"
)
ELSEWHERE = ("grain", "latest", "asofJoin", "derivedOutput")
EVERY_LOAD = "_every_load"  # after a raw table's name: its rows in every load of each period
USUAL = Allowance("the usual limit", share=0.5)


@dataclass(frozen=True)
class History:
    table: Table
    source: Table
    seen: str | None
    per: tuple[str, ...]
    tracks: tuple[str, ...]
    may_end: Allowance

    @classmethod
    def of(cls, table: Table, source: Table) -> "History":
        given = table.custom("history")
        if (
            not isinstance(given, dict)
            or given.get("from") != "snapshots"
            or set(given) - {"from", "seen", "per", "tracks", "mayEnd"}
            or not all(_names(given.get(name, [])) for name in ("per", "tracks"))
        ):
            raise ContractError(SHAPE)
        own = [c.name for c in table.columns if c.name not in MADE]
        key = {c.name for c in table.key}
        limit = given.get("mayEnd")
        found = cls(
            table,
            source,
            given.get("seen"),
            tuple(given.get("per", [])),
            tuple(given.get("tracks") or (name for name in own if name not in key)),
            USUAL if limit is None else Allowance.read("mayEnd", limit),
        )
        found._check(set(own), key)
        return found

    @property
    def key(self) -> list[Column]:
        return [c for c in self.table.key if c.name != FROM]

    def _check(self, own: set[str], key: set[str]) -> None:
        table, source = self.table, self.source
        if idle := [name for name in ELSEWHERE if table.custom(name)]:
            raise ContractError(f"{', '.join(idle)}: history decides the rows; use two models")
        if derived := [c.name for c in table.columns if c.custom("from") or c.custom("expression")]:
            raise ContractError(f"{', '.join(derived)}: history takes its source's columns as is")
        if lacking := ASKED - {c.name for c in table.columns}:
            raise ContractError(f"history needs the columns {', '.join(sorted(lacking))}")
        if FROM not in key or key & (MADE - {FROM}) or key == {FROM}:
            raise ContractError(f"the primary key of a history is the key of a row and {FROM}")
        if unknown := {*self.per} - (key - {FROM}):
            raise ContractError(f"per names {', '.join(sorted(unknown))}, no part of the key")
        if unknown := {*self.tracks} - (own - key):
            raise ContractError(
                f"tracks names {', '.join(sorted(unknown))}: only a column of this table outside "
                "its key, and none that history makes"
            )
        if taken := MADE & {c.name for c in source.columns}:
            raise ContractError(f"{source.id} has a column {', '.join(sorted(taken))} of its own")
        self._check_seen()
        needed = [c.source_field for c in self.key] + ([self.seen] if self.seen else [])
        if empty := [name for name in needed if not source.column(name).never_empty]:
            raise ContractError(
                f"history needs {', '.join(empty)} in every row of {source.id}: required there"
            )

    def _check_seen(self) -> None:
        source, began = self.source, self.table.column(FROM)
        kind = "TIMESTAMP"
        if source.reads_text:
            if self.seen is not None or self.per:
                raise ContractError(
                    f"{source.id} is ingested by covenant, which dates each load and compares it "
                    "with the one before of its period: leave out seen and per"
                )
            if source.custom("latestBy"):
                raise ContractError(f"{source.id} keeps the latest row per key, not whole loads")
        elif not isinstance(self.seen, str):
            raise ContractError(SHAPE)
        else:
            kind = source.column(self.seen).kind
        if {began.kind, self.table.column(TO).kind} != {kind}:
            raise ContractError(f"{FROM} and {TO} are each a {kind}, as the date of a load is")

    def sql(self) -> list[str]:
        """The model's SQL, below its first line."""
        rows, seen, scope = self.read()
        keys = [quote(c.name) for c in self.key]
        whose = ", ".join([*(quote(name) for name in self.per), *scope])
        by = f"partition by {whose} " if whose else ""
        row = ", ".join([*keys, *scope])
        tracks = ", ".join(quote(name) for name in self.tracks)
        same = f"row({tracks}) is not distinct from lag(row({tracks})) over in_order"
        if not self.tracks:
            same = "true"
        twice = literal(f"{self.table.id}: {self.source.id} holds a key twice in one load")
        using = f" using ({whose}, __load)" if whose else " using (__load)"
        names = ", ".join(
            f"case when {quote(n)} is distinct from lag({quote(n)}) over in_order "
            f"then {literal(n)} end"
            for n in self.tracks
        )
        return [
            f"with every_row as (\n{rows}\n),",
            "-- Counted before the filter, so that a row the filter leaves out has ended.",
            "loads as (",
            f"  select *, row_number() over ({by}order by __load) as __n",
            f"  from (select distinct {whose + ', ' if whose else ''}__load from every_row)",
            "),",
            "compared as (",
            "  select *,",
            "    __n - lag(__n) over in_order as __since,",
            f"    {same} as __same,",
            f"    list_filter([{names}]::varchar[], lambda name: name is not null) as __changed",
            f"  from (select * from every_row where __kept) join loads{using}",
            f"  window in_order as (partition by {row} order by __n)",
            "),",
            "versions as (",
            "  select *, sum(__begins::integer) over in_order as __version",
            "  from (",
            f"    select *, case when __since = 0 then error({twice})",
            "      else __since is distinct from 1 or not __same end as __begins",
            "    from compared",
            "  )",
            f"  window in_order as (partition by {row} order by __n)",
            "),",
            "spans as (",
            f"  select *, max(__n) over (partition by {row}, __version) as __last",
            "  from versions",
            "),",
            "ended as (",
            f"  select *, lead(__n) over (partition by {row} order by __n) as __following",
            "  from spans where __begins",
            ")",
            "select",
            ",\n".join(f"  CAST({self._value(c)} AS {c.type}) AS {quote(c.name)}"
                       for c in self.table.columns),
            "from ended as src",
            "left join loads as until",
            "  on until.__n = src.__last + 1"
            + "".join(
                f" and until.{n} = src.{n}" for n in [*map(quote, self.per), *scope]
            ),
        ]  # fmt: skip

    def read(self, files: str | None = None) -> tuple[str, str, list[str]]:
        """The source's rows in every load, what dates a load, and what else says whose it is.
        `files` names the raw source to read, where that is not every load of each period."""
        needed = [c.source_field for c in self.table.columns if c.name not in MADE]
        kept = self.table.custom("filter") or "true"
        renamed = [
            f"src.{quote(c.source_field)} AS {quote(c.name)}"
            for c in self.table.columns
            if c.name not in MADE
        ]
        if not self.source.reads_text:
            seen = f"src.{quote(str(self.seen))}"
            relation, scope = f"{{{{ ref('{self.source.model_name}') }}}}", []
        else:
            every = f"{{{{ source('raw', '{files or self.source.id + EVERY_LOAD}') }}}}"
            read = {*needed, *(c.name for c in self.source.columns)}
            columns = [
                f"{typed(c)} AS {quote(c.name)}" for c in self.source.columns if c.name in read
            ]
            relation = f"(select {', '.join([*columns, '_snapshot_id', '_period'])} from {every})"
            # A load's version begins with the moment it was fetched, to the microsecond.
            seen, scope = fetched_at("src._snapshot_id"), ["__period"]
            renamed.append("src._period AS __period")
        given = ", ".join([*renamed, f"{seen} AS __load", f"coalesce({kept}, false) AS __kept"])
        return f"  select {given}\n  from {relation} as src", seen, scope

    def _value(self, column: Column) -> str:
        made: Mapping[str, str] = {
            FROM: "src.__load",
            TO: "until.__load",
            "is_current": "until.__load is null",
            "change": "case when src.__since > 1 then 'returned' when src.__since = 1 then "
            "'changed' when src.__n = 1 then 'first_load' else 'added' end",
            "changed_columns": "case when src.__since = 1 then src.__changed else [] end",
            "ending": "case when until.__load is null then null when src.__following = "
            "src.__last + 1 then 'changed' else 'removed' end",
        }
        return made.get(column.name, f"src.{quote(column.name)}")

    def lost(self, relation: str) -> str:
        """How many loads ended more of the rows held till then than the contract allows."""
        limit = self.may_end
        if limit.rows is None and limit.share is None:
            return "select 0"
        most = f"{limit.rows}" if limit.rows is not None else f"{limit.share} * held"
        return (
            "select count(*) from (select removed, coalesce(sum(began - ended) over (order by day "
            "rows between unbounded preceding and 1 preceding), 0) as held from (select day, "
            "sum(began) as began, sum(ended) as ended, sum(removed) as removed from (select "
            f"{FROM} as day, 1 as began, 0 as ended, 0 as removed from {relation} union all "
            f"select {TO}, 0, 1, CASE WHEN ending = 'removed' THEN 1 ELSE 0 END from {relation} "
            f"where {TO} is not null) group by day)) where removed > {most}"
        )


def fetched_at(version: str) -> str:
    """The moment a load was fetched, which the name of its version begins with."""
    return f"strptime(left({version}, 20), '%Y%m%d%H%M%S%f')"


def _names(given: Any) -> bool:
    return isinstance(given, list) and all(isinstance(name, str) for name in given)


def history_of(table: Table, tables: Tables) -> History | None:
    return None if table.custom("history") is None else History.of(table, source_of(table, tables))


def source_of(table: Table, tables: Tables) -> Table:
    """The table that a generated one is worked out from."""
    named = {t.model_name: t for t in tables.values()}
    source = named.get(str(table.source)) or tables.get(str(table.source))
    if source is None:
        raise ContractError(f"No contract defines model {table.source}")
    return source


def _from_files(tables: Tables) -> list[History]:
    found = (history_of(table, tables) for table in tables.values() if not table.is_raw)
    return [history for history in found if history and history.source.reads_text]


def every_load(tables: Tables) -> set[str]:
    """The raw tables of which a history reads every load each time, and not only each period's
    newest. One that is incremental has a source of its own (incremental.py)."""
    return {h.source.id for h in _from_files(tables) if h.table.custom("incremental") is None}


def loads_read(tables: Tables, lake: Path) -> dict[str, list[Load]]:
    """What a build of the lake as it is now reads of each source: the newest file of each period,
    and every accepted one, oldest first, where a history is worked out from them."""
    every = {str(history.source.custom("catalogSource")) for history in _from_files(tables)}
    return {
        source: list(manifests(lake, source))
        if source in every
        else newest_per_period(lake, source)
        for source in raw_sources(tables)
    }
