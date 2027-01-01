"""What a query says, whatever way it is written: the shape of each part of a syntax tree.

Two parts of the same shape give the same thing. Whitespace, case, comments and aliases of tables
are no part of a shape, nor is the order of what `and` or `or` joins and of the values behind `in`,
or the side a value stands on in `a = b`. A CTE stands for its own query, whatever it is called.
"""

import hashlib
import json
from collections.abc import Iterator
from decimal import Decimal
from functools import cached_property
from typing import Any

from covenant.sqlread import MACRO, VAR, Rendered
from covenant.sqltext import plainly

Node = dict[str, Any]
QUERIES = frozenset({"SELECT_NODE", "SET_OPERATION_NODE", "RECURSIVE_CTE_NODE"})
RELATIONS = frozenset({"BASE_TABLE", "TABLE_FUNCTION"})
# Where a part stands, and what it is called.
_ASIDE = frozenset({"query_location", "query_location_length", "alias", "qualified_name"})
_EITHER_WAY = frozenset({"COMPARE_EQUAL", "COMPARE_NOTEQUAL"})
_EITHER_WAY |= {"COMPARE_DISTINCT_FROM", "COMPARE_NOT_DISTINCT_FROM"}
_TURNED = {
    "COMPARE_GREATERTHAN": "COMPARE_LESSTHAN",
    "COMPARE_GREATERTHANOREQUALTO": "COMPARE_LESSTHANOREQUALTO",
}
_LONG = 300


def walk(tree: Any) -> Iterator[Node]:
    """Each part of a tree, those further up first."""
    left = [tree]
    while left:
        part = left.pop()
        if isinstance(part, dict):
            yield part
            left += reversed(part.values())
        elif isinstance(part, list):
            left += reversed(part)


def of_type(tree: Any, *types: str) -> list[Node]:
    return [part for part in walk(tree) if part.get("type") in types]


def function(node: Node) -> str:
    """The name of the function a part calls, or nothing."""
    return str(node.get("function_name", "")).lower()


def arguments(node: Node) -> list[Node]:
    return [given["expression"] for given in node.get("arguments") or []]


def ctes(query: Node) -> list[tuple[str, Node]]:
    """The CTEs a query begins with, by name."""
    held = (query.get("cte_map") or {}).get("map") or []
    return [(cte["key"].lower(), cte["value"]["query_node"]) for cte in held]


def is_value(node: Node) -> bool:
    """A constant or a variable of the project, perhaps under a cast."""
    if node.get("type") == "OPERATOR_CAST":
        return is_value(node["child"])
    return node.get("type") == "VALUE_CONSTANT" or is_variable(node)


def is_variable(node: Node) -> bool:
    return node.get("type") == "COLUMN_REF" and node["column_names"][0].startswith(VAR)


def values(tree: Any) -> list[Node]:
    return [part for part in walk(tree) if part.get("type") != "OPERATOR_CAST" and is_value(part)]


def columns(tree: Any) -> list[Node]:
    return [part for part in of_type(tree, "COLUMN_REF") if not is_variable(part)]


def called(chosen: Node) -> str:
    """What a query calls a column that it gives, or nothing where that is not said."""
    plain = chosen["column_names"][-1] if chosen["type"] == "COLUMN_REF" else ""
    return str(chosen.get("alias") or plain).lower()


def constant(node: Node) -> str | None:
    """What a constant is, as text."""
    if node.get("type") != "VALUE_CONSTANT" or node["literal"]["kind"] == "NULL_LITERAL":
        return None
    return str(node["literal"].get("text", ""))


def span(node: Any) -> tuple[int, int]:
    """Where a part stands in the text: its first byte, and the one after its last."""
    at = [
        (part["query_location"], part["query_location"] + part["query_location_length"])
        for part in walk(node)
        if part.get("query_location_length")
    ]
    return (min(first for first, _ in at), max(last for _, last in at)) if at else (0, 0)


class Model:
    """One reading of a model or a macro, with the shape of each of its parts."""

    def __init__(self, read: Rendered) -> None:
        self.read = read
        self.name = read.name
        self._ctes: dict[str, str] = {}
        self._shapes: dict[int, str] = {}
        self._shape(read.tree, {})

    @cached_property
    def parts(self) -> list[Node]:
        return list(walk(self.read.tree))

    def shape(self, node: Node) -> str:
        return self._shapes[id(node)]

    def _shape(self, tree: Any, bound: dict[str, str]) -> str:
        if isinstance(tree, list):
            return "[" + ",".join(self._shape(part, bound) for part in tree) + "]"
        if not isinstance(tree, dict):
            return json.dumps(tree)
        if tree.get("type") == "LAMBDA":
            bound = bound | _parameters(tree, len(bound))
        for name, query in ctes(tree):
            # A recursive one reads itself.
            self._ctes[name] = "itself"
            self._ctes[name] = self._shape(query, bound)
        given = {
            key: self._shape(part, bound)
            for key, part in tree.items()
            if key not in _ASIDE and key != "cte_map"
        }
        shape = self._own(tree, given, bound)
        shape = _short(str(tree.get("type")), shape)
        self._shapes[id(tree)] = shape
        return shape

    def _own(self, node: Node, given: dict[str, str], bound: dict[str, str]) -> str:
        kind = str(node.get("type"))
        if kind == "COLUMN_REF":
            return self._column(node, bound)
        if kind == "BASE_TABLE":
            name = node["table_name"].lower()
            return self._ctes.get(name, f"table {name}")
        if kind == "VALUE_CONSTANT" and node["literal"]["kind"] in ("INTEGER", "NUMERIC"):
            # 10, 10.0 and 1e1 are one limit.
            return f"number {plainly(Decimal(node['literal']['text']))}"
        if unordered := self._in_any_order(kind, node):
            return unordered
        if kind in _EITHER_WAY:
            return f"{kind}({','.join(sorted((given['left'], given['right'])))})"
        if kind in _TURNED:
            given = given | {"left": given["right"], "right": given["left"]}
            given["type"] = json.dumps(_TURNED[kind])
        elif kind == "SELECT_NODE":
            chosen = (self._shapes[id(part)] for part in node.get("select_list", []))
            given["select_list"] = "[" + ",".join(sorted(chosen)) + "]"
            grouped = [self._shapes[id(part)] for part in node.get("group_expressions") or []]
            if len(node.get("group_sets") or []) == 1:
                given |= {"group_sets": "all", "group_expressions": json.dumps(sorted(grouped))}
        elif kind == "TYPE" or "function_name" in given:
            named = {key: given[key].lower() for key in given if key.endswith("_name")}
            given |= named
        given["type"] = given.get("type", "").replace("ORDER_DEFAULT", "ASCENDING")
        return json.dumps(given, sort_keys=True)

    def _column(self, node: Node, bound: dict[str, str]) -> str:
        names = [name.lower() for name in node["column_names"]]
        if names[0] in bound:
            return f"column {'.'.join([bound[names[0]], *names[1:]])}"
        if len(names) == 1 and names[0] in self._ctes:
            return self._ctes[names[0]]
        return f"column {names[-1]}"

    def _in_any_order(self, kind: str, node: Node) -> str | None:
        """The shape of what holds several parts, where their order says nothing."""
        if kind == "COMPARE_BETWEEN":
            return f"CONJUNCTION_AND({' & '.join(sorted(set(self.halves(node))))})"
        if kind.startswith("CONJUNCTION"):
            return f"{kind}({' & '.join(sorted(set(self.joined(node))))})"
        if kind == "COMPARE_IN":
            asked, *values = (self._shapes[id(part)] for part in node["children"])
            return f"{kind}({asked} among {', '.join(sorted(set(values)))})"
        return None

    def joined(self, node: Node) -> list[str]:
        """The shapes of what one `and` or `or` joins, with those of the ones inside it."""
        found: list[str] = []
        for part in node["children"]:
            if part.get("type") == node["type"]:
                found += self.joined(part)
            elif part.get("type") == "COMPARE_BETWEEN" and node["type"] == "CONJUNCTION_AND":
                found += self.halves(part)
            else:
                found.append(self._shapes[id(part)])
        return found

    def halves(self, node: Node) -> list[str]:
        """The shapes of `x >= a` and `x <= b`, which `x between a and b` says."""
        sides = [(node["lower"], node["input"]), (node["input"], node["upper"])]
        return [self._no_more(*(self._shapes[id(side)] for side in pair)) for pair in sides]

    @staticmethod
    def _no_more(left: str, right: str) -> str:
        given = {"class": '"COMPARISON"', "left": left, "right": right}
        kind = "COMPARE_LESSTHANOREQUALTO"
        return _short(kind, json.dumps(given | {"type": json.dumps(kind)}, sort_keys=True))


def _short(kind: str, shape: str) -> str:
    joins = kind.startswith("CONJUNCTION") or kind == "COMPARE_BETWEEN"
    if kind not in QUERIES and (len(shape) <= _LONG or joins):
        return shape
    # A comparison is named as what it is turned to, whichever way it is written.
    digest = hashlib.sha256(shape.encode()).hexdigest()[:20]
    return f"{_TURNED.get(kind, kind)}:{digest}"


def _parameters(node: Node, seen: int) -> dict[str, str]:
    left = node["lhs"]
    names = [left] if left["type"] == "COLUMN_REF" else arguments(left)
    return {part["column_names"][0].lower(): f"@{seen + i}" for i, part in enumerate(names)}


def depth(query: Node, above: dict[str, tuple[str, ...]] | None = None) -> tuple[str, ...]:
    """The longest line of queries that select one from another below this one, the nearest first.

    A CTE and a query in brackets under `from` are one each. A query inside a condition or a value
    is none, but what it reads counts as read by the query it stands in.
    """
    known = dict(above or {})
    for name, body in ctes(query):
        known[name] = ()
        known[name] = (name, *depth(body, known))
    longest: tuple[str, ...] = ()
    left: list[Any] = [part for key, part in query.items() if key != "cte_map"]
    while left:
        part = left.pop()
        below: tuple[str, ...] = ()
        if isinstance(part, list):
            left += part
        elif isinstance(part, dict):
            if part.get("type") == "SUBQUERY" and "class" not in part:
                below = ("a query under from", *depth(part["subquery"]["node"], known))
            elif part.get("type") in QUERIES and part is not query:
                below = depth(part, known)
            elif part.get("type") in RELATIONS:
                below = max((known.get(name, ()) for name in _read(part)), key=len, default=())
            else:
                left += part.values()
        longest = max(longest, below, key=len)
    return longest


def _read(relation: Node) -> list[str]:
    """The names a relation reads: its own, or those a macro is given."""
    if relation["type"] == "BASE_TABLE":
        return [relation["table_name"].lower()]
    if not function(relation["function"]).startswith(MACRO):
        return []
    return [part["column_names"][0].lower() for part in columns(relation["function"])]
