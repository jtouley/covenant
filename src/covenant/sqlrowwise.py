"""Whether SQL works each row out from its own row of input, as a table that keeps rows needs.

A build that keeps rows hands a model only those it has to work out (incremental.py). A window or an
aggregate over several keys would see those alone, and so give another figure than a build in full.
"""

from collections.abc import Collection, Iterator
from functools import cache

from covenant.sqlread import MACRO, parsed, query_of
from covenant.sqltree import QUERIES, Node, arguments, ctes, function, of_type, walk

# What gives rows and reads nothing but what it is given.
_FROM_ITSELF = frozenset(
    "unnest generate_series range generate_subscripts json_each json_tree repeat repeat_row".split()
)


@cache
def _aggregates() -> frozenset[str]:
    """What DuckDB counts as one, by its own list."""
    asked = "select distinct function_name from duckdb_functions() where function_type = "
    return frozenset(str(name).lower() for (name,) in query_of(f"{asked}'aggregate'"))


def _over_rows(part: Node) -> str:
    """What a part that looks at several rows is, or nothing."""
    if part.get("class") == "WINDOW":
        return f"the window {function(part) or str(part['type']).removeprefix('WINDOW_').lower()}()"
    name = function(part)
    if part.get("class") == "FUNCTION" and name in _aggregates():
        return "the aggregate " + ("count(*)" if name == "count_star" else f"{name}()")
    return ""


def several_rows(expression: str) -> str:
    """The first window or aggregate of an expression, wherever in it that stands."""
    return next(filter(None, map(_over_rows, walk(parsed(f"select {expression}")))), "")


# ------------------------------------------------------------------ a whole query


def relations(tree: Node) -> Iterator[str]:
    """The name of each relation that a query reads, but for its own CTEs, lists and macros: a
    model's behind REF, a file's as it stands, and a function's with brackets."""
    own = {name for part in walk(tree) for name, _ in ctes(part)}
    for part in of_type(tree, "BASE_TABLE", "TABLE_FUNCTION"):
        if part["type"] == "TABLE_FUNCTION":
            name = function(part["function"])
            if name not in _FROM_ITSELF and not name.startswith(MACRO):
                yield f"{name}()"
        elif schema := part.get("schema_name"):
            yield f"{schema}.{part['table_name']}"
        elif part["table_name"].lower() not in own:
            yield str(part["table_name"])


def asks_the_day(tree: Node) -> bool:
    """Whether it asks how old a day is, which is another number tomorrow."""
    return any(function(part) == "age" and len(arguments(part)) == 1 for part in walk(tree))


def _own(query: Node) -> Iterator[Node]:
    """What a query itself works out, without the queries inside it."""
    left = [query.get(key) for key in ("select_list", "having", "qualify", "modifiers")]
    while left:
        part = left.pop(0)
        if isinstance(part, list):
            left += part
        elif isinstance(part, dict) and part.get("type") not in QUERIES:
            yield part
            left += part.values()


def _names(parts: Collection[Node]) -> set[str]:
    return {p["column_names"][-1].lower() for p in parts if p.get("type") == "COLUMN_REF"}


def _held_to(query: Node) -> set[str]:
    """The columns that `where` holds to one value, as a query about one row of another does."""
    where = query.get("where_clause") or {}
    parts = where["children"] if where.get("type") == "CONJUNCTION_AND" else [where]
    same = ("COMPARE_EQUAL", "COMPARE_NOT_DISTINCT_FROM")
    return {
        name
        for part in parts
        if part.get("type") in same
        for name in _names([part["left"], part["right"]])
    }


def _is_of_one_key(query: Node, key: set[str]) -> bool:
    """Whether all rows that a query puts together are of one key."""
    if key <= _held_to(query) or not of_type(query.get("from_table"), "BASE_TABLE"):
        return True  # without a table it reads a list of the row it stands in
    grouped = query.get("group_expressions") or []
    if query.get("aggregate_handling") == "FORCE_AGGREGATES":  # group by all
        grouped = query["select_list"]
    return key <= _names(grouped) and len(query.get("group_sets") or []) < 2


def over_several_keys(tree: Node, own_key: Collection[str]) -> Iterator[str]:
    """What a query works out over the rows of more than one key, or takes some of them by."""
    key = {name.lower() for name in own_key}
    for query in of_type(tree, "SELECT_NODE"):
        looked = [(part, said) for part in _own(query) if (said := _over_rows(part))]
        windows = [(part, said) for part, said in looked if part["class"] == "WINDOW"]
        yield from (
            said for part, said in windows if not key <= _names(part.get("partitions") or [])
        )
        if not _is_of_one_key(query, key):
            yield from (said for part, said in looked if part["class"] != "WINDOW")
            yield from _of_the_whole(query, key)
    if any(part.get("sample") for part in walk(tree)):
        yield "a sample"


def _of_the_whole(query: Node, key: set[str]) -> Iterator[str]:
    if query.get("group_expressions"):
        yield "a `group by`"
    for part in query.get("modifiers") or []:
        if part["type"] == "LIMIT_MODIFIER" or part["type"] == "LIMIT_PERCENT_MODIFIER":
            yield "a `limit`"
        if (on := part.get("distinct_on_targets")) and not key <= _names(on):
            yield "a `distinct on`"
