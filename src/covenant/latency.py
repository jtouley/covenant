"""How old a table's newest row may be, as `slaProperties` of its contract says.

    slaProperties:
    - property: latency
      element: orders.ordered_on
      value: 3
      unit: d

Every build measures the age of the newest value of that column, by the clock in UTC, and warns
where it is over the limit. `customProperties: [{property: severity, value: error}]` on the entry
holds the build. A value of tomorrow or later is a slip of the source's and makes nothing fresh.

A source that has stopped sends no file, and a build of the same files is not made again, so
`covenant build` and `covenant status` ask the build in use too, whatever its own checks said. A
model that is never stored is not in it, so a latency of one is refused.

The other levels of service (`frequency`, `retention` and so on), and a latency that names no
column, are for people: `covenant generate` counts them.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from covenant.contracts import Column, ContractError, Severity, Table, Tables, customs_of
from covenant.sqltext import quote

_UNITS = {"d": "day", "day": "day", "days": "day", "h": "hour", "hour": "hour", "hours": "hour"}


@dataclass(frozen=True)
class Latency:
    table: Table
    column: Column
    limit: float
    unit: str  # day or hour
    severity: Severity

    @cached_property
    def query(self) -> str:
        """The age of the newest value, or NULL where there is none."""
        name, now = quote(self.column.name), "cast(now() at time zone 'UTC' as timestamp)"
        if self.column.kind == "DATE":
            today = f"cast({now} as date)"
            newest = f"max({name}) filter (where {name} <= {today})"
            return f"select date_diff('day', {newest}, {today}) from {{object}}"
        stamp = f"cast({name} at time zone 'UTC' as timestamp)"
        given = stamp if self.column.kind == "TIMESTAMP WITH TIME ZONE" else name
        newest = f"max({given}) filter (where {given} <= {now})"
        seconds = 86400 if self.unit == "day" else 3600
        return f"select epoch({now} - {newest}) / {seconds} from {{object}}"

    @property
    def said(self) -> str:
        many = "" if self.limit == 1 else "s"
        return f"The newest {self.column.name} is at most {self.limit:g} {self.unit}{many} old."


def _entries(table: Table) -> Iterator[tuple[Mapping[str, Any], str]]:
    """The entries on the latency of one of a table's columns, and that column."""
    for entry in table.contract.get("slaProperties") or []:
        if str(entry["property"]).lower() != "latency":
            continue
        for element in str(entry.get("element") or "").split(","):
            named, _, column = element.strip().partition(".")
            if column and named == table.id:
                yield entry, column


def of(table: Table) -> list[Latency]:
    if table.is_export:
        return []
    return [_read(table, entry, table.column(column)) for entry, column in _entries(table)]


def _read(table: Table, entry: Mapping[str, Any], column: Column) -> Latency:
    limit, unit = entry["value"], _UNITS.get(str(entry.get("unit") or "d").lower())
    where = f"slaProperties, the latency of {column.name}"
    if table.is_ephemeral:
        raise ContractError(
            f"{where}: {table.id} is never stored ({table.layer} is `materialized: ephemeral` in "
            "covenant.yaml), so nobody can ask the build in use how old its rows are. Say it of a "
            "column of a table that is stored and made from this one"
        )
    if isinstance(limit, bool) or not isinstance(limit, int | float) or limit < 0 or unit is None:
        raise ContractError(f"{where}: value is a number, and unit d for days or h for hours")
    if column.kind != "DATE" and not column.kind.startswith("TIMESTAMP"):
        raise ContractError(f"{where}: a {column.kind} has no age; name a date or a time")
    if column.kind == "DATE" and unit == "hour":
        raise ContractError(f"{where}: a date has no hours; say the unit d")
    severity = customs_of(entry).get("severity", "warning")
    if severity not in ("warning", "error"):
        raise ContractError(f"{where}: severity is warning or error")
    return Latency(table, column, float(limit), unit, severity)


def for_people(tables: Tables) -> list[str]:
    """The levels of service that no check holds."""
    contracts = {table.contract_id: table for table in tables.values()}
    checked = {id(entry) for table in tables.values() for entry, _ in _entries(table)}
    return [
        f"{name}: {entry['property']}"
        for name, table in contracts.items()
        for entry in table.contract.get("slaProperties") or []
        if id(entry) not in checked
    ]
