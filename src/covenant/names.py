"""The names that contracts give to tables and columns, read in one way.

A thing is a table or a column of one, fields inside a column included. It is called by its own
`name` and by its `synonyms` (ODCS v3.2.0). Two names are one where they differ in case, `_`,
spaces or hyphens only: ODCS has no rule for this, and covenant's names are snake_case, where `_`
stands for what a person writes as a space or a hyphen.
"""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from covenant.contracts import Table, Tables

_BETWEEN = re.compile(r"[\s_-]+")


def key(name: str) -> str:
    """What two names are compared by."""
    return _BETWEEN.sub("", name.casefold())


@dataclass(frozen=True)
class Thing:
    table: Table
    doc: Mapping[str, Any]
    column: str = ""  # `address.city` for a field inside a column; empty for the table

    @property
    def name(self) -> str:
        return str(self.doc.get("name"))

    @property
    def place(self) -> str:
        """The file and the thing, as a message names them."""
        dotted = f"{self.table.id}.{self.column}" if self.column else self.table.id
        return f"{self.table.relative_path}, {dotted}"

    @property
    def among(self) -> tuple[str, ...]:
        """Those that a reader could take it for: the tables, or the columns beside it."""
        return (self.table.id, self.column.rpartition(".")[0]) if self.column else ()

    @property
    def synonyms(self) -> list[tuple[str, str]]:
        """Each one with its locale."""
        listed = self.doc.get("synonyms") or []
        return [(str(one["synonym"]), str(one.get("locale") or "")) for one in listed]


def _columns(table: Table, doc: Mapping[str, Any], under: str) -> Iterator[Thing]:
    for one in doc.get("properties") or []:
        column = f"{under}{one.get('name')}"
        yield Thing(table, one, column)
        node = one
        while node:  # a list of lists of structs holds its fields under items, under items
            yield from _columns(table, node, f"{column}.")
            node = node.get("items")


def things(tables: Tables) -> Iterator[Thing]:
    """Every table and column that a contract declares. The tables of what was served before are
    covenant's copies of others, and are passed over."""
    for table in tables.values():
        if not table.is_earlier:
            yield Thing(table, table.doc)
            yield from _columns(table, table.doc, "")
