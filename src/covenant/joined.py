"""A column of a join (`joins`, joins.py) where SQL reads it: `of_decision.action`.

    joins: {of_decision: {model: stg_decisions, on: {coffee_id: coffee_id}}}
    expression: case of_decision.action when 'include' then true else is_coffee end

The table does not have to publish it. The name is the join's, never a model's, so SQL says by
which key the row is found, also where a contract declares that key.
"""

from collections.abc import Callable, Iterator, Mapping
from typing import Any, NamedTuple

from covenant.contracts import Column, Table, Tables, model_named
from covenant.sqlread import parsed
from covenant.sqltree import of_type

_SELECT = "select "


class Ref(NamedTuple):
    """One `join.column` in a text of SQL, and the bytes it takes."""

    join: str
    column: str
    first: int
    last: int


def models(table: Table) -> dict[str, str]:
    """The model that each join of a table reaches, and the other one of its pairs."""
    named = table.reached.items()
    return {str(name): str(one["model"]) for name, one in named if _has_a_model(one)}


def _has_a_model(one: Any) -> bool:
    return isinstance(one, Mapping) and "model" in one


def refs(table: Table, text: str | None) -> list[Ref]:
    """What a text reads of the joins, in its order. Text that is no SQL reads nothing."""
    named = {name.lower(): name for name in models(table)}
    if not text or not any(name in text.lower() for name in named):
        return []
    found = set()  # `case x when ...` has its x once for each `when`
    for node in of_type(parsed(_SELECT + text), "COLUMN_REF"):
        of, *names = map(str, node["column_names"])
        if names and of.lower() in named:
            first = int(node["query_location"]) - len(_SELECT)
            # What stands behind the column, as a part of a struct, stays where it is.
            last = first + int(node["query_location_length"]) - sum(len(f".{n}") for n in names[1:])
            found.add(Ref(named[of.lower()], names[0], first, last))
    return sorted(found, key=lambda ref: ref.first)


def put(table: Table, text: str, what: Callable[[str], str]) -> str:
    """The text with something else for each `join.column`."""
    raw, at, made = text.encode(), 0, ""
    for ref in refs(table, text):
        made += raw[at : ref.first].decode() + what(f"{ref.join}.{ref.column}")
        at = ref.last
    return made + raw[at:].decode()


def read_by(table: Table, column: Column) -> list[str]:
    """The `join.column` that a column reads in its SQL, or in the `where` of its `measure`."""
    from covenant.words import equals, rules  # which read this module

    given = column.custom("measure")
    named = given.get("where") if isinstance(given, dict) else None
    where = [named] if isinstance(named, str) else named if isinstance(named, list) else []
    asked = [name for _, name in rules({"where": [n for n in where if isinstance(n, str)]})]
    asked += equals(given) if isinstance(given, dict) else []
    read = [f"{ref.join}.{ref.column}" for ref in refs(table, column.custom("expression"))]
    return [*read, *(name for name in asked if "." in name)]


def every(table: Table) -> Iterator[str]:
    """Each `join.column` that SQL of the table reads, in its `filter` too."""
    yield from (f"{ref.join}.{ref.column}" for ref in refs(table, table.custom("filter")))
    for column in table.columns:
        yield from read_by(table, column)


def types(table: Table, tables: Tables) -> dict[str, str]:
    """The type of each column that SQL reads of a join."""
    there = models(table)
    read = (name.split(".", 1) for name in every(table))
    return {
        f"{of}.{column}": model_named(tables, there[of]).column(column).type
        for of, column in read
        if of in there
    }
