"""Whether the SQL of a contract gives one answer, however the rows it reads lie.

DuckDB reads a table in any order. So whatever takes a row by its place (row_number, lag, a sum over
the rows before this one, a text put together of several) needs an order in which no two rows tie,
or two builds of the same files differ. sqlties.py judges that, of a model by hand too. For an
expression it believes nothing: its source has a contract, which says its key.
"""

import itertools
from collections.abc import Iterable, Iterator
from functools import partial

from covenant import stacked
from covenant.column_types import holds_every
from covenant.contracts import Column, Table, Tables, model_named
from covenant.settings import typed
from covenant.sqlread import Rendered, parsed
from covenant.sqltext import quote
from covenant.sqlties import Keys, Ties, keys_of
from covenant.sqltree import Model, function

ROWS = "contract_rows"  # what the SQL of a contract is judged over


def _is_taken_whole(column: Column, source: Table) -> bool:
    """Whether a column is one of the source's, with nothing lost on the way. One that covenant
    fills, such as the fingerprint of an incremental table, has no such column."""
    if not column.is_handed_on or column.custom("default") is not None:
        return False
    of = next((c for c in source.columns if c.name == column.source_field), None)
    return of is not None and holds_every(of.kind, column.kind)


def _keys(table: Table, source: Table, before: Iterable[Column]) -> list[frozenset[str]]:
    """The keys of the source's rows, by every name that an expression may call their columns."""
    names = {c.name.lower(): [c.name.lower()] for c in source.columns}
    before, place = list(before), set[str]()
    if spread := table.custom("elements"):
        # Each of its rows is there once for every element, so only the place tells them apart.
        place = {str(spread.get("position")).lower()} & {c.name.lower() for c in before}
        if not place - names.keys():
            return []
    for column in before:
        if column.name.lower() not in names and _is_taken_whole(column, source):
            names[column.source_field.lower()].append(column.name.lower())
    ways = [itertools.product(*(names[part] for part in key)) for key in keys_of(source)]
    return [frozenset(key) | place for each in ways for key in each]


def _open(sql: str, known: Keys, *, strict: bool) -> Iterator[str]:
    """What a query takes by a place that two rows may share."""
    model = Model(Rendered("", sql.encode(), parsed(sql), ("",), ((0, 0, 1),)))
    for part, why in Ties(model, known, strict=strict).unsettled():
        yield f"{function(part)}: {why}" if function(part) else why


def _written(text: object, table: Table) -> str:
    """An expression with a type for each setting and the text of each rule that it calls."""
    return table.project.rules.expanded(typed(str(text or ""), table.project.config.settings))


def open_orders(table: Table, source: Table) -> Iterator[tuple[str, str]]:
    """Each column that depends on how the rows of the source lie, and why."""
    asked = table.custom("grain") or []
    grain = [quote(c.source_field) for c in table.columns if c.name in asked and c.is_handed_on]
    by = f" group by {', '.join(grain)}" if grain else ""
    for at, column in enumerate(table.columns):
        if text := _written(column.custom("expression"), table):
            known = {ROWS: _keys(table, source, table.columns[:at])}
            for why in _open(f"select ({text}) from {ROWS} as src{by}", known, strict=True):
                yield column.name, _said(why, table, source)


def open_parts(table: Table, tables: Tables) -> Iterator[tuple[str, str]]:
    """The same of each part of a source of several models, whose rows are those of its model."""
    for part in stacked.parts(table, partial(model_named, tables)):
        known = {ROWS: keys_of(part.source)}
        for name, text in part.said.items():
            sql = f"select ({_written(text, table)}) from {ROWS} as src"
            for why in _open(sql, known, strict=True):
                yield f"{part.where}: {name}", _said(why, table, part.source)


def _said(why: str, table: Table, source: Table) -> str:
    if table.custom("elements"):
        return (
            f"{why}: elements makes several rows of one, which only their position tells apart. "
            "Name it above this column, or work this out in the model before or after"
        )
    return why if keys_of(source) else f"{why}. Declare the primary key of {source.id}"


def open_rule(sql: str, table: Table, tables: Tables) -> str | None:
    """Why a rule may count another number in every build, or nothing."""
    known = {t.model_name.lower(): keys_of(t) for t in tables.values()}
    return next(_open(sql, {**known, ROWS: keys_of(table)}, strict=False), None)
