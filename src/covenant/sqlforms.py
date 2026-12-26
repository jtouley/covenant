"""The one form each thing is written in, and what finds another.

There are many ways to write the same thing in SQL. covenant keeps one of each, for its own models
and for those written by hand, so that a reader meets it once and two models can be compared. FORMS
is the only list: `covenant lint sql` reads it, and docs/sql.md shows it. A form changes here and
nowhere else, by a change that brings the measurement (docs/sql.md says how).
"""

from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import partial

from covenant.sqlread import REF
from covenant.sqltree import (
    QUERIES,
    Model,
    Node,
    arguments,
    columns,
    constant,
    ctes,
    function,
    of_type,
    walk,
)

Keys = Mapping[str, list[frozenset[str]]]  # of each model, the columns no two rows share
Finding = tuple[Node, str]


@dataclass(frozen=True)
class Form:
    """`name` is what an exception names. `rules` are sqlfluff's, where they find the others."""

    name: str
    pattern: str
    one: str
    why: str
    refused: str
    evidence: str
    rules: tuple[str, ...] = ()


FORMS = (
    Form(
        "one_row_per_key",
        "One row per key",
        "`qualify row_number() over (partition by <key> order by <when> desc, <key of the rows>) "
        "= 1`",
        "One place says which row wins, and it wins whole. The order ends with columns no two rows "
        "share, so every build picks the same row",
        "`distinct on`; `order by … limit 1`; `row_number()` compared outside `qualify`; "
        "`any_value`, `first` and `last`, which give what came first (`min` says the same of a "
        "group that holds one value); several `arg_max` over one order, which pick a row in "
        "pieces; an order that leaves ties. One column's newest value beside other aggregates is "
        "`arg_max(x, (<when>, x))`",
        "Another form that picks the same rows in less than 0.8 of the time or memory. "
        "`distinct on` took 1.4 times as long, and `arg_max` 1.2 to 1.4 times",
    ),
    Form(
        "present_or_absent",
        "A matching row is there, or is not",
        "`exists (select 1 from … where …)`, `not exists (…)`",
        "It says what it means, and an empty value on either side changes nothing",
        "`in (select …)`; `not in (select …)`, which gives no row at all once one value is empty; "
        "`left join … where … is null`; `semi join` and `anti join`",
        "`exists` over 1.5 times as slow as a join on the rows of a real build. It is 1.3 times "
        "as slow as `left join … is null`, and as fast as `in`",
    ),
    Form(
        "empty_values_compared",
        "Values that may be empty, compared",
        "`a is distinct from b`, `a is not distinct from b`",
        "Two empty values are the same, and no value stands in for them that the data may hold",
        "`coalesce` on both sides of a comparison",
        "Nothing about speed, where it takes 1.15 times as long: the other gives other rows",
    ),
    Form(
        "default",
        "A value where there is none",
        "`coalesce(a, b)`",
        "It is standard SQL, and takes any number of values",
        "`ifnull`, `nvl`, `case when a is null then b else a end`",
        "Nothing: DuckDB plans both alike",
        ("CV02", "ST02"),
    ),
    Form(
        "choice",
        "A choice between values",
        "`case when … then … else … end`",
        "A second condition is one more line and not a call in a call",
        "`if(…)`, `iff(…)`",
        "Nothing: DuckDB plans both alike",
    ),
    Form(
        "conditional_aggregate",
        "An aggregate of some of the rows",
        "`sum(x) filter (where …)`, `count(*) filter (where …)`",
        "The condition is apart from what is added up, and rows left out are not counted as empty",
        "`sum(case when … then x end)`, `sum(if(…))`, `count_if(…)`",
        "`filter` slower than the `case` on the rows of a real build. It takes 0.8 of its time",
    ),
    Form(
        "type",
        "A type",
        "`cast(x as t)`; in the first typed layer `try_cast(x as t)`, where what fails is counted, "
        "and anywhere in a `case` that ends in `else error(…)`",
        "It is standard SQL and says where it begins and ends. A cast that fails stops the build",
        "`x::t`; `try_cast` in a later layer, where a bad value would be an empty one that nobody "
        "counts",
        "Nothing: DuckDB plans both alike",
        ("CV11",),
    ),
    Form(
        "not_equal",
        "Not equal",
        "`<>`",
        "It is standard SQL",
        "`!=`",
        "Nothing: DuckDB plans both alike",
        ("CV01",),
    ),
    Form(
        "names_of_columns",
        "What rows are grouped and ordered by",
        "`group by order_id, day`",
        "A column that is added or moved changes no number, and the grain can be read",
        "`group by 1, 2`, `group by all`, `order by 1`, `order by all`",
        "Nothing: DuckDB plans both alike",
        ("AM06",),
    ),
    Form(
        "rows_below_each_other",
        "Rows of several queries, one below the other",
        "`union all by name`",
        "Columns are matched by what they are called, and no row goes missing",
        "`union all` by place; a bare `union`, which drops rows that are alike; group for that. "
        "DuckDB takes no `by name` in a recursive query, so that one matches by place",
        "Nothing about speed: the others give other rows",
    ),
    Form(
        "distinct",
        "Values that differ",
        "`select distinct` over one relation",
        "Over a join it hides that the join gives a row twice",
        "`select distinct` over a join: make the join give one row, or use `exists`",
        "Nothing: it is a question of what is right",
    ),
    Form(
        "columns_named",
        "The columns a model gives",
        "Each one named in the last `select`, or in the query it selects `*` from",
        "What a model gives is read in the model, and does not change with what it reads",
        "`select *` from another model as the last word",
        "Nothing: DuckDB plans both alike",
        ("AM04",),
    ),
    Form(
        "no_order",
        "The order of a model's rows",
        "None. Who reads a model orders what it reads",
        "A table keeps no order that a reader may rely on, and sorting costs memory",
        "`order by` at the end of a model, without a `limit`",
        "A file whose readers skip row groups by that order, with the time they save",
    ),
    Form(
        "join",
        "A join",
        "`inner join b on a.x = b.x`, `left join`, `cross join`, `asof join`",
        "Each side keeps its own column, and what is joined is written out",
        "`using (…)`, `natural join`, `right join`, a bare `join`, a comma",
        "Nothing: DuckDB plans both alike",
        ("ST07", "CV08", "AM05", "AM08"),
    ),
    Form(
        "layout",
        "How it is laid out",
        "Lower case; four spaces; a comma at the end of a line; `as` before each alias; lines of "
        "120 characters at most in SQL written by hand",
        "There is one, and `covenant lint sql --fix` writes it",
        "Any other",
        "Nothing",
        ("LT01", "LT02", "LT04", "LT05", "CP01", "CP03", "CP04", "CP05", "AL01", "AL02"),
    ),
)
_CHOICES = frozenset({"if", "iff"})
_WHATEVER = frozenset({"any_value", "first", "last", "arbitrary"})
_BY_ORDER = frozenset({"arg_max", "arg_min", "max_by", "min_by"})


def _modifiers(query: Node, kind: str) -> list[Node]:
    return [part for part in query.get("modifiers") or [] if part["type"] == kind]


# ------------------------------------------------------------------ one row per key


Path = tuple[str, ...]  # a column as it is written: its relation, if that is named, and its name


def _names(relation: Node) -> frozenset[str]:
    """What a query may call a relation."""
    held = [str(relation.get(name) or "").lower() for name in ("alias", "table_name")]
    return frozenset(name.removeprefix(REF) for name in held if name)


def _path(node: Node) -> Path:
    return tuple(map(str.lower, node.get("column_names") or []))


def _equated(join: Node) -> dict[Path, Path]:
    """Each column of the right side that has to equal one of the left, both under a relation's
    name."""
    on, right = join.get("condition") or {}, _names(join["right"])
    found: dict[Path, Path] = {}
    for part in on.get("children", []) if on.get("type") == "CONJUNCTION_AND" else [on]:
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

    def keeps(self, chosen: list[Node], key: frozenset[str]) -> bool:
        """Whether a query that selects these gives the key on, under its names."""
        plain = [part for part in chosen if not part.get("alias")]
        if not self.joined:
            return any(part["type"] == "STAR" for part in chosen) or key <= _plain(plain)
        # Of two columns with one name, the first is the one that is read.
        first = chosen[0]
        if first["type"] == "STAR" and not any(first.get(f"{how}_list") for how in _LESS):
            return str(first.get("relation_name") or "").lower() in {"", *self.names}
        others = [part for part in chosen if part.get("alias") or not self.own([part])]
        named = {str(part.get("alias") or "").lower() for part in others} | _plain(others)
        starred = any(part["type"] == "STAR" for part in others)
        return key <= self.own(plain) and not starred and not key & named


_LESS = ("exclude", "replace", "rename")


def _rows(query: Node, ctes_: Mapping[str, Node], known: Keys) -> _Rows:
    held, joined = query.get("from_table", {}), False
    same: dict[Path, Path] = {}
    while held.get("type") == "JOIN":
        right, pairs = held["right"], _equated(held)
        given = known.get(str(right.get("table_name", "")).removeprefix(REF).lower(), [])
        # A join on a whole key of its right side finds one row there at most.
        if held["join_type"] not in ("INNER", "LEFT") or not any(
            key <= {name for _, name in pairs} for key in given
        ):
            return _Rows(None)
        # A left join leaves the right side empty where it finds none, so there nothing is equal.
        same |= pairs if held["join_type"] == "INNER" else {}
        held, joined = held["left"], True
    names = _names(held)
    if held.get("type") == "SUBQUERY":
        return _Rows(held["subquery"]["node"], names, joined, same)
    if held.get("type") == "BASE_TABLE":
        return _Rows(ctes_.get(held["table_name"].lower(), held), names, joined, same)
    return _Rows(None)


def _plain(nodes: list[Node]) -> frozenset[str]:
    return frozenset(n["column_names"][-1].lower() for n in nodes if n["type"] == "COLUMN_REF")


def _keys(query: Node | None, ctes_: Mapping[str, Node], known: Keys) -> list[frozenset[str]]:
    """Column sets no two rows of a query share, or none where nothing says so."""
    if query is None or query["type"] not in ("SELECT_NODE", "BASE_TABLE"):
        return []
    if query["type"] == "BASE_TABLE":
        return known.get(query["table_name"].removeprefix(REF).lower(), [])
    if grouped := query.get("group_expressions"):
        named = _plain(grouped)
        return [named] if len(named) == len(grouped) else []
    rows = _rows(query, ctes_, known)
    below = _keys(rows.relation, ctes_, known)
    return [key for key in below if rows.keeps(query["select_list"], key)]


def _leaves_ties(window: Node, query: Node, ctes_: Mapping[str, Node], known: Keys) -> str | None:
    orders = [order["expression"] for order in window.get("orders") or []]
    decided = [*(window.get("partitions") or []), *orders]
    rows = _rows(query, ctes_, known)
    keys = _keys(rows.relation, ctes_, known)
    if any(key <= rows.own(decided) for key in keys):
        return None
    bare = {path[0] for path in map(_path, decided) if len(path) == 1} if rows.joined else set()
    # A bare name behind a join may be either side's, so it proves nothing and refutes nothing.
    if keys and not any(key <= rows.own(decided) | bare for key in keys):
        needs = " or ".join(sorted(", ".join(sorted(key)) for key in keys))
        return f"its order leaves ties: end it with what no two rows share ({needs})"
    if len(orders) > 1:
        return None
    return "its order has one term, and nothing says that no two rows share it: end it with a key"


def _is_first(node: Node) -> bool:
    """`= 1`, `<= 1`, `< 2`."""
    sides = [constant(node.get(side) or {}) for side in ("left", "right")]
    return node.get("class") == "COMPARISON" and ("1" in sides or "2" in sides)


def _picks(model: Model, known: Keys) -> Iterator[Finding]:
    """Where a row_number is compared with 1 in `qualify`, with an order that leaves ties."""
    ctes_ = {name: body for query in model.parts for name, body in ctes(query)}
    for query in model.parts:
        if query.get("type") != "SELECT_NODE" or "qualify" not in query:
            continue
        compared = [part for part in walk(query["qualify"]) if _is_first(part)]
        for window in of_type(compared, "WINDOW_ROW_NUMBER"):
            if said := _leaves_ties(window, query, ctes_, known):
                yield window, said


def _picks_later(model: Model) -> Iterator[Finding]:
    """Where a column that is a row_number is compared with 1 by `where`."""
    windows = of_type(model.read.tree, "WINDOW_ROW_NUMBER")
    numbered = {part["alias"].lower() for part in windows if part.get("alias")}
    filters = [part["where_clause"] for part in model.parts if part.get("where_clause")]
    for part in walk(filters):
        if _is_first(part) and _plain([part["left"], part["right"]]) & numbered:
            yield part, "compare row_number() with 1 in `qualify`, in the query that gives it"


def _order(model: Model, part: Node) -> tuple[str, str]:
    """What an arg_max orders by, and which rows it looks at."""
    looked = part.get("filter")
    return model.shape(arguments(part)[1]), model.shape(looked) if looked else ""


def _by_order(model: Model) -> Iterator[Finding]:
    for query in model.parts:
        if query.get("type") != "SELECT_NODE":
            continue
        taken = [
            part
            for part in walk(query.get("select_list"))
            if function(part) in _BY_ORDER and len(arguments(part)) > 1
        ]
        orders = Counter(map(partial(_order, model), taken))
        for part in taken:
            value, by = arguments(part)[:2]
            last = arguments(by)[-1:] or [by]
            if orders[_order(model, part)] > 1:
                yield part, "several of these over one order pick a row in pieces"
            elif model.shape(last[0]) != model.shape(value):
                form = f"{function(part)}(x, (…, x))"
                yield part, f"its order may leave ties: end it with the value, {form}"


def _by_place(query: Node) -> Iterator[Finding]:
    for found in _modifiers(query, "DISTINCT_MODIFIER"):
        if found.get("distinct_on_targets"):
            yield found, "`distinct on`"
    limits = [constant(m.get("limit") or {}) for m in _modifiers(query, "LIMIT_MODIFIER")]
    if limits == ["1"] and (ordered := _modifiers(query, "ORDER_MODIFIER")):
        yield ordered[0], "`order by … limit 1`"


def one_row_per_key(model: Model, known: Keys) -> Iterator[Finding]:
    for part in model.parts:
        if part.get("type") in QUERIES:
            yield from _by_place(part)
        elif function(part) in _WHATEVER and part.get("class") == "FUNCTION":
            yield part, f"`{function(part)}` gives what came first; min() of one value is it"
    yield from _by_order(model)
    yield from _picks(model, known)
    yield from _picks_later(model)


# ------------------------------------------------------------------------ the rest


def _joined_columns(join: Node) -> tuple[set[str], set[tuple[str, ...]]]:
    """The names of the right side of a left join, and the columns it is joined on."""
    right = join["right"]
    names = {str(right.get(key, "")).lower() for key in ("alias", "table_name")} - {""}
    return names, {tuple(map(str.lower, n["column_names"])) for n in columns(join.get("condition"))}


def _anti_joins(query: Node) -> Iterator[Finding]:
    where = query.get("where_clause") or {}
    parts = where.get("children", []) if where.get("type") == "CONJUNCTION_AND" else [where]
    empty = [
        tuple(map(str.lower, part["children"][0]["column_names"]))
        for part in parts
        if part.get("type") == "OPERATOR_IS_NULL"
        and part["children"][0].get("type") == "COLUMN_REF"
    ]
    for join in of_type(query.get("from_table"), "JOIN"):
        if join.get("join_type") == "LEFT":
            names, on = _joined_columns(join)
            if any(len(c) > 1 and c[0] in names and c in on for c in empty):
                yield join, "`left join … where … is null` is `not exists (…)`"


def present_or_absent(model: Model, known: Keys) -> Iterator[Finding]:
    for part in model.parts:
        if part.get("type") == "SUBQUERY" and part.get("subquery_type") == "ANY":
            yield part, "`in (select …)` is `exists (…)`, and `not in` is `not exists (…)`"
        elif part.get("type") == "JOIN" and part.get("join_type") in ("SEMI", "ANTI"):
            yield part, f"`{part['join_type'].lower()} join` is `exists (…)` or `not exists (…)`"
        elif part.get("type") == "SELECT_NODE":
            yield from _anti_joins(part)


def empty_values_compared(model: Model, known: Keys) -> Iterator[Finding]:
    for part in model.parts:
        sides = [(part.get(side) or {}).get("type") for side in ("left", "right")]
        if part.get("class") == "COMPARISON" and sides == ["OPERATOR_COALESCE"] * 2:
            yield part, "`coalesce` on both sides is `is [not] distinct from`"


def choice(model: Model, known: Keys) -> Iterator[Finding]:
    for part in model.parts:
        if function(part) in _CHOICES:
            yield part, f"`{function(part)}(…)` is `case when … then … else … end`"


def conditional_aggregate(model: Model, known: Keys) -> Iterator[Finding]:
    for part in model.parts:
        if function(part) == "count_if":
            yield part, "`count_if(…)` is `count(*) filter (where …)`"
        elif function(part) in ("sum", "count", "avg", "min", "max") and _chooses(part):
            yield part, f"`{function(part)}(case …)` is `{function(part)}(…) filter (where …)`"


def _chooses(aggregate: Node) -> bool:
    """One condition, and nothing where it does not hold; of a sum, 0 is nothing."""
    given = arguments(aggregate)
    if not given or given[0].get("type") != "CASE_EXPR":
        return bool(given) and function(given[0]) in _CHOICES
    nothing = constant(given[0]["else_expr"]) == "0" and function(aggregate) == "sum"
    empty = given[0]["else_expr"].get("literal", {}).get("kind") == "NULL_LITERAL"
    return len(given[0]["case_checks"]) == 1 and (nothing or empty)


def _or_error(case: Node) -> bool:
    return case.get("type") == "CASE_EXPR" and function(case["else_expr"]) == "error"


def type_(model: Model, known: Keys) -> Iterator[Finding]:
    """What fails is not lost where the same `case` then stops the build."""
    said = {id(part) for case in filter(_or_error, model.parts) for part in walk(case)}
    for part in model.parts:
        if part.get("type") == "OPERATOR_CAST" and part.get("try_cast") and id(part) not in said:
            yield part, "`try_cast` belongs in the first typed layer, where what fails is counted"


def names_of_columns(model: Model, known: Keys) -> Iterator[Finding]:
    for part in model.parts:
        if part.get("aggregate_handling") == "FORCE_AGGREGATES":
            yield part, "`group by all`"
        for order in _modifiers(part, "ORDER_MODIFIER") if part.get("type") in QUERIES else []:
            if any(o["expression"]["type"] == "STAR" for o in order["orders"]):
                yield order, "`order by all`"


def rows_below_each_other(model: Model, known: Keys) -> Iterator[Finding]:
    for part in model.parts:
        if not str(part.get("setop_type")).startswith("UNION"):
            continue
        if part.get("setop_all") is False:
            yield part, "a bare `union` drops rows: `union all by name`, and group for one of each"
        elif part["setop_type"] == "UNION":
            yield part, "`union all` matches columns by place: `union all by name`"


def distinct(model: Model, known: Keys) -> Iterator[Finding]:
    for part in model.parts:
        if (
            part.get("type") == "SELECT_NODE"
            and any(
                not found.get("distinct_on_targets")
                for found in _modifiers(part, "DISTINCT_MODIFIER")
            )
            and part.get("from_table", {}).get("type") == "JOIN"
        ):
            yield part, "`select distinct` over a join"


def no_order(model: Model, known: Keys) -> Iterator[Finding]:
    query = model.read.tree
    if (order := _modifiers(query, "ORDER_MODIFIER")) and not _modifiers(query, "LIMIT_MODIFIER"):
        yield order[0], "`order by` at the end of a model"


def join(model: Model, known: Keys) -> Iterator[Finding]:
    for part in of_type(model.read.tree, "JOIN"):
        if part.get("ref_type") == "NATURAL":
            yield part, "`natural join`: name the columns, with `on`"


CHECKS: dict[str, Callable[[Model, Keys], Iterator[Finding]]] = {
    "one_row_per_key": one_row_per_key,
    "present_or_absent": present_or_absent,
    "empty_values_compared": empty_values_compared,
    "choice": choice,
    "conditional_aggregate": conditional_aggregate,
    "type": type_,
    "names_of_columns": names_of_columns,
    "rows_below_each_other": rows_below_each_other,
    "distinct": distinct,
    "no_order": no_order,
    "join": join,
}


def table() -> str:
    """FORMS as docs/sql.md shows them."""
    parts: list[str] = []
    for form in FORMS:
        found = f"sqlfluff's {', '.join(form.rules)}" if form.rules else ""
        own = "covenant's own check" if form.name in CHECKS else ""
        parts += [
            f"### {form.pattern} (`{form.name}`)\n",
            f"{form.one}\n",
            f"- Why: {form.why}.",
            f"- Refused: {form.refused}.",
            f"- What would change it: {form.evidence}.",
            f"- Found by: {' and '.join(filter(None, [own, found]))}.\n",
        ]
    return "\n".join(parts)
