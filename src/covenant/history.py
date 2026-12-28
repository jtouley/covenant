"""Every version a row has had, worked out from loads that each hold the whole table.

A model contract with `history: {from: snapshots}` gives one row per key and span of loads in which
the tracked columns stayed the same: when it began, when it ended, and what happened at both ends.
What changed between two days is then a filter on `valid_from` and `valid_to`.

It follows from the dated files alone, so every build gives the same rows and a rebuild loses none.
A load is one value of `seen`, or, for a source covenant ingests, one accepted file of a period.
A key that a load lacks ended with it; `per` names the part of the key that says whose load it is,
so that a shop nobody reached that day ends nothing. Two loads are compared as this table holds
them, in its own types.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from covenant.contracts import (
    Allowance,
    Column,
    ContractError,
    Table,
    Tables,
    model_named,
    raw_sources,
)
from covenant.lake.store import Load, manifests, newest_per_period
from covenant.settings import asked_of_dbt
from covenant.sqltext import literal, quote
from covenant.staging import EVERY_LOAD, raw_relation, typed

FROM, TO = "valid_from", "valid_to"
# How a version began: in the first load there is, in a later one, with other values than before,
# or after loads that lacked it.
BEGAN = ("first_load", "added", "changed", "returned")
ENDED = ("changed", "removed")
# The other columns that a history fills, and their types.
SAID = {
    "is_current": "BOOLEAN",
    "change": "VARCHAR",
    "changed_columns": "VARCHAR[]",
    "ending": "VARCHAR",
}
MADE = {FROM, TO, *SAID}
ASKED = {FROM, TO, "change", "ending"}
SHAPE = (
    "history is {from: snapshots, seen: <the source's column that dates a load>}, with, where "
    "needed, per: [columns of the key], tracks: [columns] and mayEnd: {limit, reason}"
)
ELSEWHERE = (
    "matching",
    "keep",
    "elements",
    "grain",
    "latest",
    "asofJoin",
    "joins",
    "pairs",
    "derivedOutput",
)
ENDS = (TO, "is_current", "ending")  # what a later load fills in on a version that it ends
# After the name of a history that goes on from the build in use: the loads it has yet to read.
NEW_LOADS = "__new_loads"
HELPER = "__"  # how each column that the SQL below makes for itself begins
USUAL = Allowance("the usual limit", share=0.5)


@dataclass(frozen=True)
class History:
    table: Table
    source: Table
    seen: str | None
    per: tuple[str, ...]
    tracks: tuple[str, ...] | None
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
        key = {c.name for c in table.key}
        limit, tracks = given.get("mayEnd"), given.get("tracks")
        found = cls(
            table,
            source,
            given.get("seen"),
            tuple(given.get("per", [])),
            None if tracks is None else tuple(tracks),
            USUAL if limit is None else Allowance.read("mayEnd", limit),
        )
        found._check(key)
        return found

    @property
    def key(self) -> list[Column]:
        return [c for c in self.table.key if c.name != FROM]

    @cached_property
    def own(self) -> list[Column]:
        """The columns that are the source's, and not made here."""
        return [c for c in self.table.columns if c.name not in MADE]

    @cached_property
    def tracked(self) -> list[str]:
        """The columns that make a new version: those the contract names, or else all outside the
        key but the date of a load and what is said of its file, which differ in every one."""
        if self.tracks is not None:
            return [*self.tracks]
        taken = [(c, self.source.column(c.source_field)) for c in self.own if not c.is_key]
        return [
            c.name
            for c, field in taken
            if field.name != self.seen and not field.source_field.startswith("file:")
        ]

    @cached_property
    def read(self) -> set[str]:
        """The source's columns that decide a row: those taken, and those the filter names."""
        kept = str(self.table.custom("filter") or "").lower()
        named = {c.name for c in self.source.columns if quote(c.name)[1:-1].lower() in kept}
        return named | {c.source_field for c in self.own}

    def _check_filter(self) -> None:
        """The filter is read with the source's columns, so it holds nothing that stands for SQL."""
        kept, project = str(self.table.custom("filter") or ""), self.table.project
        elsewhere = "put that condition in the filter of a model that reads the history"
        if asked_of_dbt(kept, project.config.settings) != kept:
            raise ContractError(f"the filter of a history names no setting: {elsewhere}")
        if kept and (called := project.rules.called_in(kept)):
            raise ContractError(f"the filter of a history calls no rule, as {called}: {elsewhere}")

    def _check(self, key: set[str]) -> None:
        table, source = self.table, self.source
        if idle := [name for name in ELSEWHERE if table.custom(name)]:
            raise ContractError(f"{', '.join(idle)}: history decides the rows; use two models")
        if derived := [
            c.name for c in table.columns if not c.is_handed_on or c.custom("default") is not None
        ]:
            raise ContractError(f"{', '.join(derived)}: history takes its source's columns as is")
        self._check_filter()
        if lacking := ASKED - {c.name for c in table.columns}:
            raise ContractError(f"history needs the columns {', '.join(sorted(lacking))}")
        if FROM not in key or key & (MADE - {FROM}) or key == {FROM}:
            raise ContractError(f"the primary key of a history is the key of a row and {FROM}")
        if unknown := {*self.per} - (key - {FROM}):
            raise ContractError(f"per names {', '.join(sorted(unknown))}, no part of the key")
        if unknown := {*(self.tracks or ())} - ({c.name for c in self.own} - key):
            raise ContractError(
                f"tracks names {', '.join(sorted(unknown))}: only a column of this table outside "
                "its key, and none that history makes"
            )
        if taken := MADE & {c.name for c in source.columns}:
            raise ContractError(f"{source.id} has a column {', '.join(sorted(taken))} of its own")
        self._check_columns()
        self._check_seen()
        needed = [c.source_field for c in self.key] + ([self.seen] if self.seen else [])
        if empty := [name for name in needed if not source.column(name).never_empty]:
            raise ContractError(
                f"history needs {', '.join(empty)} in every row of {source.id}: required there"
            )

    def _check_columns(self) -> None:
        for column in self.table.columns:
            if column.name.startswith(HELPER):
                raise ContractError(
                    f"{column.name}: a history gives such names to columns of its own while it "
                    f"compares loads; name it without {HELPER} and say sourceField"
                )
            if (kind := SAID.get(column.name)) not in (None, column.kind):
                raise ContractError(f"{column.name} is a {kind}: history fills it")
        for column in self.own:
            self.source.column(column.source_field)

    def _check_seen(self) -> None:
        source, began = self.source, self.table.column(FROM)
        kind = "TIMESTAMP"
        if source.reads_text:
            if self.seen is not None or self.per:
                raise ContractError(
                    f"{source.id} is ingested by covenant, which dates each load and compares it "
                    "with the one before of its period: leave out seen and per"
                )
        elif not isinstance(self.seen, str):
            raise ContractError(SHAPE)
        else:
            kind = source.column(self.seen).kind
        if source.custom("latestBy"):
            raise ContractError(f"{source.id} keeps the latest row per key, not whole loads")
        if self.seen and source.key and self.seen not in {c.name for c in source.key}:
            raise ContractError(
                f"{source.id} holds one row per {', '.join(c.name for c in source.key)}, so no "
                f"two loads of it: {self.seen} is part of the primary key of a source with a "
                "history"
            )
        if {began.kind, self.table.column(TO).kind} != {kind}:
            raise ContractError(f"{FROM} and {TO} are each a {kind}, as the date of a load is")

    @property
    def whose(self) -> list[str]:
        """What says whose load a row came with, as SQL."""
        return [*map(quote, self.per), *([f"{HELPER}period"] if self.source.reads_text else [])]

    @property
    def row(self) -> str:
        """What names a row in its load."""
        return ", ".join([*(quote(c.name) for c in self.key), *self.whose[len(self.per) :]])

    def until(self, last: str) -> str:
        """The join of each version to the load after its `last`."""
        same = "".join(f" and until.{name} = src.{name}" for name in self.whose)
        return f"loads as until\n  on until.__n = {last} + 1{same}"

    @property
    def raw_loads(self) -> str:
        """The raw table with the loads it reads: all, or those that it has yet to read."""
        if self.table.custom("incremental") is not None:
            return f"{self.table.model_name}{NEW_LOADS}"
        return f"{self.source.id}{EVERY_LOAD}"

    def sql(self) -> list[str]:
        """The model's SQL, below its first line."""
        raw, name = self.source.reads_text, self.source.model_name
        relation = f"source('raw', '{self.raw_loads}')" if raw else f"ref('{name}')"
        return [
            *self.loads(f"{{{{ {relation} }}}}", self.own),
            *self.versions("held"),
            "select",
            ",\n".join(self.named(self.value(c), c) for c in self.table.columns),
            "from ended as src",
            f"left join {self.until('src.__last')}",
        ]

    def versions(self, held: str) -> list[str]:
        """The middle of a query: from the rows that are `held` in each load, by its number, the
        first of each version (`ended`) with the number of its last load and of the row after."""
        tracks = ", ".join(quote(name) for name in self.tracked)
        same = f"row({tracks}) is not distinct from lag(row({tracks})) over in_order"
        if not self.tracked:
            same = "true"
        names = ", ".join(
            f"case when {quote(n)} is distinct from lag({quote(n)}) over in_order "
            f"then {literal(n)} end"
            for n in self.tracked
        )
        return [
            "compared as (",
            "  select",
            "    *,",
            "    __n - lag(__n) over in_order as __since,",
            f"    {same} as __same,",
            f"    list_filter(cast([{names}] as varchar[]), lambda name: name is not null) "
            "as __changed",
            f"  from {held}",
            f"  window in_order as (partition by {self.row} order by __n)",
            "),",
            "versions as (",
            "  select *, sum(cast(__begins as integer)) over in_order as __version",
            "  from (",
            f"    select\n      *,\n      case\n        {self._stops()}",
            "        else __since is distinct from 1 or not __same",
            "      end as __begins",
            "    from compared",
            "  )",
            f"  window in_order as (partition by {self.row} order by __n)",
            "),",
            "spans as (",
            f"  select *, max(__n) over (partition by {self.row}, __version) as __last",
            "  from versions",
            "),",
            "ended as (",
            f"  select *, lead(__n) over (partition by {self.row} order by __n) as __following",
            "  from spans where __begins",
            ")",
        ]

    def loads(self, relation: str, columns: list[Column]) -> list[str]:
        """The start of a query: the source's rows in every load with these columns, which rows
        are held, and the loads themselves, numbered for each whose they are."""
        kept = self.table.custom("filter") or "true"
        taken = [
            f"CAST(src.{quote(c.source_field)} AS {c.type}) AS {quote(c.name)}" for c in columns
        ]
        seen = named = f"src.{quote(str(self.seen))}"
        if self.source.reads_text:
            typed_ = [f"{typed(c)} AS {quote(c.name)}" for c in self.source.columns]
            about = "_snapshot_id, _raw_sha256, _period"
            relation = f"(select {', '.join(typed_)}, {about} from {relation})"
            # A load's version begins with the moment it was fetched, to the microsecond.
            named = "src._snapshot_id"
            seen = fetched_at(named)
            taken.append("src._period AS __period")
        taken += [f"{seen} AS __load", f"{named} AS __name", f"coalesce({kept}, false) AS __kept"]
        whose = "".join(f"{name}, " for name in self.whose)
        by = f"partition by {whose[:-2]} " if whose else ""
        joined = [*self.whose, "__load"]
        same = " and ".join(f"every_row.{name} = loads.{name}" for name in joined)
        return [
            "with every_row as (",
            f"  select {', '.join(taken)}",
            f"  from {relation} as src",
            "),",
            "-- Counted before the filter, so that a row the filter leaves out has ended.",
            "loads as (",
            f"  select *, row_number() over ({by}order by __load) as __n",
            f"  from (select distinct {whose}__load from every_row)",
            "),",
            "held as (",
            "  select every_row.*, loads.__n",
            f"  from every_row inner join loads on {same}",
            "  where every_row.__kept",
            "),",
        ]

    def _stops(self) -> str:
        """The rows that no history can be told from, and what is said of each."""
        said = f"{self.table.id}: {self.source.id}"
        lacking = " or ".join(f"{quote(c.name)} is null" for c in self.key)
        names = " or ".join(c.source_field for c in self.key)
        none = literal(f"{said} has a row whose {names} is not there or can't be read, in load ")
        twice = literal(f"{said} holds a key twice in one load, ")
        return (
            f"when {lacking} then error({none} || __name)\n"
            f"        when __since = 0 then error({twice} || __name)"
        )

    def named(self, value: str, column: Column) -> str:
        """A value under the name of its column, which it may have already."""
        name = quote(column.name)
        return f"  {value}" if value == f"src.{name}" else f"  {value} AS {name}"

    def value(self, column: Column) -> str:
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
        if column.name not in made:
            return f"src.{quote(column.name)}"
        return f"CAST({made[column.name]} AS {column.type})"

    def lost(self) -> tuple[str, dict[str, str]]:
        """How many loads ended more of the rows held before than the contract allows, each load
        and each whose it is by itself, and the model this reads beside covenant's own raw table.
        Counted in the source, since this table does not say what a period's load was."""
        limit = self.may_end
        if limit.rows is None and limit.share is None:
            return "select 0", {}
        most = f"{limit.rows}" if limit.rows is not None else f"{limit.share} * __held"
        model = f"{{{self.source.id}}}"
        relation, reads = model, {model: self.source.model_name}
        if self.source.reads_text:
            relation, reads = raw_relation(self.source, self.raw_loads), {}
        whose = "".join(f", src.{name}" for name in self.whose)
        lines = [
            *self.loads(relation, self.key),
            "following as (",
            f"  select *, lead(__n) over (partition by {self.row} order by __n) as __next",
            "  from held",
            ")",
            "select count(*) from (",
            "  select count(*) as __held,",
            "    count(*) filter (where __next is distinct from src.__n + 1) as __gone",
            "  from following as src",
            f"  join {self.until('src.__n')}",
            f"  group by src.__n{whose}",
            f") where __gone > {most}",
        ]
        return "\n".join(lines), reads


def fetched_at(version: str) -> str:
    """The moment a load was fetched, which the name of its version begins with."""
    return f"strptime(left({version}, 20), '%Y%m%d%H%M%S%f')"


def _names(given: Any) -> bool:
    return isinstance(given, list) and all(isinstance(name, str) for name in given)


def history_of(table: Table, tables: Tables) -> History | None:
    if table.custom("history") is None:
        return None
    return History.of(table, model_named(tables, table.source))


def every_load(tables: Tables) -> set[str]:
    """The raw tables of which a history reads every load each time, and not only each period's
    newest. One that is incremental has a raw table of its own (incremental.py)."""
    return {h.source.id for h in _of_files(tables) if h.table.custom("incremental") is None}


def _of_files(tables: Tables) -> list[History]:
    found = (history_of(table, tables) for table in tables.values() if not table.is_raw)
    return [history for history in found if history and history.source.reads_text]


def loads_read(tables: Tables, lake: Path) -> dict[str, list[Load]]:
    """What a build of the lake as it is now reads of each source: the newest file of each period,
    and every accepted one, oldest first, where a history is worked out from them."""
    every = {str(history.source.custom("catalogSource")) for history in _of_files(tables)}
    return {
        source: list(manifests(lake, source))
        if source in every
        else newest_per_period(lake, source)
        for source in raw_sources(tables)
    }
