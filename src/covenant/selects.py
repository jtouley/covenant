"""Whether a text of SQL only reads: one SELECT, and nothing in it that writes or runs a text.

A statement's type is not enough. DuckDB calls it a SELECT also where a WITH inside it copies to a
file or changes rows, and two of its functions run SQL that stands in a string, where no tree shows
it. So the tree is walked too, and those two are refused by name.
"""

import json
from collections.abc import Iterator
from typing import Any

import duckdb

# The nodes of DuckDB's tree that read. Any other, such as a COPY or a DELETE in a WITH, writes.
_READS = {"SELECT_NODE", "SET_OPERATION_NODE", "RECURSIVE_CTE_NODE", "CTE_NODE"}
_RUNS_A_TEXT = {"query", "json_execute_serialized_sql"}


def only_reads(con: duckdb.DuckDBPyConnection, sql: str) -> bool:
    """Whether the text is one SELECT that only reads, as the parser of `con` reads it. Nothing
    of it runs."""
    try:
        statements = con.extract_statements(sql)
        if [one.type for one in statements] != [duckdb.StatementType.SELECT]:
            return False
        ((told,),) = con.execute("select json_serialize_sql(?::varchar)", [sql]).fetchall()
    except duckdb.Error:
        return False
    tree = json.loads(told)
    return not tree["error"] and all(_reads(node) for node in _nodes(tree["statements"]))


def _reads(node: dict[str, Any]) -> bool:
    kind, called = node.get("type"), node.get("function_name")
    if isinstance(kind, str) and kind.endswith("_NODE") and kind not in _READS:
        return False
    return not (isinstance(called, str) and called.lower() in _RUNS_A_TEXT)


def _nodes(tree: Any) -> Iterator[dict[str, Any]]:
    waiting = [tree]
    while waiting:
        found = waiting.pop()
        if isinstance(found, dict):
            yield found
            waiting.extend(found.values())
        elif isinstance(found, list):
            waiting.extend(found)
