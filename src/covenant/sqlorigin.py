"""Whether two parts that say the same words speak of the same columns.

A shape (sqltree.py) knows a column by its name alone, as `o.amount` and `amount` may be one. So of
two parts with one shape, this asks which relation each column is of. Two queries differ where a
column is of another relation. Two rules differ where one of them stands beside what the other is
of: behind a join of orders and parcels, `o.amount > 10` and `p.amount > 10` are two, unless one
took its amount from the other. In models that know nothing of each other they are one, as someone
wrote the same limit twice. What nothing here can tell counts as the same.
"""

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field

from covenant.sqlread import REF
from covenant.sqltree import (
    Model,
    Node,
    arguments,
    called,
    columns,
    ctes,
    is_variable,
)

Part = tuple[Model, Node]
Sources = frozenset[tuple[str, str]]  # columns worked out from no other: of what, and the name
# Of each word in each condition of a rule, what it is worked out from, and what the columns with
# that name are that the query could have taken in its place.
Words = dict[tuple[str, str], tuple[Sources | None, Sources]]


@dataclass(frozen=True)
class At:
    """The relation a column is of, and which of those alike under one `from`."""

    relation: Node
    nth: int
    name: str
    query: Node  # the one that reads the relation


_Scope = dict[str, tuple[Node, int, Node] | None]  # by what a query calls it; "" for a bare name


def _calls(relation: Node) -> str:
    return str(relation.get("alias") or relation.get("table_name") or "").lower().removeprefix(REF)


class Bound:
    """Of each column in a model, the relation it is of, or None where that is not said. What a
    lambda names is no column, and is left out."""

    def __init__(self, model: Model) -> None:
        self.model = model
        self.ctes = {name: body for query in model.parts for name, body in ctes(query)}
        self.of: dict[int, At | None] = {}
        self.under: dict[int, list[Node]] = {}  # the relations each query reads
        self._bind(model.read.tree, {}, frozenset())

    def _bind(self, tree: object, scope: _Scope, given: frozenset[str]) -> None:
        if isinstance(tree, list):
            for part in tree:
                self._bind(part, scope, given)
        elif isinstance(tree, dict):
            kind = tree.get("type")
            if kind == "SELECT_NODE":
                self._select(tree, scope, given)
            elif kind == "COLUMN_REF":
                self._column(tree, scope, given)
            else:
                if kind == "LAMBDA":
                    named = columns(tree["lhs"]) or arguments(tree["lhs"])
                    given |= {part["column_names"][0].lower() for part in named}
                self._bind(list(tree.values()), scope, given)

    def _column(self, node: Node, scope: _Scope, given: frozenset[str]) -> None:
        names = [name.lower().removeprefix(REF) for name in node["column_names"]]
        if names[0] in given or is_variable(node):
            return
        qualified = names[0] in scope and len(names) > 1
        held = scope[names[0]] if qualified else scope.get("")
        name = names[1 if qualified else 0]
        self.of[id(node)] = At(held[0], held[1], name, held[2]) if held else None

    def _select(self, query: Node, scope: _Scope, given: frozenset[str]) -> None:
        for _, body in ctes(query):
            self._bind(body, scope, given)
        read: list[Node] = []
        joins: list[Node] = []
        inner = self._from(query.get("from_table") or {}, query, scope, given, read, joins)
        self.under[id(query)] = read
        # A bare name in a condition's query may be of the query around it.
        if read:
            alone = len(read) == 1 and "" not in scope
            inner[""] = (read[0], 0, query) if alone else None
        rest = [part for key, part in query.items() if key not in ("cte_map", "from_table")]
        rest += [part for join in joins for key, part in join.items() if key not in _SIDES]
        self._bind(rest, inner, given)

    def _from(
        self,
        held: Node,
        query: Node,
        scope: _Scope,
        given: frozenset[str],
        read: list[Node],
        joins: list[Node],
    ) -> _Scope:
        if held.get("type") == "JOIN":
            joins.append(held)
            left = self._from(held["left"], query, scope, given, read, joins)
            return self._from(held["right"], query, left, given, read, joins)
        if held.get("type", "EMPTY") == "EMPTY":
            return dict(scope)
        # A query under `from` may read what stands before it, but by its name.
        self._bind(list(held.values()), {k: v for k, v in scope.items() if k}, given)
        shape = self.model.shape(held)
        nth = sum(self.model.shape(other) == shape for other in read)
        read.append(held)
        return scope | {_calls(held): (held, nth, query)}


_SIDES = ("left", "right")


class _Exact(Model):
    """A model whose shapes name the relation of each column as well."""

    def __init__(self, bound: Bound) -> None:
        self._bound = bound
        super().__init__(bound.model.read)

    def _column(self, node: Node, bound: dict[str, str]) -> str:
        named = super()._column(node, bound)
        return f"{named} of {self._relation(node)}" if id(node) in self._bound.of else named

    def _relation(self, node: Node) -> str:
        at = self._bound.of[id(node)]
        return f"{self._bound.model.shape(at.relation)} {at.nth}" if at else "?"


def _may_match(one: Counter[str], other: Counter[str]) -> bool:
    """Whether what is not told, as `?`, may be what the other has more of."""
    left, right = one - other, other - one
    return left.total() - left["?"] <= right["?"] and right.total() - right["?"] <= left["?"]


@dataclass
class Origins:
    """Where the columns of a repository's models come from."""

    models: Mapping[str, list[Model]]  # each reading of a model, by its name in lower case
    _bound: dict[int, Bound] = field(default_factory=dict)
    _exact: dict[int, _Exact] = field(default_factory=dict)
    _found: dict[tuple[int, str], Sources | None] = field(default_factory=dict)

    def bound(self, model: Model) -> Bound:
        if id(model) not in self._bound:
            self._bound[id(model)] = Bound(model)
        return self._bound[id(model)]

    # --------------------------------------------------------------------------- queries

    def is_told(self, model: Model, node: Node) -> bool:
        """Whether each column of a part, and of the CTEs it may read, has its relation."""
        bound = self.bound(model)
        parts = [node, *bound.ctes.values()]
        return all(bound.of.get(id(part), True) for part in columns(parts))

    def same_query(self, one: Part, other: Part) -> bool:
        if self.is_told(*one) and self.is_told(*other):
            return self._shape(*one) == self._shape(*other)
        mine, theirs = self._relations(*one), self._relations(*other)
        return all(_may_match(mine[name], theirs[name]) for name in mine.keys() | theirs.keys())

    def _exactly(self, model: Model) -> _Exact:
        if id(model) not in self._exact:
            self._exact[id(model)] = _Exact(self.bound(model))
        return self._exact[id(model)]

    def _shape(self, model: Model, node: Node) -> str:
        return self._exactly(model).shape(node)

    def _relations(self, model: Model, node: Node) -> dict[str, Counter[str]]:
        """How often each word stands for a column of which relation."""
        exact, bound = self._exactly(model), self.bound(model)
        found: dict[str, Counter[str]] = defaultdict(Counter)
        for part in columns(node):
            if id(part) in bound.of:
                found[model.shape(part)][exact._relation(part)] += 1
        return found

    # ----------------------------------------------------------------------------- rules

    def words(self, model: Model, nodes: tuple[Node, ...]) -> Words:
        bound = self.bound(model)
        found: Words = {}
        for part, inside in ((part, node) for node in nodes for part in columns(node)):
            if id(part) in bound.of:
                word, at = (model.shape(inside), model.shape(part)), bound.of[id(part)]
                own = self._at(bound, at) if at else self._said(model, part)
                known, beside = found.get(word, (frozenset(), frozenset()))
                told = None if own is None or known is None else own | known
                found[word] = told, beside | (self._beside(bound, at) if at else frozenset())
        return found

    def _beside(self, bound: Bound, at: At) -> Sources:
        others = [one for one in bound.under[id(at.query)] if one is not at.relation]
        return _all_told([self._of(bound, one, at.name) for one in others]) or frozenset()

    def _said(self, model: Model, node: Node) -> Sources | None:
        """A bare word in a contract's own SQL, which reads what the contract's model does."""
        written = self.models.get(model.name.lower(), [])
        if model.read.tree.get("from_table", {}).get("type") != "EMPTY" or model in written:
            return None
        name = node["column_names"][0].lower()
        for each in written:
            bound = self.bound(each)
            tree = each.read.tree
            held = [self._of(bound, one, name) for one in bound.under.get(id(tree), [])]
            if told := _all_told(held) or self._given(bound, tree, name):
                return told
        return None

    def _at(self, bound: Bound, at: At) -> Sources | None:
        """A name may also be one that the query itself gives."""
        given = {str(part.get("alias") or "").lower() for part in at.query["select_list"]}
        own = self._given(bound, at.query, at.name) if at.name in given else None
        return _all_told([self._of(bound, at.relation, at.name), own])

    def _of(self, bound: Bound, relation: Node, name: str) -> Sources | None:
        kind = relation.get("type")
        if relation.get("column_name_alias"):
            return None
        if kind == "SUBQUERY":
            return self._given(bound, relation["subquery"]["node"], name)
        if kind == "TABLE_FUNCTION":
            return frozenset({(bound.model.shape(relation), name)})
        if kind != "BASE_TABLE":
            return None
        table = relation["table_name"].lower()
        if table in bound.ctes:
            return self._given(bound, bound.ctes[table], name)
        read = self.models.get(table.removeprefix(REF), [])
        if not read:
            return frozenset({(table, name)})
        return _each_told([self._given(self.bound(m), m.read.tree, name) for m in read])

    def _given(self, bound: Bound, query: Node, name: str) -> Sources | None:
        """What a column that a query gives is worked out from."""
        key = (id(query), name)
        if key not in self._found:
            self._found[key] = None  # one that is worked out from itself is not told
            self._found[key] = self._worked_out(bound, query, name)
        return self._found[key]

    def _worked_out(self, bound: Bound, query: Node, name: str) -> Sources | None:
        if query["type"] == "SET_OPERATION_NODE":
            sides = query.get("children") or [query[side] for side in _SIDES]
            return _each_told([self._given(bound, side, name) for side in sides])
        if query["type"] != "SELECT_NODE":
            return None
        chosen = query["select_list"]
        if made := next((part for part in chosen if called(part) == name), None):
            held = [bound.of[id(c)] for c in columns(made) if id(c) in bound.of]
            told = _each_told([self._at(bound, at) if at else None for at in held])
            return told if held else frozenset({(bound.model.name, name)})
        if not any(part["type"] == "STAR" for part in chosen):
            return None
        return _all_told([self._of(bound, one, name) for one in bound.under[id(query)]])

    @staticmethod
    def same_rule(one: Words, other: Words) -> bool:
        for word in one.keys() & other.keys():
            (mine, by_mine), (theirs, by_theirs) = one[word], other[word]
            if mine and theirs and not mine & theirs and (mine & by_theirs or theirs & by_mine):
                return False
        return True


def _all_told(found: list[Sources | None]) -> Sources | None:
    """All of those that are told."""
    return frozenset().union(*filter(None, found)) or None


def _each_told(found: list[Sources | None]) -> Sources | None:
    """All of them, or nothing where one is not told."""
    return _all_told(found) if all(found) else None
