"""How a model that covenant writes is laid out: the one layout of docs/sql.md.

The writers indent by two spaces and take a contract's SQL as it is written. Here keywords,
functions and types become lower case and an indent four spaces, for all of them at once.
"""

import re
from functools import cache
from typing import Any

from covenant.sqlread import parsed, query_of
from covenant.sqltext import APART
from covenant.sqltree import walk

# What dbt writes into, and what is no SQL.
_ASIDE = re.compile(r"(\{\{.*?\}\}|\{%.*?%\}|" + APART.pattern + ")", re.DOTALL)
_COMMA = re.compile(r",(?=\S)")  # as in decimal(18,2), DuckDB's own spelling of a type
_WORD = re.compile(r"\b[A-Za-z_]\w*\b(\()?")
_NAMES = ("alias", "table_name", "name", "key")
_CALLED = ("function_name", "type_name")


@cache
def _words() -> frozenset[str]:
    """DuckDB's keywords and types."""
    asked = "select keyword_name from duckdb_keywords() union select type_name from duckdb_types()"
    return frozenset(str(name).lower() for (name,) in query_of(asked))


def _stand_in(sql: str) -> str:
    """SQL that DuckDB can read: a name in quotes for what dbt writes into."""
    return _ASIDE.sub(lambda f: '"written_by_dbt"' if f[0].startswith("{{") else f[0], sql)


def _names(tree: Any) -> set[str]:
    found = {str(part[key]) for part in walk(tree) for key in _NAMES if key in part}
    return found | {str(n) for part in walk(tree) for n in part.get("column_names") or []}


def said(tree: Any) -> Any:
    """What a tree says, however it was laid out: without where things stand, with functions and
    types in one case, and with the order that is meant where none is given."""
    if isinstance(tree, list):
        return [said(part) for part in tree]
    if not isinstance(tree, dict):
        return "ASCENDING" if tree == "ORDER_DEFAULT" else tree
    return {
        key: str(part).lower() if key in _CALLED else said(part)
        for key, part in tree.items()
        if key not in ("query_location", "query_location_length", "qualified_name")
    }


def _lowered(sql: str) -> str:
    """Keywords, functions and types in lower case. A name keeps the case it is written in."""
    tree = parsed(_stand_in(sql))
    names = _names(tree)

    def lower(found: re.Match[str]) -> str:
        word = found[0].rstrip("(")
        known = found[1] or word.lower() in _words()
        return found[0].lower() if known and word not in names else found[0]

    parts = _ASIDE.split(sql)
    text = "".join(part if n % 2 else _WORD.sub(lower, part) for n, part in enumerate(parts))
    return text if said(parsed(_stand_in(text))) == said(tree) else sql


def laid_out(sql: str) -> str:
    parts = _ASIDE.split(_lowered(sql))
    return "".join(
        part if n % 2 else _COMMA.sub(", ", re.sub(r"(?<=\n) +", lambda f: f[0] * 2, part))
        for n, part in enumerate(parts)
    )
