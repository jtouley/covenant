"""The SQL a contract may carry: one read-only expression or SELECT over declared columns.

DuckDB's own parse of the text (json_serialize_sql) may hold only allowed node types, the tables
it is given, and functions on an allowlist, so a file, a network read, a setting or a function
this module has never heard of is refused. DuckDB then runs it on empty tables of the declared
columns, on a connection that reaches no file, so a column the contract does not declare is
refused too.

The generator runs this, so every `covenant generate`, build and test suite does.

From QuantFlux's sql_guard.py, itself ported from health-data-registry's.
"""

import json
import math
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from decimal import Decimal
from functools import cache, partial
from typing import TYPE_CHECKING, Any

import duckdb

from covenant import bands, joined, stacked, words
from covenant.column_types import holds_every
from covenant.contracts import Column, ContractError, Table, Tables, model_named, pooled
from covenant.quality import TABLE, own_checks
from covenant.settings import typed
from covenant.sqlorder import ROWS, open_orders, open_parts, open_rule
from covenant.sqltext import quote
from covenant.staging import META

if TYPE_CHECKING:
    from covenant.rules import Rules

# DuckDB's names. None reads a file, a URL, a setting, a variable or the catalog.
FUNCTIONS = frozenset(
    # aggregates and windows
    "count count_star count_if sum avg min max median mode quantile_cont "
    "quantile_disc stddev stddev_samp stddev_pop variance var_samp var_pop corr "
    "any_value arg_max arg_min first last bool_and bool_or string_agg row_number "
    "rank dense_rank percent_rank ntile lag lead first_value last_value "
    # lists and objects
    "list_has_all list_has_any list_contains list_distinct list_sort "
    "list_count list_sum list_min list_max list_avg list_unique list_filter list_transform "
    "len array_length struct_extract list_value json_extract json_extract_string "
    "json_valid json_array_length json_type unnest "
    # numbers
    "abs ceil floor round trunc sqrt exp ln log2 log10 sign greatest least coalesce "
    "nullif isnan isinf isfinite pow power "
    # text
    "lower upper trim ltrim rtrim length substring substr replace concat left right "
    "split_part strpos lpad starts_with ends_with contains regexp_matches "
    "regexp_full_match regexp_extract regexp_replace "
    # dates and times
    "year quarter month week day dayofweek isodow dayofyear date_part date_trunc "
    "date_diff date_add date_sub strftime try_strptime make_date last_day "
    "to_timestamp timezone current_date to_years to_months to_days to_hours "
    "to_minutes to_seconds "
    # operators, which DuckDB parses as functions
    "+ - * / // % || ~~ !~~ ~~* !~~*".split()
)
# In a model these would give another table from the same rows on another day, or in
# another row order. A quality rule may still ask how old the data is.
UNSTABLE = frozenset("current_date any_value first last arg_max arg_min mode".split())
_SAID = (
    ": say {measure: {%s: <column>, by: [<columns>]}}, with where: [has <column>] for the one that "
    "is not empty. covenant lint --fix contracts writes it"
)
_LAST = dict.fromkeys(("arg_max", "last"), "last") | dict.fromkeys(("arg_min", "first"), "first")
# The ways to ask whether a value is one of a few, and what leaves two values as far apart as they
# were: a key inside one of these still names its row.
EQUALS = frozenset(
    "compare_equal compare_notequal compare_distinct_from compare_not_distinct_from compare_in "
    "compare_not_in nullif list_contains contains".split()
)
AS_FAR_APART = frozenset(
    "operator_cast operator_coalesce lower upper trim ltrim rtrim concat list_value || + -".split()
)
# DuckDB reads these, written with no brackets, as columns and only then as the clock.
CLOCK = frozenset("current_date current_time current_timestamp localtime localtimestamp".split())
# A LAMBDA is what list_filter runs on each value. Its body is held to all of this too.
CLASSES = frozenset(
    "CONSTANT COLUMN_REF FUNCTION WINDOW SUBQUERY COMPARISON CONJUNCTION OPERATOR "
    "CASE CAST BETWEEN STAR TYPE LAMBDA".split()
)
TABLE_REFS = frozenset({"BASE_TABLE", "JOIN", "SUBQUERY", "EMPTY"})
NODES = frozenset({"SELECT_NODE", "SET_OPERATION_NODE"})


class ContractSqlRefused(ValueError):
    """A contract's SQL is not one read-only read of its own columns."""


def _tree(connection: duckdb.DuckDBPyConnection, sql: str) -> dict[str, Any]:
    """DuckDB's own parse of one SELECT."""
    row = connection.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()
    parsed: dict[str, Any] = json.loads(row[0]) if row else {"error": True}
    statements = parsed.get("statements") or []
    if parsed.get("error") or len(statements) != 1:
        raise ContractSqlRefused("it is not one SELECT or expression")
    node: dict[str, Any] = statements[0]["node"]
    return node


def _parts(node: dict[str, Any]) -> list[tuple[str, Any]]:
    """The parts of a WITH: the name and the query of each."""
    listed = (node.get("cte_map") or {}).get("map", [])
    return [(str(part["key"]).lower(), part["value"]) for part in listed]


def _nodes(tree: Any, tables: frozenset[str]) -> Iterator[tuple[dict[str, Any], frozenset[str]]]:
    """Each node, with the names it may read: `tables`, and the parts of a WITH where DuckDB sees
    them, which is after each one and never outside its query. Anywhere else the same name is
    DuckDB's own, such as duckdb_databases or pg_settings."""
    stack = [(tree, tables)]
    while stack:
        node, names = stack.pop()
        if isinstance(node, list):
            stack.extend((item, names) for item in node)
        elif isinstance(node, dict):
            for name, query in _parts(node):
                stack.append((query, names))
                names |= {name}
            if node.get("class") == "LAMBDA":
                node = {**node, "lhs": _lambda_names(node["lhs"])}
            yield node, names
            stack.extend((value, names) for key, value in node.items() if key != "cte_map")


def _lambda_names(names: dict[str, Any]) -> Any:
    """The names that a lambda gives its values. DuckDB writes two or more as a call of `row`."""
    held = [argument["expression"] for argument in names.get("arguments") or []]
    of_row = names.get("function_name") == "row" and not names.get("schema")
    return held if of_row and all(e.get("class") == "COLUMN_REF" for e in held) else names


def _function_refusal(node: dict[str, Any], allowed: frozenset[str]) -> str | None:
    name = str(node["function_name"]).lower()
    # DuckDB itself writes a few built-ins, such as trim, as main.trim.
    elsewhere = node.get("catalog") or node.get("schema") not in ("", "main")
    if elsewhere or name not in allowed:
        return (
            f"{name} is not on the list of allowed functions; add one that only computes under "
            "sql_functions in covenant.yaml, and a macro of the project under rules"
        )
    return None


def _refusal(node: dict[str, Any], names: frozenset[str], allowed: frozenset[str]) -> str | None:
    kind, group = str(node.get("type")), node.get("class")
    sources = [node.get("from_table")]
    if kind == "JOIN":
        sources += [node["left"], node["right"]]
    if any(s is not None and s.get("type") not in TABLE_REFS for s in sources):
        return "it reads a table function"
    if kind.endswith("_NODE") and kind not in NODES:
        return f"{kind} is not allowed"
    if group == "PARAMETER":
        return (
            "a quality rule names no setting: compare with it in the expression of a true or "
            "false column, and have the rule judge that column"
        )
    if isinstance(group, str) and group not in CLASSES:
        return f"{group} is not allowed"
    if node.get("sample") is not None:
        return "a sample is not a repeatable read"
    qualified = node.get("schema_name") or node.get("catalog_name")
    if kind == "BASE_TABLE" and (qualified or node["table_name"].lower() not in names):
        return f"it reads {node['table_name']}, not its own table"
    return _function_refusal(node, allowed) if group in ("FUNCTION", "WINDOW") else None


@cache
def _database() -> duckdb.DuckDBPyConnection:
    """One empty database that reaches nothing outside itself. Opening one is most of a check's
    time, so every check shares it, each on a cursor with temporary tables of its own."""
    database = duckdb.connect(":memory:")
    database.execute("SET enable_external_access = false")
    database.execute("SET lock_configuration = true")
    return database


def _whole(places: dict[str, Any]) -> bool:
    """Whether a value is rounded to a whole number, or to tens: a DOUBLE holds those halves."""
    text = str((places.get("literal") or {}).get("text"))
    return re.fullmatch(r"0+|-[0-9]+", text) is not None


def _is_decimal(value: dict[str, Any]) -> bool:
    kind = (value.get("type_expr") or {}).get("type_name")
    return value.get("class") == "CAST" and kind == "DECIMAL"


class _Sandbox:
    """Empty tables of declared columns, on a connection that reaches nothing else. `taken` are the
    names that are a table's wherever they stand, as `from orders` is in a rule, and `grouped` the
    columns by which the rows of an expression come in groups."""

    def __init__(
        self,
        tables: Mapping[str, Mapping[str, str]],
        allowed: frozenset[str],
        taken: frozenset[str] = frozenset(),
        grouped: Collection[str] = (),
    ) -> None:
        self.by = f" group by {', '.join(map(quote, grouped))}" if grouped else ""
        self.names, self.allowed = frozenset(name.lower() for name in tables), allowed
        self.taken = self.names | taken
        self.connection = _database().cursor()
        for name, columns in tables.items():
            listed = ", ".join(f"{quote(c)} {kind}" for c, kind in columns.items())
            self.connection.execute(f"CREATE TEMP TABLE {quote(name)} ({listed})")

    def check(self, sql: str) -> dict[str, Any]:
        tree = _tree(self.connection, sql)
        for node, names in _nodes(tree, self.names):
            if both := self.taken & {name for name, _ in _parts(node)}:
                raise ContractSqlRefused(
                    f"a part of its WITH takes the name of the table {', '.join(sorted(both))}"
                )
            if refusal := _refusal(node, names, self.allowed):
                raise ContractSqlRefused(refusal)
        return tree

    def run(self, sql: str) -> tuple[Any, ...] | None:
        """The SQL on empty tables: an undeclared column or a wrong type is refused."""
        try:
            return self.connection.execute(sql).fetchone()
        except duckdb.Error as exc:
            raise ContractSqlRefused(str(exc).splitlines()[0]) from exc

    def query(self, sql: str) -> None:
        self.check(sql)
        row = self.run(sql)
        if row is not None and len(row) == 1 and not _is_number(row[0]):
            raise ContractSqlRefused(
                f"it returns {row[0]!r} for a table with no rows, and a rule measures a number: "
                "count the rows that break it"
            )
        if row is None or len(row) != 1 or row[0] is None or not math.isfinite(row[0]):
            raise ContractSqlRefused(
                "it returns no number for a table with no rows, which would hold every build "
                "without them"
            )
        try:
            self.run(f"select ({sql}) as value")  # as dbt asks it
        except ContractSqlRefused:
            raise ContractSqlRefused(
                "it can't stand in brackets, as where it ends in a comment, which takes the rest "
                "of the line with it. Leave that out"
            ) from None

    def expression(self, text: str) -> None:
        # Alone, so it cannot close the brackets the generator writes round it; and in
        # brackets, so a comment cannot swallow what follows.
        alone = _tree(self.connection, f"select {text}")
        if len(alone.get("select_list") or []) != 1:
            raise ContractSqlRefused("it is not one expression")
        sql = f"select ({text}) from {ROWS} as src"
        for node, _ in _nodes(self.check(sql), self.names):
            _refuse_what_differs(node)
        try:
            self.run(sql)
        except ContractSqlRefused:
            if not self.by:
                raise
            self.run(sql + self.by)
        self._rounds_exactly(sql)

    def expanded(self, text: str, rules: "Rules") -> str:
        """The expression with the text of each rule it calls, once what it gives them fits."""
        for call in rules.every_call(text):
            hidden = rules.parameters(call.name)
            for given, asked in zip(call.arguments, rules.named[call.name].arguments, strict=True):
                held = self._holds(rules.expanded(given))
                if held is None:
                    raise ContractSqlRefused(
                        f"{call.name} takes a {asked}, and the type of {given} can't be told "
                        f"there; write cast({given} as {asked})"
                    )
                if held != '"NULL"' and not holds_every(held, asked):
                    raise ContractSqlRefused(f"{call.name} takes a {asked}, and {given} is {held}")
                if caught := sorted(
                    hidden & _bare_names(_tree(self.connection, f"select {given}"))
                ):
                    raise ContractSqlRefused(
                        f"{call.name} calls a value of its own {caught[0]}, so {given} would be "
                        f"read as that; write src.{caught[0]}"
                    )
        return rules.expanded(text)

    def _holds(self, text: str) -> str | None:
        """The type of a value that a rule is given."""
        sql = f"select {text} from {ROWS} as src"
        (value,) = _tree(self.connection, sql)["select_list"]
        if held := self._type(value, sql):
            return held
        if value["class"] != "CAST":
            return None
        ((nothing,),) = ([part] for part in _tree(self.connection, "select null")["select_list"])
        return self._type({**value, "child": nothing}, sql)

    def of_a_row(self, text: str) -> None:
        """An expression that gives a value for each row, so no figure of several."""
        self.expression(text)
        with_rows = f"select ({text}), src.* from {ROWS} as src"
        self._asked(with_rows, "it is a figure of several rows; roll them up in a model before")

    def condition(self, text: str) -> None:
        self.expression(text)
        where = f"select 1 from {ROWS} as src where ({text})"
        self._asked(
            where, "it asks for a figure, or for other rows; work that out in a model before"
        )

    def _asked(self, sql: str, why: str) -> None:
        try:
            self.run(sql)
        except ContractSqlRefused as exc:
            raise ContractSqlRefused(f"{why} ({exc})") from exc

    def _rounds_exactly(self, sql: str) -> None:
        """Refuse a DOUBLE rounded to decimals: it can't hold most halves, so which way one goes
        depends on DuckDB's version (macros/round.sql). So is what may be one: a value whose type
        can't be told, unless it is cast to a decimal there and then."""
        for node, _ in _nodes(_tree(self.connection, sql), self.names):
            if str(node.get("function_name", "")).lower() != "round":
                continue
            value, *places = (given["expression"] for given in node["arguments"])
            if not places or _whole(places[0]) or _is_decimal(value):
                continue
            instead = (
                "In a DOUBLE column say {property: rounded, value: 2} beside the expression, or "
                "round a decimal: round(cast(cast(... as varchar) as decimal(38, 8)), 2)"
            )
            if (kind := self._type(value, sql)) in ("DOUBLE", "FLOAT"):
                raise ContractSqlRefused(
                    "it rounds a DOUBLE, where a half goes up or down by its last bit and by "
                    f"DuckDB's version. {instead}"
                )
            if kind is None:
                raise ContractSqlRefused(
                    "it rounds a value whose type can't be told there, and which may be a DOUBLE. "
                    f"{instead}"
                )

    def _type(self, value: dict[str, Any], sql: str) -> str | None:
        """The type of one part of an expression, or None where it can't stand alone, as in what
        list_transform runs on each value."""
        tree = json.loads(self._one("SELECT json_serialize_sql(?)", sql))
        tree["statements"][0]["node"]["select_list"] = [value]
        alone = self._one("SELECT json_deserialize_sql(?::JSON)", json.dumps(tree))
        for text in (alone, alone + self.by):
            try:
                return str(self.connection.execute(text).description[0][1])
            except duckdb.Error:
                continue
        return None

    def _one(self, sql: str, given: str) -> str:
        ((found,),) = self.connection.execute(sql, [given]).fetchall()
        return str(found)


def _refuse_what_differs(node: dict[str, Any]) -> None:
    """Refuse a clock, and what takes any row of several."""
    name = str(node.get("function_name", "")).lower()
    column = [part.lower() for part in node.get("column_names") or []]
    if len(column) == 1 and column[0] in CLOCK:
        name = column[0]
    if name in UNSTABLE | CLOCK:
        instead = _SAID % _LAST[name] if name in _LAST else ""
        raise ContractSqlRefused(f"{name} can differ between two builds{instead}")


def _columns(table: Table) -> dict[str, str]:
    own = {c.name: c.type for c in table.columns}
    return own | META if table.reads_text else own


Check = Callable[["_Sandbox", str], None]
Found = list[tuple[str, str, Check]]
Said = tuple[dict[str, str], Collection[str], Found]  # over these columns, in groups by those


def _grouped(table: Table, source: Collection[str], columns: Collection[str]) -> list[str]:
    """What an expression may use beside an aggregate, of a table with a grain, for its rows come in
    groups: the columns of the grain, taken as they stand, and the figures above it. A name that is
    the source's column too is that one."""
    grain = table.custom("grain")
    if grain is None:
        return []
    of_a_group = [c.name for c in table.columns if c.name in grain and not c.custom("expression")]
    of_a_group += [c.name for c in table.columns if c.name not in grain and c.name not in source]
    return [name for name in of_a_group if name in columns]


def _expressions(table: Table, source: Table, joins: Mapping[str, str]) -> Iterator[Said]:
    """Each expression, with the columns it may read: the source's, then those this contract
    joins, renames or derives higher in its list. DuckDB looks a name up in that order too, so a new
    column with a source column's name never stands in for it."""
    theirs, known = {**_columns(source), **joins}, table.project.config.settings
    columns = theirs
    _, given = words.elements(table, source)
    for column in table.columns:
        text = typed(joined.put(table, str(column.custom("expression") or ""), quote), known)
        if text:
            found: Found = [(column.name, text, _Sandbox.expression)]
            yield columns, _grouped(table, theirs, columns), found
        if column.says or column.name in given:
            columns = {column.name: column.type} | columns
    if table.custom("filter"):
        kept = typed(joined.put(table, str(table.custom("filter")), quote), known)
        yield theirs, (), [("filter", kept, _Sandbox.expression)]


def _of_parts(table: Table, tables: Tables) -> Iterator[Said]:
    """The SQL in each part of a source of several models, with the columns of that part's model."""
    known = table.project.config.settings
    for part in stacked.parts(table, partial(model_named, tables)):
        for name, text in part.said.items():
            check = _Sandbox.condition if name == "filter" else _Sandbox.of_a_row
            yield _columns(part.source), (), [(f"{part.where}: {name}", typed(text, known), check)]


def _bare_names(tree: dict[str, Any]) -> set[str]:
    """The columns that are named without their table."""
    named = (node.get("column_names") or [] for node, _ in _nodes(tree, frozenset()))
    return {str(names[0]).lower() for names in named if len(names) == 1}


def type_of(text: str, columns: Mapping[str, str], functions: Iterable[str]) -> str:
    """The type of an expression over these columns, judged as one of a contract is."""
    allowed = FUNCTIONS | {name.lower() for name in functions}
    sandbox = _Sandbox({ROWS: columns}, allowed)
    try:
        sandbox.expression(text)
        described = sandbox.connection.execute(f"select ({text}) from {ROWS} as src").description
        return str(described[0][1])
    finally:
        sandbox.connection.close()


def takes_rules(
    text: str, columns: Mapping[str, str], functions: Iterable[str], rules: "Rules"
) -> bool:
    """Whether each rule that an expression calls takes what it is given there."""
    sandbox = _Sandbox({ROWS: columns}, FUNCTIONS | {name.lower() for name in functions})
    try:
        sandbox.expanded(text, rules)
    except ContractSqlRefused:
        return False
    finally:
        sandbox.connection.close()
    return True


def _written_out(rules: "Rules", check: Check, sandbox: _Sandbox, text: str) -> None:
    """Judge one text of a contract, with what the project's rules in it say."""
    check(sandbox, sandbox.expanded(text, rules))


def _does(node: dict[str, Any]) -> str:
    """The function a node calls, or the operator it is."""
    return str(node.get("function_name") or node.get("type")).lower()


def _asked_of(node: dict[str, Any]) -> list[dict[str, Any]]:
    """What an operator or a function is given."""
    given = [node.get("left"), node.get("right"), node.get("child"), *(node.get("children") or [])]
    given += [argument["expression"] for argument in node.get("arguments") or []]
    return [part for part in given if part]


def _as_they_stand(node: dict[str, Any]) -> tuple[set[str], int] | None:
    """The columns an operand holds and how many fixed values, if it does no more than hold them."""
    if node["class"] == "COLUMN_REF":
        return {str(node["column_names"][-1]).lower()}, 0
    if node["class"] in ("CONSTANT", "PARAMETER"):  # the second is a setting
        return set(), 1
    if _does(node) not in AS_FAR_APART:
        return None
    parts = [_as_they_stand(part) for part in _asked_of(node)]
    if None in parts:
        return None
    held = [part for part in parts if part]
    return {c for columns, _ in held for c in columns}, sum(fixed for _, fixed in held)


def _picked(node: dict[str, Any], least: int) -> set[str]:
    """The columns this node compares with fixed values, fewer than `least`."""
    if _does(node) not in EQUALS:
        return set()
    sides = [side for part in _asked_of(node) if (side := _as_they_stand(part))]
    if _does(node) == "contains" and sides and sides[0][0]:
        return set()  # a text looked for inside a column's, not a column looked for in a list
    fixed = sum(count for columns, count in sides if not columns)
    return {c for columns, _ in sides for c in columns} if 0 < fixed < least else set()


class _Origins:
    """Where the columns of a derived output come from, up through the models that contracts
    generate. `least` is how many rows a figure pools."""

    def __init__(
        self, table: Table, tables: Tables, least: int, connection: duckdb.DuckDBPyConnection
    ) -> None:
        self.least, self.connection = least, connection
        models = {**tables, **{t.model_name: t for t in tables.values()}}
        self.levels = [table]
        while level := models.get(str(self.levels[-1].source)):
            self.levels.append(level)
        if self.levels[-1].stacked is not None:
            raise ContractSqlRefused(
                f"a derived output is not followed through {self.levels[-1].id}, which has several "
                "sources: whether a figure is one row's could not be told"
            )

    def above(self, table: Table) -> Table | None:
        at = next(n for n, level in enumerate(self.levels) if level is table)
        return self.levels[at + 1] if at + 1 < len(self.levels) else None

    def of(self, table: Table, name: str) -> tuple[str, str]:
        """The table and column where a column that is only handed on was first given."""
        above, column = self.above(table), _named(table, name)
        if above and column and column.is_handed_on:
            return self.of(above, column.source_field)
        return table.id, name.lower()

    def read(self, table: Table, by: Column, name: str) -> tuple[Table, str] | None:
        """Where the expression of the column `by` finds a name: DuckDB's order, as _expressions
        gives it. Nowhere for one that no rule of the contract allows, which guard() refuses."""
        above = self.above(table)
        if above and _named(above, name):
            return above, name
        higher = {c.name.lower() for c in table.columns[: table.columns.index(by)]}
        return (table, name) if name.lower() in higher else None

    def picked(self, table: Table, name: str) -> set[tuple[str, str]]:
        """Each column that is compared with fixed values on the way to this one."""
        above, column = self.above(table), _named(table, name)
        if not above or not column or column.custom("from") or column.custom("matching"):
            return set()
        if column.is_handed_on:
            return self.picked(above, column.source_field)
        text = table.project.rules.expanded(
            words.text(column) or words.value(column, above, table) or ""
        )
        found: set[tuple[str, str]] = set()
        for node, _ in _nodes(_tree(self.connection, f"select {text}"), frozenset()):
            compared = [self.read(table, column, read) for read in _picked(node, self.least)]
            found |= {self.of(*at) for at in compared if at}
            taken = node["column_names"][-1] if node.get("class") == "COLUMN_REF" else ""
            if at := self.read(table, column, str(taken)):
                found |= self.picked(*at)
        return found

    def names_a_row(self) -> Iterator[tuple[Table, set[tuple[str, str]]]]:
        """Each key of each model above, without the columns a group already holds alike."""
        table, *above = self.levels
        grain = {self.of(table, name) for name in table.custom("grain")}
        for level in above:
            for key in [level.key, *((c,) for c in level.columns if c.unique)]:
                if left := {self.of(level, c.name) for c in key} - grain:
                    yield level, left


def _named(table: Table, name: str) -> Column | None:
    return next((c for c in table.columns if c.name.lower() == name.lower()), None)


def _pools_one(table: Table, tables: Tables) -> None:
    """Refuse a figure of a derived output that says what one row holds: it is worked out from a
    comparison of what names a row with a fixed value, as in CASE WHEN order_id = 'A1' THEN amount
    ELSE 0 END. Every other row of the group adds nothing that is not known."""
    derived, grain = table.custom("derivedOutput"), table.custom("grain")
    if not derived:
        return
    figures = {c.name: of for c in table.columns if c.name not in grain and (of := pooled(c))}
    least = int(derived["minimumRows"])
    with _database().cursor() as connection:
        origins = _Origins(table, tables, least, connection)
        names, source = list(origins.names_a_row()), origins.levels[1]
        for figure, of in figures.items():
            picked = origins.picked(source, of.rpartition(".")[2].strip('"'))
            for level, key in names:
                if key <= picked:
                    raise ContractSqlRefused(
                        f"{table.id}.{figure}: {of} is worked out by comparing "
                        f"{', '.join(sorted(name for _, name in key))}, which names one row of "
                        f"{level.id}, with fewer than {least} fixed values, so this figure of a "
                        "derived output may be that row's"
                    )


def _rule(sandbox: _Sandbox, text: str, table: Table, tables: Tables) -> None:
    if called := table.project.rules.called_in(text):
        raise ContractSqlRefused(
            f"a quality rule calls no rule of covenant.yaml, as {called}: call it in the "
            "expression of a column, and have the quality rule judge that column"
        )
    sandbox.query(text)
    if why := open_rule(text, table, tables):
        raise ContractSqlRefused(why)


def _listing(sandbox: _Sandbox, text: str, table: Table) -> None:
    """A query that selects the rows that break a rule: of each its key, and of no rows none."""
    sandbox.check(text)
    key = [column.name for column in table.key]
    if sandbox.run(text) is not None:
        raise ContractSqlRefused(
            "with listsBroken the query selects the rows that break the rule, and this gives one "
            "for a table with no rows. Select their keys, and not count(*)"
        )
    given = [column[0] for column in sandbox.connection.description or ()]
    if not key or sorted(given) != sorted(key):
        raise ContractSqlRefused(
            f"with listsBroken the query selects the primary key of {table.id}, "
            f"{', '.join(key) or 'which has none'}, and this selects {', '.join(given)}"
        )


def _is_number(value: object) -> bool:
    return value is None or (
        isinstance(value, int | float | Decimal) and not isinstance(value, bool)
    )


def _with_tables(query: str, reads: Mapping[str, str]) -> str:
    query = query.replace(TABLE, ROWS)
    for placeholder, model in reads.items():
        query = query.replace(placeholder, quote(model))
    return query


def _refused(table: Table, name: str, why: object) -> ContractSqlRefused:
    return ContractSqlRefused(
        f"{table.id}.{name}: contract SQL is one read-only expression or SELECT over declared "
        f"columns ({why})"
    )


def guard(table: Table, tables: Tables, source: Table | None) -> None:
    """Refuse a contract whose SQL does more than read declared columns.

    `source` is the table of the model a generated model is built from.
    """
    config = table.project.config
    allowed = FUNCTIONS | {name.lower() for name in config.sql_functions}
    others = {t.model_name: _columns(t) for t in tables.values()}
    others |= {ref.model: ref.columns for ref in config.references.values()}
    parts: list[tuple[dict[str, dict[str, str]], Collection[str], Found]] = [
        ({ROWS: _columns(table)}, (), [(f"{one.rule.name}: filter", kept, _Sandbox.condition)])
        for one in bands.of(table)
        if (kept := one.band.filter)
    ]
    for check in own_checks(table, tables):
        read = {ROWS: _columns(table)} | {m: others[m] for m in check.reads.values()}
        text = _with_tables(check.query, check.reads)
        judged: Found = [(check.name, text, partial(_rule, table=table, tables=tables))]
        if check.rows is not None:
            rows = _with_tables(check.rows, check.reads)
            judged.append((check.name, rows, partial(_listing, table=table)))
        parts.append((read, (), judged))
    said = _of_parts(table, tables) if table.stacked is not None else iter(())
    if source is not None:
        said = _expressions(table, source, joined.types(table, tables))
    rules = table.project.rules
    for columns, grouped, found in said:
        judged = [(name, text, partial(_written_out, rules, check)) for name, text, check in found]
        parts.append(({ROWS: columns}, grouped, judged))
    for read, grouped, found in parts:
        for name, text, check_text in found:
            sandbox = _Sandbox(read, allowed, frozenset(tables), grouped)
            try:
                check_text(sandbox, text)
            except (ContractSqlRefused, ContractError) as exc:
                raise _refused(table, name, exc) from exc
            finally:
                sandbox.connection.close()
    ties = open_parts(table, tables) if table.stacked is not None else iter(())
    ties = open_orders(table, source) if source is not None else ties
    for name, why in ties:
        raise _refused(table, name, why)
    _pools_one(table, tables)
