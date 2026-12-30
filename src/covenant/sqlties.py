"""Where a query leaves open which row it takes: an order in which two rows may be equal.

DuckDB then gives whichever it met first, and the next build another one. An order is settled when
what it is partitioned and ordered by holds a key of the rows: one that a contract says no two rows
share, or that the query itself makes so, by a group, a `distinct` or one row per key. Where nothing
is known of the rows, an order of two terms or more is believed.
"""

import itertools
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property

from covenant.contracts import Table
from covenant.sqlread import REF
from covenant.sqltree import (
    QUERIES,
    Model,
    Node,
    arguments,
    called,
    constant,
    ctes,
    function,
    is_value,
    of_type,
)

Keys = Mapping[str, list[frozenset[str]]]  # of each model, the columns no two rows share
Finding = tuple[Node, str]
Path = tuple[str, ...]  # a column as it is written: its relation, if that is named, and its name

_WHATEVER = frozenset({"any_value", "first", "last", "arbitrary"})
_ENDS = frozenset({"first", "last"})  # with an order of their own, the row at its end
_BY_ORDER = frozenset(
    "arg_max arg_min max_by min_by arg_max_null arg_min_null arg_max_nulls_last "
    "arg_min_nulls_last".split()
)
_NUMBER = "WINDOW_ROW_NUMBER"
_RANKS = {"WINDOW_RANK": "rank()", "WINDOW_RANK_DENSE": "dense_rank()"}
# What gives another row's value, or a number by the order. One that takes a value may end its order
# with that value, as rows that are still equal then give the same.
_BY_PLACE = frozenset({_NUMBER, "WINDOW_NTILE", "WINDOW_LAG", "WINDOW_LEAD"})
_OF_A_ROW = frozenset({"WINDOW_FIRST_VALUE", "WINDOW_LAST_VALUE", "WINDOW_NTH_VALUE"})
_TEXTS = frozenset({"string_agg", "group_concat", "listagg"})
_LISTS = frozenset({"list", "array_agg"})
_TAKES_ONE = frozenset({"ARRAY_EXTRACT", "ARRAY_SLICE"})
# What gives one answer of a list, whichever order it is in, and what may stand between the two.
_ANY_ORDER = frozenset(
    "list_sort array_sort list_reverse_sort array_reverse_sort len array_length list_count "
    "list_unique list_min list_max list_contains list_has_all list_has_any".split()
)
# What gives several rows for one where it stands in a select list, by DuckDB's own functions.
_MULTIPLIES = frozenset("unnest unlist generate_subscripts regexp_split_to_table".split())
_HANDS_ON = frozenset({"list_distinct", "array_distinct", "flatten"})
_LESS = ("exclude", "replace", "rename")


def modifiers(query: Node, kind: str) -> list[Node]:
    return [part for part in query.get("modifiers") or [] if part["type"] == kind]


def _orders(part: Node) -> list[Node]:
    return [order["expression"] for order in part.get("orders") or []]


def _is_by_order(part: Node) -> bool:
    """Whether an aggregate takes the value of the row at one end of an order."""
    if part.get("class") != "FUNCTION":
        return False
    if function(part) in _ENDS:
        return bool(_orders(part.get("order_bys") or {}))
    return function(part) in _BY_ORDER and len(arguments(part)) > 1


def _terms(part: Node) -> list[Node]:
    """What the order of such an aggregate goes by."""
    if function(part) in _ENDS:
        return _orders(part["order_bys"])
    by = arguments(part)[1]
    return arguments(by) if function(by) in ("row", "struct_pack") else [by]


def _in_any_order(parts: Iterable[Node]) -> set[int]:
    """The lists of which only that is asked which no order changes, as in list_sort(list(x))."""
    found = set()
    for part in parts:
        if function(part) in _ANY_ORDER:
            inner = arguments(part)[0]
            while function(inner) in _HANDS_ON:
                inner = arguments(inner)[0]
            found.add(id(inner))
    return found


def _limit(query: Node) -> Node | None:
    """The limit of a query, if it chooses rows: `exists (select 1 … limit 1)` asks for none in
    particular."""
    limits = [m["limit"] for m in modifiers(query, "LIMIT_MODIFIER") if m.get("limit")]
    chosen = query.get("select_list") or [{}]
    return (
        limits[0]
        if limits and constant(limits[0]) != "0" and not all(map(is_value, chosen))
        else None
    )


def _within(tree: object) -> Iterator[Node]:
    """Each part of a query's own words, without those of a query inside them."""
    left = [tree]
    while left:
        part = left.pop()
        if isinstance(part, dict):
            if part.get("type") not in QUERIES:
                yield part
                left += reversed(part.values())
        elif isinstance(part, list):
            left += reversed(part)


def _own(query: Node) -> list[Node]:
    """What a query works out of the rows it reads."""
    said = (query.get(key) for key in ("select_list", "having", "qualify", "modifiers"))
    return list(_within(list(said)))


def _multiplies(query: Node) -> bool:
    """Whether a query may give one of its rows several times."""
    return any(function(part) in _MULTIPLIES for part in _within(query.get("select_list")))


def _all_of(condition: Node | None) -> list[Node]:
    if not condition:
        return []
    return condition["children"] if condition.get("type") == "CONJUNCTION_AND" else [condition]


_FIRST: Mapping[str, set[tuple[str | None, str | None]]] = {
    "COMPARE_EQUAL": {(None, "1"), ("1", None)},
    "COMPARE_LESSTHANOREQUALTO": {(None, "1")},
    "COMPARE_GREATERTHANOREQUALTO": {("1", None)},
    "COMPARE_LESSTHAN": {(None, "2")},
    "COMPARE_GREATERTHAN": {("2", None)},
}


def is_first(node: Node) -> bool:
    """`= 1`, `<= 1`, `< 2`, or the same turned round."""
    sides = constant(node.get("left") or {}), constant(node.get("right") or {})
    return sides in _FIRST.get(str(node.get("type")), set())


# A number that is to be a value or no more than it, and the same turned round.
_NO_MORE = ("COMPARE_EQUAL", "COMPARE_LESSTHANOREQUALTO", "COMPARE_LESSTHAN")
_AT_LEAST = ("COMPARE_EQUAL", "COMPARE_GREATERTHANOREQUALTO", "COMPARE_GREATERTHAN")


def _names(relation: Node) -> frozenset[str]:
    """What a query may call a relation."""
    held = [str(relation.get(name) or "").lower() for name in ("alias", "table_name")]
    return frozenset(name.removeprefix(REF) for name in held if name)


def _path(node: Node) -> Path:
    return tuple(map(str.lower, node.get("column_names") or []))


def _plain(nodes: Iterable[Node]) -> frozenset[str]:
    return frozenset(n["column_names"][-1].lower() for n in nodes if n["type"] == "COLUMN_REF")


def _equated(join: Node) -> dict[Path, Path]:
    """Each column of the right side that has to equal one of the left, both under a relation's
    name."""
    right = _names(join["right"])
    found: dict[Path, Path] = {}
    for part in _all_of(join.get("condition")):
        if part.get("type") != "COMPARE_EQUAL":
            continue
        sides = [_path(part["left"]), _path(part["right"])]
        theirs, ours = sides if sides[0][:1] and sides[0][0] in right else sides[::-1]
        if len(theirs) == len(ours) == 2 and theirs[0] in right and ours[0] not in right:
            found[theirs] = ours
    return found


@dataclass(frozen=True)
class _Rows:
    """The one relation whose rows a query reads, whatever it looks up beside them. Behind a join a
    column is that relation's only if it is written so, or equal to one that is."""

    relation: Node | None
    names: frozenset[str] = frozenset()
    joined: bool = False
    same: Mapping[Path, Path] = field(default_factory=dict)

    def own(self, nodes: list[Node]) -> frozenset[str]:
        if not self.joined:
            return _plain(nodes)
        paths = [self.same.get(path, path) for path in map(_path, nodes)]
        return frozenset(path[1] for path in paths if len(path) == 2 and path[0] in self.names)

    def given(self, chosen: list[Node], key: frozenset[str]) -> list[frozenset[str]]:
        """What a query that selects these calls the key, if it gives all of it on."""
        if self.joined:
            return [key] if self._keeps(chosen, key) else []
        starred = [part for part in chosen if part["type"] == "STAR"]
        given: dict[str, set[str]] = defaultdict(set)
        for part in chosen:
            for name in _plain([part]):
                given[name].add(called(part))
        if starred:
            # What a star leaves out is told by name, and nothing here reads which.
            for name in key:
                given[name].add(name)
        names = [sorted(given[name]) for name in sorted(key)]
        return [frozenset(each) for each in itertools.product(*names)]

    def _keeps(self, chosen: list[Node], key: frozenset[str]) -> bool:
        plain = [part for part in chosen if not part.get("alias")]
        # Of two columns with one name, the first is the one that is read.
        first = chosen[0]
        if first["type"] == "STAR" and not any(first.get(f"{how}_list") for how in _LESS):
            return str(first.get("relation_name") or "").lower() in {"", *self.names}
        others = [part for part in chosen if part.get("alias") or not self.own([part])]
        named = {str(part.get("alias") or "").lower() for part in others} | _plain(others)
        starred = any(part["type"] == "STAR" for part in others)
        return key <= self.own(plain) and not starred and not key & named


def keys_of(table: Table) -> list[frozenset[str]]:
    """The columns no two rows of a table share, by a promise that holds a build. Rows without a
    value share that, so a unique column is one only where it is required."""
    keys = [
        frozenset({c.name.lower()})
        for c in table.columns
        if c.unique and c.never_empty and c.severity("unique") == "error"
    ]
    if table.key and table.severity("primaryKey") == "error":
        keys.append(frozenset(c.name.lower() for c in table.key))
    return keys


class Ties:
    """What is known of the rows of each query in a model. A `strict` reading believes no order
    that nothing proves, and asks for one of a list too."""

    def __init__(self, model: Model, known: Keys, *, strict: bool = False) -> None:
        self.model, self.known, self.strict = model, known, strict
        self.ctes = {name: body for query in model.parts for name, body in ctes(query)}
        self._asked: set[str] = set()
        self.queries = [part for part in model.parts if part.get("type") == "SELECT_NODE"]

    # ------------------------------------------------------------------ what is unique

    def _rows(self, query: Node) -> _Rows:
        held, joined = query.get("from_table", {}), False
        same: dict[Path, Path] = {}
        while held.get("type") == "JOIN":
            pairs = _equated(held)
            # A join on a whole key of its right side finds one row there at most.
            if held["join_type"] not in ("INNER", "LEFT") or not any(
                key <= {name for _, name in pairs} for key in self._of_relation(held["right"])
            ):
                return _Rows(None)
            # A left join leaves the right side empty where it finds none, so nothing is equal.
            same |= pairs if held["join_type"] == "INNER" else {}
            held, joined = held["left"], True
        return _Rows(held, _names(held), joined, same)

    def _of_relation(self, relation: Node | None) -> list[frozenset[str]]:
        if relation is None:
            return []
        if relation.get("type") == "SUBQUERY":
            return self.keys(relation["subquery"]["node"])
        if relation.get("type") != "BASE_TABLE":
            return []
        name = relation["table_name"].lower()
        if name in self.ctes and name not in self._asked:
            self._asked.add(name)  # one that reads itself says nothing of itself
            found = self.keys(self.ctes[name])
            self._asked.remove(name)
            return found
        return self.known.get(name.removeprefix(REF), [])

    def keys(self, query: Node) -> list[frozenset[str]]:
        """Column sets no two rows of a query share, by the names it gives them, or none where
        nothing says so. An empty set is that of a query with one row."""
        if query["type"] != "SELECT_NODE" or len(query.get("group_sets") or []) > 1:
            return []
        chosen, found = query["select_list"], []
        distinct = modifiers(query, "DISTINCT_MODIFIER")
        if distinct and not distinct[0].get("distinct_on_targets") and all(map(called, chosen)):
            found.append(frozenset(map(called, chosen)))
        if _multiplies(query):
            return found
        if grouped := query.get("group_expressions"):
            return [*found, *self._called(query, grouped)]
        for window in self._first_rows(query):
            found += self._called(query, window.get("partitions") or [])
        rows = self._rows(query)
        below = self._of_relation(rows.relation)
        return found + [key for each in below for key in rows.given(chosen, each)]

    def _called(self, query: Node, parts: list[Node]) -> list[frozenset[str]]:
        """What a query calls these, if it gives all of them."""
        chosen = query["select_list"]
        names = {self.model.shape(part): called(part) for part in chosen}
        aliases = {str(part.get("alias") or "").lower() for part in chosen} - {""}
        starred = any(part["type"] == "STAR" for part in chosen)
        found = []
        for part in parts:
            own = "".join(_plain([part]))
            name = names.get(self.model.shape(part), own if own in aliases or starred else "")
            if not name:
                return []
            found.append(name)
        return [frozenset(found)]

    def _first_rows(self, query: Node) -> Iterator[Node]:
        """The row_number that a query keeps the first of."""
        for part in _all_of(query.get("qualify")):
            if is_first(part):
                sides = [self._meant(query, part[side]) for side in ("left", "right")]
                yield from (side for side in sides if side.get("type") == _NUMBER)

    def _meant(self, query: Node, node: Node) -> Node:
        """What stands behind a name that the query itself gave."""
        if node.get("type") == "COLUMN_REF" and len(node["column_names"]) == 1:
            name = node["column_names"][0].lower()
            for part in query["select_list"]:
                if str(part.get("alias") or "").lower() == name:
                    return part  # type: ignore[no-any-return]
        return node

    # ------------------------------------------------------------- what is left open

    def open(
        self,
        query: Node,
        by: list[Node],
        orders: list[Node],
        *,
        groups: bool = True,
        picks: bool = False,
    ) -> str | None:
        """Why an order may leave ties among the rows of each `by`, or nothing. With `groups` its
        rows are those that the query groups, and else those that it reads. Where nothing is known
        of the rows an order is believed, but one of a single term that `picks` a row."""
        if not orders:
            return "it has no order: say one, and end it with a key"
        written = [*by, *orders]
        decided = [*written, *(self._meant(query, part) for part in written)]
        if groups and (grouped := query.get("group_expressions")):
            shapes = {self.model.shape(part) for part in decided}
            meant = [self._meant(query, part) for part in grouped]
            settled = all(self.model.shape(part) in shapes for part in meant)
            # A group may be told by fewer columns than it is written with.
            if settled or (len(orders) > 1 and not picks and not self.strict):
                return None
            return self._needs([", ".join(sorted(filter(None, map(called, meant))))])
        rows = self._rows(query)
        keys = self._of_relation(rows.relation)
        own = rows.own(decided)
        if any(key <= own for key in keys):
            return None
        bare = {path[0] for path in map(_path, written) if len(path) == 1} if rows.joined else set()
        # A bare name behind a join may be either side's, so it proves nothing and refutes nothing.
        if keys and not any(key <= own | bare for key in keys):
            return self._needs(sorted(", ".join(sorted(key)) for key in keys))
        if self.strict and not keys:
            return (
                "nothing says which columns no two of its rows share, so its order may leave ties"
            )
        if len(orders) > 1 or not picks:
            return None
        return (
            "its order has one term, and nothing says that no two rows share it: end it with a key"
        )

    @staticmethod
    def _needs(keys: list[str]) -> str:
        named = " or ".join(filter(None, keys)) or "all that it groups by"
        return f"its order leaves ties: end it with what no two rows share ({named})"

    def _holds(self, orders: list[Node], value: Node) -> bool:
        """Whether rows that are equal in an order have the same value too."""
        return self.model.shape(value) in {self.model.shape(order) for order in orders}

    # ---------------------------------------------------------------------- findings

    def unsettled(self) -> Iterator[Finding]:
        """What takes a row by its place where the order does not say which row that is."""
        for query in self.queries:
            yield from self._windows(query)
            yield from self._aggregates(query)
            yield from self._by_order(query)
        for part in self.model.parts:
            if part.get("type") in QUERIES:
                yield from self._cut(part)

    def findings(self) -> Iterator[Finding]:
        """That, and what says it in another form than the one."""
        for query in self.queries:
            yield from self._windows(query)
            yield from self._ranks(query)
            yield from self._aggregates(query)
            yield from self._by_order(query)
        for part in self.model.parts:
            if part.get("sample"):
                yield part, "a sample has other rows in every build"
            if part.get("type") in QUERIES:
                yield from self._limits(part)
            elif part.get("ref_type") == "ASOF":
                yield from self._asof(part)
        yield from self._later()

    def _windows(self, query: Node) -> Iterator[Finding]:
        asked = list(_within(query.get("qualify")))
        picking = {id(self._meant(query, part)) for part in asked}
        for part in _own(query):
            kind, orders = str(part.get("type")), _orders(part)
            counted = f"{part.get('start')} {part.get('end')}"
            by_rows = "_ROWS" in counted and orders and part.get("class") == "WINDOW"
            if kind in _OF_A_ROW and arguments(part) and self._holds(orders, arguments(part)[0]):
                continue
            if kind in _BY_PLACE | _OF_A_ROW or by_rows:
                by = part.get("partitions") or []
                if said := self.open(query, by, orders, picks=id(part) in picking):
                    yield part, said

    def _ranks(self, query: Node) -> Iterator[Finding]:
        for part in _within(query.get("qualify")):
            if is_first(part):
                for side in ("left", "right"):
                    kind = str(self._meant(query, part[side]).get("type"))
                    if kind in _RANKS:
                        yield part, f"`{_RANKS[kind]}` keeps every row that ties: `row_number()`"

    def _aggregates(self, query: Node) -> Iterator[Finding]:
        own = _own(query)
        taken = {id(p["children"][0]) for p in own if p.get("type") in _TAKES_ONE}
        settled = _in_any_order(own)
        for part in own:
            name = function(part)
            if _is_by_order(part) or id(part) in settled:
                continue
            if name in _WHATEVER and part.get("class") in ("FUNCTION", "WINDOW"):
                yield part, f"`{name}` gives what came first; min() of one value is it"
            elif name == "mode":
                yield part, "`mode` gives whichever came first of those that are as frequent"
            elif said := self._listed(query, part, takes_one=id(part) in taken):
                yield part, f"{said}, or with the value itself"

    def _listed(self, query: Node, part: Node, *, takes_one: bool) -> str | None:
        if function(part) not in _TEXTS | _LISTS or part.get("class") != "FUNCTION":
            return None
        orders = _orders(part.get("order_bys") or {})
        if self._holds(orders, arguments(part)[0]):
            return None
        if not (orders or takes_one or self.strict) and function(part) in _LISTS:
            return None  # as a set; which order it has is not said
        by = query.get("group_expressions") or []
        return self.open(query, by, orders, groups=False, picks=takes_one)

    def _by_order(self, query: Node) -> Iterator[Finding]:
        """arg_max, `last(x order by y)` and their like, and the order each goes by."""
        taken = [part for part in _own(query) if _is_by_order(part)]
        orders = Counter(map(self._order, taken))
        for part in taken:
            value, terms = arguments(part)[0], _terms(part)
            if orders[self._order(part)] > 1:
                yield part, "several of these over one order pick a row in pieces"
            elif not self._holds(terms, value) and not self._is_settled(query, part, terms):
                name = function(part)
                form = f"{name}(x order by …, x)" if name in _ENDS else f"{name}(x, (…, x))"
                yield part, f"its order may leave ties: end it with the value, {form}"

    def _is_settled(self, query: Node, part: Node, terms: list[Node]) -> bool:
        """Whether an order of an aggregate holds a key of the rows, which something has to say."""
        by = part.get("partitions") or query.get("group_expressions") or []
        return (
            len(terms) > 1
            and bool(self._of_relation(self._rows(query).relation))
            and (self.open(query, by, terms, groups=False) is None)
        )

    def _order(self, part: Node) -> tuple[str, str]:
        """What an arg_max or a `last` orders by, and which rows it looks at."""
        looked = part.get("filter")
        shape = self.model.shape
        by = part["order_bys"] if function(part) in _ENDS else arguments(part)[1]
        return shape(by), shape(looked) if looked else ""

    def _limits(self, query: Node) -> Iterator[Finding]:
        for found in modifiers(query, "DISTINCT_MODIFIER"):
            if found.get("distinct_on_targets"):
                yield found, "`distinct on`"
        ordered = modifiers(query, "ORDER_MODIFIER")
        if ordered and (limit := _limit(query)) and constant(limit) == "1":
            yield ordered[0], "`order by … limit 1`"
        else:
            yield from self._cut(query)

    def _cut(self, query: Node) -> Iterator[Finding]:
        """A `limit` whose rows are not the same in every build."""
        if (limit := _limit(query)) is None:
            return
        ordered = modifiers(query, "ORDER_MODIFIER")
        if not ordered:
            yield limit, "`limit` without an order gives any rows"
        elif said := self._open_at_the_end(query, _orders(ordered[0])):
            yield ordered[0], said

    def _open_at_the_end(self, query: Node, orders: list[Node]) -> str | None:
        if query["type"] != "SELECT_NODE":
            return self.open({"select_list": []}, [], orders, picks=True)
        if modifiers(query, "DISTINCT_MODIFIER") and all(map(called, query["select_list"])):
            lacking = {*map(called, query["select_list"])} - _plain(orders)
            return self._needs([", ".join(sorted(lacking))]) if lacking else None
        if _multiplies(query):
            query = {"select_list": []}  # it is cut after that, so no key of its rows settles it
        return self.open(query, [], orders, picks=True)

    def _asof(self, join: Node) -> Iterator[Finding]:
        """It takes one row of its right side, the nearest."""
        right, keys = _names(join["right"]), self._of_relation(join["right"])
        paths = [_path(node) for node in of_type(join.get("condition"), "COLUMN_REF")]
        asked = {path[1] for path in paths if len(path) == 2 and path[0] in right}
        asked |= {name.lower() for name in join.get("using_columns") or []}
        if keys and not any(key <= asked for key in keys):
            needs = " or ".join(sorted(", ".join(sorted(key)) for key in keys))
            yield (
                join,
                f"`asof join` takes any of the rows that tie: join on what is unique ({needs})",
            )

    @cached_property
    def _numbered(self) -> dict[str, str]:
        """The names that the model gives a row_number or a rank, with which it is."""
        kinds = {_NUMBER: "row_number()", **_RANKS}
        windows = of_type(self.model.read.tree, *kinds)
        return {w["alias"].lower(): kinds[w["type"]] for w in windows if w.get("alias")}

    def _asked_later(self) -> Iterator[tuple[Node, Mapping[str, str]]]:
        """Each condition, with those of the numbers that another query gave it."""
        for part in self.model.parts:
            for condition in (part.get("where_clause"), part.get("condition")):
                if condition:
                    yield condition, self._numbered
        for query in self.queries:
            if query.get("qualify"):
                own = {str(part.get("alias") or "").lower() for part in query["select_list"]}
                others = {n: kind for n, kind in self._numbered.items() if n not in own}
                yield query["qualify"], others

    def _later(self) -> Iterator[Finding]:
        """Where such a number is compared by `where` or a join, after the query that gives it."""
        for condition, numbered in self._asked_later():
            for part in of_type(condition, *_FIRST):
                number, by, kinds = part["left"], part["right"], _NO_MORE
                if is_value(number):
                    number, by, kinds = by, number, _AT_LEAST
                kind = numbered.get("".join(_plain([number])))
                limited = kind == "row_number()" and is_value(by) and part["type"] in kinds
                if kind and (limited or is_first(part)):
                    yield part, "compare row_number() in `qualify`, in the query that gives it"
