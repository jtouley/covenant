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
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from functools import cache, partial
from typing import Any

import duckdb

from covenant.contracts import Table, Tables
from covenant.quality import TABLE, own_checks
from covenant.sqltext import quote

META = {"_snapshot_id": "VARCHAR", "_raw_sha256": "VARCHAR", "_period": "VARCHAR"}
ROWS = "contract_rows"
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
    "lower upper trim ltrim rtrim length substring replace concat left right "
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
            yield node, names
            stack.extend((value, names) for key, value in node.items() if key != "cte_map")


def _function_refusal(node: dict[str, Any], allowed: frozenset[str]) -> str | None:
    name = str(node["function_name"]).lower()
    # DuckDB itself writes a few built-ins, such as trim, as main.trim.
    elsewhere = node.get("catalog") or node.get("schema") not in ("", "main")
    if elsewhere or name not in allowed:
        return (
            f"{name} is not on the list of allowed functions; add one that only computes under "
            "sql_functions in covenant.yaml"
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


class _Sandbox:
    """Empty tables of declared columns, on a connection that reaches nothing else. `taken` are the
    names that are a table's wherever they stand, as `from orders` is in a rule."""

    def __init__(
        self,
        tables: Mapping[str, Mapping[str, str]],
        allowed: frozenset[str],
        taken: frozenset[str] = frozenset(),
    ) -> None:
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
        if row is None or len(row) != 1 or row[0] is None or not math.isfinite(row[0]):
            raise ContractSqlRefused(
                "it returns no number for a table with no rows, which would hold every build "
                "without them"
            )

    def expression(self, text: str, grouped: Iterable[str] = ()) -> None:
        # Alone, so it cannot close the brackets the generator writes round it; and in
        # brackets, so a comment cannot swallow what follows.
        alone = _tree(self.connection, f"select {text}")
        if len(alone.get("select_list") or []) != 1:
            raise ContractSqlRefused("it is not one expression")
        sql = f"select ({text}) from {ROWS} as src"
        for node, _ in _nodes(self.check(sql), self.names):
            name = str(node.get("function_name", "")).lower()
            column = [part.lower() for part in node.get("column_names") or []]
            if len(column) == 1 and column[0] in CLOCK:
                name = column[0]
            if name in UNSTABLE | CLOCK:
                raise ContractSqlRefused(f"{name} can differ between two builds")
        try:
            self.run(sql)
        except ContractSqlRefused:
            if not grouped:
                raise
            self.run(f"{sql} group by {', '.join(map(quote, grouped))}")


def _columns(table: Table) -> dict[str, str]:
    own = {c.name: c.type for c in table.columns}
    return own | META if table.reads_text else own


Found = list[tuple[str, str, Callable[["_Sandbox", str], None]]]


def _grouped(table: Table, columns: Collection[str]) -> Callable[[_Sandbox, str], None]:
    """Of a table with a grain, an expression may use a column of the grain beside an aggregate, for
    its rows come in groups. Those are the columns taken as they stand."""
    grain = table.custom("grain") or []
    taken = [c.name for c in table.columns if c.name in grain and not c.custom("expression")]
    return partial(_Sandbox.expression, grouped=[name for name in taken if name in columns])


def _expressions(table: Table, source: Table) -> Iterator[tuple[dict[str, str], Found]]:
    """Each expression, with the columns it may read: the source's, then those this contract
    joins or derives higher in its list. DuckDB looks a name up in that order too, so a new
    column with a source column's name never stands in for it."""
    columns = _columns(source)
    for column in table.columns:
        text = column.custom("expression")
        if text:
            yield columns, [(column.name, text, _grouped(table, columns))]
        if text or column.custom("from"):
            columns = {column.name: column.type} | columns
    if table.custom("filter"):
        yield _columns(source), [("filter", table.custom("filter"), _Sandbox.expression)]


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
    parts: list[tuple[dict[str, dict[str, str]], Found]] = []
    for check in own_checks(table, tables):
        read = {ROWS: _columns(table)} | {m: others[m] for m in check.reads.values()}
        text = _with_tables(check.query, check.reads)
        parts.append((read, [(check.name, text, _Sandbox.query)]))
    if source is not None:
        parts += [({ROWS: columns}, found) for columns, found in _expressions(table, source)]
    for read, found in parts:
        for name, text, check_text in found:
            sandbox = _Sandbox(read, allowed, frozenset(tables))
            try:
                check_text(sandbox, text)
            except ContractSqlRefused as exc:
                raise _refused(table, name, exc) from exc
            finally:
                sandbox.connection.close()
