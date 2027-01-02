"""Whether a text of SQL only reads what it is given: one SELECT, of parts that are known to read.

A statement's type is not enough, so the parsed tree is walked. What stands in it has to be on a
list: the kinds of its parts, the functions that it calls and the tables that it names. What is not
known, such as a function that a later DuckDB adds, is refused.
"""

import json
from collections.abc import Collection, Iterator
from functools import cache
from typing import Any

import duckdb

_QUERIES = {"SELECT_NODE", "SET_OPERATION_NODE", "RECURSIVE_CTE_NODE", "CTE_NODE"}
# The other parts of DuckDB's tree that have no class: where rows come from, and their order.
_PARTS = _QUERIES | {
    "BASE_TABLE", "EMPTY", "EXPRESSION_LIST", "JOIN", "PIVOT", "SUBQUERY", "TABLE_FUNCTION",
    "DISTINCT_MODIFIER", "LIMIT_MODIFIER", "LIMIT_PERCENT_MODIFIER", "ORDER_MODIFIER",
    "ORDER_DEFAULT", "ASCENDING", "DESCENDING",
}  # fmt: skip
# The functions that may stand where a table goes. They make rows of what they are given.
TABLE_FUNCTIONS = {"unnest", "range", "generate_series"}
# Called like a function, and in no list of DuckDB's functions as one.
_ALSO = {"unnest"}
# DuckDB calls it volatile, and covenant's own SQL stops a query with it.
_VOLATILE = {"error"}
# json_serialize_plan plans the SQL of a text, which no check here sees. The others read what a
# connection was set to or given, which is no input of a query.
_NOT_OF_ITS_INPUTS = {"json_serialize_plan", "current_setting", "getvariable"}


def why_not(
    con: duckdb.DuckDBPyConnection, sql: str, tables: Collection[str] | None = None
) -> str | None:
    """Why the text is not a SELECT that only reads, as the parser of `con` reads it; None when
    it is one. With `tables`, it may name only those and what its own WITH gives. Nothing runs."""
    tree = _tree(con, sql)
    if tree is None:
        return "is not one SELECT that only reads"
    if said := next(filter(None, map(_wrong, _nodes(tree))), None):
        return said
    if tables is None:
        return None
    return _unknown_table(tree, frozenset(name.casefold() for name in tables))


def _tree(con: duckdb.DuckDBPyConnection, sql: str) -> list[Any] | None:
    """The tree of a text that is one SELECT."""
    try:
        statements = con.extract_statements(sql)
        if [one.type for one in statements] != [duckdb.StatementType.SELECT]:
            return None
        ((told,),) = con.execute("select json_serialize_sql(?::varchar)", [sql]).fetchall()
    except duckdb.Error:
        return None
    tree = json.loads(told)
    return None if tree["error"] else tree["statements"]


def _wrong(node: dict[str, Any]) -> str | None:
    kind = node.get("type")
    if "class" not in node and isinstance(kind, str) and kind not in _PARTS:
        return "is not one SELECT that only reads"
    if kind == "TABLE_FUNCTION" and "class" not in node:
        called = str(node.get("function", {}).get("function_name", "")).casefold()
        if called not in TABLE_FUNCTIONS:
            return f"reads from {called or 'a function'}, which a query may not"
        return None
    if function := node.get("function_name"):
        name = str(function).casefold()
        # A table function's own node is judged above, by a shorter list.
        elsewhere = (node.get("schema") or "main", node.get("catalog") or "system")
        if not (name in TABLE_FUNCTIONS or may_be_called(name)) or elsewhere != ("main", "system"):
            return f"calls {name}, which a query may not"
    return None


def _nodes(tree: Any) -> Iterator[dict[str, Any]]:
    waiting = [tree]
    while waiting:
        found = waiting.pop()
        if isinstance(found, dict):
            yield found
            waiting.extend(found.values())
        elif isinstance(found, list):
            waiting.extend(found)


def _unknown_table(tree: list[Any], known: frozenset[str]) -> str | None:
    """A table that the tree names and that is not known there."""
    waiting: list[tuple[Any, frozenset[str]]] = [(tree, known)]
    while waiting:  # no recursion here: SQL nests deeper than Python calls
        found, there = waiting.pop()
        if isinstance(found, list):
            waiting.extend((one, there) for one in found)
        elif isinstance(found, dict):
            if not _is_known(found, there):
                name = found.get("table_name", "")
                return f"reads {name}, which is no input of the query and no step before it"
            waiting.extend(_within(found, there))
    return None


def _is_known(node: dict[str, Any], there: frozenset[str]) -> bool:
    """False for a table that is named and is not known where the node stands."""
    if node.get("type") != "BASE_TABLE" or "class" in node:
        return True
    apart = node.get("schema_name") or node.get("catalog_name")
    return not apart and str(node.get("table_name", "")).casefold() in there


def _within(node: dict[str, Any], there: frozenset[str]) -> Iterator[tuple[Any, frozenset[str]]]:
    """What a node holds, each with the names known there. A WITH makes its names known to what
    comes after each, and a recursive one to its own second part alone."""
    for entry in node.get("cte_map", {}).get("map", []):
        yield entry["value"], there
        there |= {str(entry["key"]).casefold()}
    own = there
    if node.get("type") == "RECURSIVE_CTE_NODE":
        own |= {str(node.get("cte_name", "")).casefold()}
    for key, value in node.items():
        if key != "cte_map":
            yield value, own if key == "right" else there


def may_be_called(name: str) -> bool:
    """Whether a query may call a function of this name: a scalar, aggregate or window function of
    the installed DuckDB that it says has no side effect, or a macro of DuckDB's that calls only
    such functions."""
    plain, macros = _functions()
    if name.casefold() in plain:
        return True
    return name.casefold() in macros and _macro_reads(name.casefold(), frozenset())


@cache
def _functions() -> tuple[frozenset[str], dict[str, list[str]]]:
    """DuckDB's own functions that may be called by name, and the bodies of its other macros."""
    with duckdb.connect(config={"enable_external_access": "false"}) as con:
        rows = con.execute(
            "select lower(function_name), function_type, coalesce(has_side_effects, false) "
            "or coalesce(stability, '') = 'VOLATILE', macro_definition from duckdb_functions()"
        ).fetchall()
    known = {name for name, kind, _, _ in rows if kind in ("scalar", "aggregate", "window")}
    known -= {name for name, _, unsure, _ in rows if unsure} | _NOT_OF_ITS_INPUTS
    macros: dict[str, list[str]] = {}
    for name, kind, _, body in rows:
        if kind == "macro" and name not in known:
            macros.setdefault(name, []).append(body)
    return frozenset(known | _ALSO | _VOLATILE), macros


@cache
def _macro_reads(name: str, within: frozenset[str]) -> bool:
    """Whether every body of a macro can be read, names no table and calls only what may be."""
    plain, macros = _functions()
    with duckdb.connect(config={"enable_external_access": "false"}) as con:
        trees = [_tree(con, f"select {body}") for body in macros[name]]
    nodes = [node for tree in trees if tree is not None for node in _nodes(tree)]
    tables = ("BASE_TABLE", "TABLE_FUNCTION", "SHOW_REF")
    if None in trees or any(node.get("type") in tables for node in nodes):
        return False
    called = {str(node["function_name"]).casefold() for node in nodes if node.get("function_name")}
    return all(
        one in plain or (one in macros and one not in within and _macro_reads(one, within | {name}))
        for one in called
    )
