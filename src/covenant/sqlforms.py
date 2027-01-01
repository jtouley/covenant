"""The one form each thing is written in, and what finds another.

There are many ways to write the same thing in SQL. covenant keeps one of each, for its own models
and for those written by hand, so that a reader meets it once and two models can be compared. FORMS
is the only list: `covenant lint sql` reads it, and docs/sql.md shows it. A form changes here and
nowhere else, by a change that brings the measurement (docs/sql.md says how).
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass

from covenant.sqlties import Finding, Keys, Ties, modifiers
from covenant.sqltree import (
    QUERIES,
    Model,
    Node,
    arguments,
    columns,
    constant,
    function,
    of_type,
    walk,
)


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
        "`distinct on`; `order by … limit 1`; a sample; `row_number()` compared outside "
        "`qualify`; `rank()` or `dense_rank()` in its place, which keep every row that ties; "
        "`any_value`, and `first` or `last` without an order, which give what came first (`min` "
        "says the same of a group that holds one value), and `mode`, which does so among the most "
        "frequent; several `arg_max` or `last` over one order, which pick a row in pieces; an "
        "[order that leaves ties](#an-order-that-leaves-ties). One column's newest value beside "
        "other aggregates is `last(x order by <when>, x)`, or `last(x order by <when>, <key>)` "
        "where a contract says the key. It gives what that row holds, empty or not. `arg_max` "
        "passes over the rows where `x` is empty: `filter (where x is not null)` says so",
        "Another form that picks the same rows in less than 0.8 of the time or memory. "
        "`distinct on` took 1.4 times as long, and `arg_max` 1.2 to 1.4 times. For one column "
        "`arg_max_null(x, (<when>, x))` took 1.3 to 1.7 times as long as `last`, which DuckDB "
        "works out by the same function over a shorter key",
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
        "`sum(case when … then x end)`, `sum(if(…, x, null))`, `count_if(…)`; `sum(case when … "
        "then x else 0 end)`, which is `coalesce(sum(x) filter (where …), 0)`, as a sum of no row "
        "is empty. "
        "`avg(case when … then x else 0 end)` is another figure, since each 0 counts, and may stay",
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
_FIGURES = frozenset({"sum", "count", "avg", "min", "max"})


def one_row_per_key(model: Model, known: Keys) -> Iterator[Finding]:
    yield from Ties(model, known).findings()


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
        elif function(part) in _FIGURES and (instead := _filtered(part)):
            yield part, instead


def _filtered(aggregate: Node) -> str | None:
    """What says an aggregate of one condition that takes nothing where it does not hold. 0 is
    something: it counts in an average, and keeps a sum of no row from being empty."""
    (given, *_), name = arguments(aggregate) or [{}], function(aggregate)
    if function(given) in _CHOICES:
        word, conditions, otherwise = function(given), 1, arguments(given)[2:]
    elif given.get("type") == "CASE_EXPR":
        word, conditions = "case", len(given["case_checks"])
        otherwise = [given["else_expr"]]
    else:
        return None
    ways = f"`{name}({word} …)`" if word == "case" else f"`{name}({word}(…))`"
    if conditions > 1:
        return None
    if all(part.get("literal", {}).get("kind") == "NULL_LITERAL" for part in otherwise):
        return f"{ways} is `{name}(…) filter (where …)`"
    if name == "sum" and constant(otherwise[0]) == "0":
        return f"{ways} with 0 for the others is `coalesce(sum(…) filter (where …), 0)`"
    return None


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
        for order in modifiers(part, "ORDER_MODIFIER") if part.get("type") in QUERIES else []:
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
                for found in modifiers(part, "DISTINCT_MODIFIER")
            )
            and part.get("from_table", {}).get("type") == "JOIN"
        ):
            yield part, "`select distinct` over a join"


def no_order(model: Model, known: Keys) -> Iterator[Finding]:
    query = model.read.tree
    if (order := modifiers(query, "ORDER_MODIFIER")) and not modifiers(query, "LIMIT_MODIFIER"):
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
