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

An `element` that is no column of the contract is refused, each of a list by itself. The other
levels of service (`frequency`, `retention` and so on), and a latency without an element, are for
people: `covenant generate` names them. A severity there is refused, as nothing could be held to it.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from covenant.contracts import Column, ContractError, Severity, Table, Tables, customs_of
from covenant.sqltext import quote
from covenant.thresholds import Comparison

_UNITS = {"d": "day", "day": "day", "days": "day", "h": "hour", "hour": "hour", "hours": "hour"}


@dataclass(frozen=True)
class Latency:
    table: Table
    column: Column
    comparison: Comparison
    unit: str  # day or hour
    severity: Severity

    @cached_property
    def query(self) -> str:
        """The age of the newest value, or NULL where no row has one up to now."""
        name, now = quote(self.column.name), "cast(now() at time zone 'UTC' as timestamp)"
        if self.column.kind == "DATE":
            today = f"cast({now} as date)"
            newest = f"max({name}) filter (where {name} <= {today})"
            return self._of_rows(f"date_diff('day', {newest}, {today})")
        stamp = f"cast({name} at time zone 'UTC' as timestamp)"
        given = stamp if self.column.kind == "TIMESTAMP WITH TIME ZONE" else name
        newest = f"max({given}) filter (where {given} <= {now})"
        seconds = 86400 if self.unit == "day" else 3600
        return self._of_rows(f"epoch({now} - {newest}) / {seconds}")

    @staticmethod
    def _of_rows(age: str) -> str:
        """A table without a row is not late: a new source may have no file yet."""
        return f"select case when count(*) = 0 then 0 else {age} end from {{object}}"

    @property
    def said(self) -> str:
        (limit,) = self.comparison.values
        many = "" if limit == 1 else "s"
        text = str(limit) if isinstance(limit, int) else f"{limit:g}"
        return f"The newest {self.column.name} is at most {text} {self.unit}{many} old."


def _is_latency(entry: Mapping[str, Any]) -> bool:
    return str(entry["property"]).lower() == "latency"


def _elements(entry: Mapping[str, Any]) -> list[str]:
    given = str(entry.get("element") or "").strip()
    return [element.strip() for element in given.split(",")] if given else []


def _entries(table: Table) -> Iterator[tuple[Mapping[str, Any], str]]:
    """The entries on the latency of one of a table's columns, and that column."""
    for entry in filter(_is_latency, table.contract.get("slaProperties") or []):
        for element in _elements(entry):
            named, _, column = element.partition(".")
            if column and named == table.id:
                yield entry, column


def check(tables: Tables) -> None:
    """Refuse a latency that nothing would measure, though it reads as if a build were held to it:
    one of no column of its contract, and one with a severity that no table here can be held to."""
    faults = [
        f"{table.relative_path}: slaProperties, latency: {fault}"
        for table in _contracts(tables)
        for entry in filter(_is_latency, table.contract.get("slaProperties") or [])
        for fault in _faults(table, entry, tables)
    ]
    if faults:
        raise ContractError("\n".join(faults))


def _faults(table: Table, entry: Mapping[str, Any], tables: Tables) -> list[str]:
    columns = {
        f"{declared['name']}.{column['name']}"
        for declared in table.contract.get("schema") or []
        for column in declared.get("properties") or []
    }
    asked = _elements(entry)
    found = [
        f"{element or 'an empty element'} is no <table>.<column> of this contract"
        for element in asked
        if element not in columns
    ]
    if found or "severity" not in customs_of(entry):
        return found
    if not asked:
        return ["severity goes with an element, the <table>.<column> whose age is measured"]
    return [
        f"{element} is of no table that a build checks, so it can't have a severity"
        for element in _unheld(table, entry, tables)
    ]


def _contracts(tables: Tables) -> list[Table]:
    """A table of each contract."""
    return [*{table.contract_id: table for table in tables.values()}.values()]


def _unheld(table: Table, entry: Mapping[str, Any], tables: Tables) -> list[str]:
    """The elements of what the contract declares and no build checks, such as a topic."""
    held = {one.id for one in tables.values() if one.contract_id == table.contract_id}
    return [element for element in _elements(entry) if element.partition(".")[0] not in held]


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
    try:
        comparison = Comparison.read("mustBeLessOrEqualTo", limit)
    except ValueError as exc:
        raise ContractError(f"{where}: {exc}") from None
    return Latency(table, column, comparison, unit, severity)


def for_people(tables: Tables) -> list[str]:
    """The levels of service that no check holds."""
    found = []
    for table in _contracts(tables):
        for entry in table.contract.get("slaProperties") or []:
            said = f"{table.contract_id}: {entry['property']}"
            if _is_latency(entry) and _elements(entry):
                found += [f"{said} of {element}" for element in _unheld(table, entry, tables)]
            else:
                found.append(said)
    return found
