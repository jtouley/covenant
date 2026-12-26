"""What is written in more than one place: whole queries, and business rules.

A rule is an expression that decides something: a limit or a set of values a column is compared
with, conditions that hold together, a choice, a value that stands in for an empty one, the row
that wins, an aggregate of some of the rows or with a parameter, a calculation of three steps or
more. Two places say the same rule when its parts have the same shape (sqltree.py).

These are no rules, however often they stand somewhere: how two relations are joined, whether a
value is empty, a column compared with one value or with nought, a bare aggregate, a text put
together. Nor does this see a rule that is written in two ways that mean the same, such as
`price > 100` and `not price <= 100`.
"""

import itertools
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

from covenant.project import SqlKind
from covenant.sqlorigin import Origins
from covenant.sqlread import MACRO, Place, Rendered, parsed
from covenant.sqltree import (
    QUERIES,
    RELATIONS,
    Model,
    Node,
    arguments,
    columns,
    constant,
    function,
    is_value,
    of_type,
    span,
    values,
    walk,
)

_NUMBERED = "WINDOW_ROW_NUMBER"
_WITH_PARAMETER = frozenset(
    "quantile quantile_cont quantile_disc approx_quantile string_agg".split()
)
_TELLS_EMPTY = frozenset({"OPERATOR_IS_NULL", "OPERATOR_IS_NOT_NULL"})
_TRUTH = frozenset({"true", "false"})
_NOUGHT = frozenset({"0", "1", ""})
_STEPS = frozenset({"FUNCTION", "OPERATOR_CAST"})


@dataclass(frozen=True)
class Site:
    """One place a part stands in, in one reading of a model."""

    model: Model
    first: int
    last: int
    text: str
    nodes: tuple[Node, ...] = field(default=(), compare=False, repr=False)

    @property
    def place(self) -> Place:
        return self.model.read.place(self.first)

    def holds(self, other: "Site") -> bool:
        same = self.model is other.model
        return same and self.first <= other.first and other.last <= self.last


@dataclass
class Group:
    """Something of one shape, and everywhere it stands."""

    kind: SqlKind
    sites: list[Site] = field(default_factory=list)
    shape: str = ""

    def places(self) -> dict[Place, Site]:
        found: dict[Place, Site] = {}
        for site in self.sites:
            found.setdefault(site.place, site)
        return found

    def models(self) -> set[str]:
        """The models it stands in. What a macro writes out stands in the macro alone."""
        return {site.model.name for site in self.places().values()}

    def size(self) -> int:
        return max(site.last - site.first for site in self.sites)

    def inside(self, other: "Group") -> bool:
        return all(any(held.holds(site) for held in other.sites) for site in self.sites)


def _site(model: Model, *parts: Node) -> Site | None:
    spans = list(dict.fromkeys(span(part) for part in parts))
    first, last = min(at for at, _ in spans), max(at for _, at in spans)
    if not last:
        return None
    text = " and ".join(model.read.text(*at) for at in spans)
    return Site(model, first, last, text, parts)


# --------------------------------------------------------------------- whole queries


def _query(model: Model, query: Node) -> Site | None:
    """A query from its `select` on, which has no place of its own in the tree."""
    found = _site(model, query)
    if found is None:
        return None
    before = model.read.sql[: found.first].lower()
    first = max(before.rfind(b"select"), before.rfind(b"with "), 0)
    return Site(model, first, found.last, model.read.text(first, found.last), (query,))


def _only_tests_a_join(query: Node) -> bool:
    """`select 1 from other where other.id = this.id`, as `exists` asks it."""
    where = query.get("where_clause") or {}
    parts = where.get("children", []) if where.get("type") == "CONJUNCTION_AND" else [where]
    chosen = query.get("select_list") or [{}]
    return all(map(_joins, parts)) and constant(chosen[0]) == "1"


def _does_something(query: Node) -> bool:
    """Whether a query is more than columns taken from one relation."""
    if query["type"] != "SELECT_NODE":
        return True
    held = query.get("from_table", {})
    if held.get("type") == "EMPTY":
        return all(is_value(part) for part in query["select_list"])
    if not of_type(held, *RELATIONS) or _only_tests_a_join(query):
        return False
    asked = ("where_clause", "qualify", "having", "group_expressions", "modifiers")
    plain = {"COLUMN_REF", "STAR", "VALUE_CONSTANT"}
    worked = any(part.get("type") not in plain for part in query["select_list"])
    return worked or held.get("type") == "JOIN" or any(query.get(key) for key in asked)


def _queries(model: Model, writes_a_query: Iterable[str]) -> Iterator[tuple[str, Site | None]]:
    for part in model.parts:
        if part.get("type") in QUERIES and _does_something(part):
            yield model.shape(part), _query(model, part)
        if part.get("type") == "TABLE_FUNCTION":
            called = function(part["function"])
            if called.removeprefix(MACRO) in writes_a_query:
                yield model.shape(part["function"]), _site(model, part)


# ----------------------------------------------------------------------------- rules


def _joins(condition: Node) -> bool:
    """Whether a condition compares two columns, as a join does."""
    sides = [condition.get("left") or {}, condition.get("right") or {}]
    return all(side.get("type") == "COLUMN_REF" and not is_value(side) for side in sides)


def _is_first(node: Node) -> bool:
    sides = [node["left"], node["right"]]
    numbered = any(side.get("type") == _NUMBERED for side in sides)
    return numbered and any(constant(side) in ("1", "2") for side in sides)


def _compares(node: Node) -> bool:
    if not values(node) or not columns(node):
        return False
    sides = [node["left"], node["right"]]
    fixed = [side for side in sides if is_value(side)]
    if any(constant(side) in _TRUTH for side in fixed):
        return True  # `is not true`, of a column that may be empty
    if any(constant(side) in _NOUGHT for side in fixed):
        return False
    other: Node = next((side for side in sides if not is_value(side)), {})
    one_value = node["type"] in ("COMPARE_EQUAL", "COMPARE_NOTEQUAL")
    return not (one_value and fixed and other.get("type") == "COLUMN_REF")


def _stands_in(node: Node) -> bool:
    """`coalesce(x, 'unknown')`; nought and no text are what a sum or a text begins with."""
    last = node["children"][-1]
    return is_value(last) and bool(columns(node)) and constant(last) not in ("0", "")


def _calculates(node: Node) -> bool:
    steps = [part for part in walk(node) if part.get("type") in _STEPS and columns(part)]
    called = {function(part) for part in steps} - {""}
    own = {name for name in called if name.startswith(MACRO)}
    return (
        len(steps) >= 3
        and bool(values(node) and columns(node))
        and not called - own <= {"||", "concat"}
    )


def _calls(node: Node) -> bool:
    if node.get("filter"):
        return True
    if function(node).startswith(MACRO):
        return False
    return (function(node) in _WITH_PARAMETER and bool(values(node))) or _calculates(node)


def _decides(node: Node) -> bool:
    kind = node.get("type")
    if node.get("class") == "COMPARISON":
        return _is_first(node) or _compares(node)
    if kind in ("COMPARE_IN", "COMPARE_NOT_IN"):
        return len(node["children"]) > 2 and bool(columns(node))
    if kind == "OPERATOR_COALESCE":
        return _stands_in(node)
    if kind == "FUNCTION" and node.get("class") == "FUNCTION":
        return _calls(node)
    return kind in ("CASE_EXPR", "CONJUNCTION_OR")


def winner(model: Model, window: Node) -> str:
    """Which row wins: the key, and the first term of the order. What follows it settles ties, and
    two places that settle them in two ways still say one rule."""
    keys = sorted(model.shape(part) for part in window.get("partitions") or [])
    first = [
        (model.shape(order["expression"]), order["type"].replace("ORDER_DEFAULT", "ASCENDING"))
        for order in (window.get("orders") or [])[:1]
    ]
    return f"the row that wins {keys} {first}"


def _named_arguments(model: Model) -> set[int]:
    """`hive_partitioning = false`, which a table function is given and no row is compared with."""
    called = (part["function"] for part in model.parts if part.get("type") == "TABLE_FUNCTION")
    return {id(given) for function_ in called for given in arguments(function_)}


def _rules(model: Model) -> Iterator[tuple[str, Site | None]]:
    given = _named_arguments(model)
    for part in model.parts:
        if id(part) in given or not _decides(part):
            continue
        if part.get("class") == "COMPARISON" and _is_first(part):
            yield winner(model, of_type(part, _NUMBERED)[0]), _site(model, part)
        else:
            yield model.shape(part), _site(model, part)


# ------------------------------------------------------------ conditions that hold together


_HOLD_TOGETHER = ("CONJUNCTION_AND", "COMPARE_BETWEEN")


def _conditions(model: Model, node: Node) -> Iterator[tuple[str, Node]]:
    """The shape of each condition, and where it stands. `between` is two of them."""
    if node["type"] == "COMPARE_BETWEEN":
        bounds = zip(model.halves(node), (node["lower"], node["upper"]), strict=True)
        yield from ((half, node) for half, by in bounds if values([node["input"], by]))
        return
    for part in node["children"]:
        if part.get("type") in _HOLD_TOGETHER:
            yield from _conditions(model, part)
        elif not _joins(part):
            yield model.shape(part), part


def _tells(node: Node) -> bool:
    return node.get("type") not in _TELLS_EMPTY


Together = tuple[Model, dict[str, Node]]


def _together(models: list[Model]) -> Iterator[Group]:
    """Two or more conditions that stand in two models, alone or among others."""
    held: dict[frozenset[str], list[Together]] = defaultdict(list)
    for model in models:
        for part in model.parts:
            if part.get("type") in _HOLD_TOGETHER and columns(part):
                parts = dict(_conditions(model, part))
                if sum(map(_tells, parts.values())) > 1:
                    held[frozenset(parts)].append((model, parts))
    shared = {one & other for one, other in itertools.combinations_with_replacement(held, 2)}
    for each in shared:
        found = [entry for whole, entries in held.items() if each <= whole for entry in entries]
        if sum(_tells(found[0][1][shape]) for shape in each) > 1:
            sites = (
                _site(model, *(parts[s] for s in parts if s in each)) for model, parts in found
            )
            shape = f"CONJUNCTION_AND({' & '.join(sorted(each))})"
            yield Group("repeated_rule", [site for site in sites if site], shape)


# --------------------------------------------------------------------------- the whole


def _grouped(
    kind: SqlKind, models: list[Model], finds: Callable[[Model], Iterator[tuple[str, Site | None]]]
) -> list[Group]:
    found: dict[str, Group] = {}
    for model in models:
        for shape, site in finds(model):
            if site:
                found.setdefault(shape, Group(kind, shape=shape)).sites.append(site)
    return list(found.values())


def _is_twice(group: Group) -> bool:
    return len(group.places() if group.kind == "repeated_query" else group.models()) > 1


def _apart(group: Group, origins: Origins) -> Iterator[Group]:
    """A group by what its columns are of. A place where that is not told belongs to each."""
    held = [(site, origins.words(site.model, site.nodes)) for site in group.sites]

    def same(one: int, other: int) -> bool:
        (site, mine), (another, theirs) = held[one], held[other]
        if group.kind == "repeated_rule":
            return origins.same_rule(mine, theirs)
        return origins.same_query((site.model, site.nodes[0]), (another.model, another.nodes[0]))

    def is_told(at: int) -> bool:
        site, words = held[at]
        if group.kind == "repeated_rule":
            return all(own is not None for own, _ in words.values())
        return origins.is_told(site.model, site.nodes[0])

    told = {at for at in range(len(held)) if is_told(at)}
    kinds: list[set[int]] = []
    for at in sorted(told):
        alike = [kind for kind in kinds if any(same(at, other) for other in kind)]
        kinds = [kind for kind in kinds if kind not in alike] + [{at}.union(*alike)]
    for at in sorted(set(range(len(held))) - told):
        alike = [kind for kind in kinds if any(same(at, other) for other in kind)]
        for kind in alike or [set()]:
            kind.add(at)
            if not alike:
                kinds.append(kind)
    for kind in kinds:
        yield Group(group.kind, [group.sites[at] for at in sorted(kind)], group.shape)


def repeated(
    models: list[Model], generated: list[Model], writes_a_query: Iterable[str], origins: Origins
) -> list[Group]:
    """What stands in two places. A query counts in the models covenant writes as well, and twice
    in one model too; a rule only where someone wrote it, in two models."""
    named = frozenset(writes_a_query)
    queries = _grouped("repeated_query", [*models, *generated], lambda m: _queries(m, named))
    rules = [*_grouped("repeated_rule", models, _rules), *_together(models)]
    found = [each for group in queries if _is_twice(group) for each in _apart(group, origins)]
    found += [each for group in rules if _is_twice(group) for each in _apart(group, origins)]
    found = list(filter(_is_twice, found))
    found.sort(key=Group.size, reverse=True)
    kept: list[Group] = []
    for group in found:
        if not any(group.inside(other) for other in kept):
            kept.append(group)
    return kept


def rule_shape(sql: str) -> str:
    """The shape of a rule as an exception names it."""
    tree = parsed(f"select {sql}")
    if "error" in tree:
        raise ValueError(f"{sql!r} is no rule: {tree['error']}")
    model = Model(Rendered("", f"select {sql}".encode(), tree, ("",), ((0, 0, 1),)))
    (part,) = tree["select_list"]
    if part.get("class") == "COMPARISON" and _is_first(part):
        return winner(model, of_type(part, _NUMBERED)[0])
    if part.get("type") in _HOLD_TOGETHER:
        shapes = dict(_conditions(model, part))
        return f"CONJUNCTION_AND({' & '.join(sorted(shapes))})"
    return model.shape(part)
