"""DuckDB `json_serialize_sql` compatibility canary for `guard.py` and `sqltree.py`.

DuckDB's JSON SQL serialization is not a stable public API. This suite pins every node class,
table reference, query node, allowlisted function, operator and tree field that covenant's SQL
guard and AST walker read, so a DuckDB upgrade candidate lights up the exact assumption that
changed.
"""

from typing import Any

import duckdb
import pytest

from covenant import column_types, guard, sqlread, sqltree

COLUMNS = {
    "n": "DOUBLE",
    "m": "DOUBLE",
    "i": "INTEGER",
    "b": "BOOLEAN",
    "s": "VARCHAR",
    "d": "DATE",
    "ts": "TIMESTAMP",
    "tz": "TIMESTAMPTZ",
    "xs": "INTEGER[]",
    "obj": "STRUCT(k INTEGER)",
    "js": "VARCHAR",
}

CLASS_EXAMPLES: dict[str, str] = {
    "BETWEEN": "select i between 1 and 2 from t",
    "CASE": "select case when b then 1 else 0 end from t",
    "CAST": "select cast(i as bigint) from t",
    "COLUMN_REF": "select i from t",
    "COMPARISON": "select i = 1 from t",
    "CONJUNCTION": "select b and i = 1 from t",
    "CONSTANT": "select 1 from t",
    "FUNCTION": "select abs(i) from t",
    "LAMBDA": "select list_filter(xs, lambda x: x > 0) from t",
    "OPERATOR": "select i is null from t",
    "STAR": "select * from t",
    "SUBQUERY": "select (select count(*) from t) from t",
    "TYPE": "select cast(i as decimal(10, 2)) from t",
    "WINDOW": "select row_number() over (order by i) from t",
}

TABLE_REF_EXAMPLES: dict[str, str] = {
    "BASE_TABLE": "select i from t",
    "EMPTY": "select 1",
    "JOIN": "select a.i from t as a join t as b on a.i = b.i",
    "SUBQUERY": "select sub.i from (select i from t) as sub",
}

NODE_EXAMPLES: dict[str, str] = {
    "SELECT_NODE": "select i from t",
    "SET_OPERATION_NODE": "select i from t union all select i from t",
}

FUNCTION_EXAMPLES: dict[str, str] = {
    # aggregates and windows
    "count": "select count(i) from t",
    "count_star": "select count(*) from t",
    "count_if": "select count_if(b) from t",
    "sum": "select sum(n) from t",
    "avg": "select avg(n) from t",
    "min": "select min(n) from t",
    "max": "select max(n) from t",
    "median": "select median(n) from t",
    "mode": "select mode(i) from t",
    "quantile_cont": "select quantile_cont(n, 0.5) from t",
    "quantile_disc": "select quantile_disc(n, 0.5) from t",
    "stddev": "select stddev(n) from t",
    "stddev_samp": "select stddev_samp(n) from t",
    "stddev_pop": "select stddev_pop(n) from t",
    "variance": "select variance(n) from t",
    "var_samp": "select var_samp(n) from t",
    "var_pop": "select var_pop(n) from t",
    "corr": "select corr(n, m) from t",
    "any_value": "select any_value(i) from t",
    "arg_max": "select arg_max(s, i) from t",
    "arg_min": "select arg_min(s, i) from t",
    "first": "select first(i) from t",
    "last": "select last(i) from t",
    "bool_and": "select bool_and(b) from t",
    "bool_or": "select bool_or(b) from t",
    "string_agg": "select string_agg(s, ',' order by i) from t",
    "row_number": "select row_number() over (order by i) from t",
    "rank": "select rank() over (order by i) from t",
    "dense_rank": "select dense_rank() over (order by i) from t",
    "percent_rank": "select percent_rank() over (order by i) from t",
    "ntile": "select ntile(2) over (order by i) from t",
    "lag": "select lag(i) over (order by i) from t",
    "lead": "select lead(i) over (order by i) from t",
    "first_value": "select first_value(i) over (order by i) from t",
    "last_value": "select last_value(i) over (order by i) from t",
    # lists and objects
    "list_has_all": "select list_has_all(xs, [1]) from t",
    "list_has_any": "select list_has_any(xs, [1]) from t",
    "list_contains": "select list_contains(xs, 1) from t",
    "list_distinct": "select list_distinct(xs) from t",
    "list_sort": "select list_sort(xs) from t",
    "list_count": "select list_count(xs) from t",
    "list_sum": "select list_sum(xs) from t",
    "list_min": "select list_min(xs) from t",
    "list_max": "select list_max(xs) from t",
    "list_avg": "select list_avg(xs) from t",
    "list_unique": "select list_unique(xs) from t",
    "list_filter": "select list_filter(xs, lambda x: x > 0) from t",
    "list_transform": "select list_transform(xs, lambda x: x + 1) from t",
    "len": "select len(xs) from t",
    "array_length": "select array_length(xs) from t",
    "struct_extract": "select struct_extract(obj, 'k') from t",
    "list_value": "select [1, 2] from t",
    "json_extract": "select json_extract(js, '$.a') from t",
    "json_extract_string": "select json_extract_string(js, '$.a') from t",
    "json_valid": "select json_valid(js) from t",
    "json_array_length": "select json_array_length(js) from t",
    "json_type": "select json_type(js) from t",
    "unnest": "select unnest(xs) from t",
    # numbers
    "abs": "select abs(n) from t",
    "ceil": "select ceil(n) from t",
    "floor": "select floor(n) from t",
    "round": "select round(n, 0) from t",
    "trunc": "select trunc(n) from t",
    "sqrt": "select sqrt(n) from t",
    "exp": "select exp(n) from t",
    "ln": "select ln(n) from t",
    "log2": "select log2(n) from t",
    "log10": "select log10(n) from t",
    "sign": "select sign(n) from t",
    "greatest": "select greatest(n, m) from t",
    "least": "select least(n, m) from t",
    "coalesce": "select coalesce(i, 0) from t",
    "nullif": "select nullif(i, 0) from t",
    "isnan": "select isnan(n) from t",
    "isinf": "select isinf(n) from t",
    "isfinite": "select isfinite(n) from t",
    "pow": "select pow(n, 2) from t",
    "power": "select power(n, 2) from t",
    # text
    "lower": "select lower(s) from t",
    "upper": "select upper(s) from t",
    "trim": "select trim(s) from t",
    "ltrim": "select ltrim(s) from t",
    "rtrim": "select rtrim(s) from t",
    "length": "select length(s) from t",
    "substring": "select substring(s, 1, 2) from t",
    "substr": "select substr(s, 1, 2) from t",
    "replace": "select replace(s, 'a', 'b') from t",
    "concat": "select concat(s, 'x') from t",
    "left": "select left(s, 1) from t",
    "right": "select right(s, 1) from t",
    "split_part": "select split_part(s, ',', 1) from t",
    "strpos": "select strpos(s, 'a') from t",
    "lpad": "select lpad(s, 4, '0') from t",
    "starts_with": "select starts_with(s, 'a') from t",
    "ends_with": "select ends_with(s, 'a') from t",
    "contains": "select contains(s, 'a') from t",
    "regexp_matches": "select regexp_matches(s, '^a') from t",
    "regexp_full_match": "select regexp_full_match(s, '^a$') from t",
    "regexp_extract": "select regexp_extract(s, '(a)', 1) from t",
    "regexp_replace": "select regexp_replace(s, 'a', 'b') from t",
    # dates and times
    "year": "select year(d) from t",
    "quarter": "select quarter(d) from t",
    "month": "select month(d) from t",
    "week": "select week(d) from t",
    "day": "select day(d) from t",
    "dayofweek": "select dayofweek(d) from t",
    "isodow": "select isodow(d) from t",
    "dayofyear": "select dayofyear(d) from t",
    "date_part": "select date_part('year', d) from t",
    "date_trunc": "select date_trunc('month', d) from t",
    "date_diff": "select date_diff('day', d, d) from t",
    "date_add": "select date_add(d, interval 1 day) from t",
    "date_sub": "select date_sub('day', d, d) from t",
    "strftime": "select strftime(d, '%Y-%m-%d') from t",
    "try_strptime": "select try_strptime(s, '%Y-%m-%d') from t",
    "make_date": "select make_date(2026, 1, 1) from t",
    "last_day": "select last_day(d) from t",
    "to_timestamp": "select to_timestamp(n) from t",
    "timezone": "select timezone('UTC', tz) from t",
    "current_date": "select current_date() from t",
    "to_years": "select to_years(i) from t",
    "to_months": "select to_months(i) from t",
    "to_days": "select to_days(i) from t",
    "to_hours": "select to_hours(i) from t",
    "to_minutes": "select to_minutes(i) from t",
    "to_seconds": "select to_seconds(i) from t",
    # operators, which DuckDB parses as functions
    "+": "select i + 1 from t",
    "-": "select i - 1 from t",
    "*": "select i * 2 from t",
    "/": "select n / 2 from t",
    "//": "select i // 2 from t",
    "%": "select i % 2 from t",
    "||": "select s || 'x' from t",
    "~~": "select s like 'a%' from t",
    "!~~": "select s not like 'a%' from t",
    "~~*": "select s ilike 'a%' from t",
    "!~~*": "select s not ilike 'a%' from t",
}

EQUALS_EXAMPLES: dict[str, str] = {
    "compare_equal": "select i = 1 from t",
    "compare_notequal": "select i <> 1 from t",
    "compare_distinct_from": "select i is distinct from 1 from t",
    "compare_not_distinct_from": "select i is not distinct from 1 from t",
    "compare_in": "select i in (1, 2) from t",
    "compare_not_in": "select i not in (1, 2) from t",
    "nullif": "select nullif(i, 1) from t",
    "list_contains": "select list_contains([1, 2], i) from t",
    "contains": "select contains([1, 2], i) from t",
}

AS_FAR_APART_EXAMPLES: dict[str, str] = {
    "operator_cast": "select cast(i as bigint) from t",
    "operator_coalesce": "select coalesce(i, 0) from t",
    "lower": "select lower(s) from t",
    "upper": "select upper(s) from t",
    "trim": "select trim(s) from t",
    "ltrim": "select ltrim(s) from t",
    "rtrim": "select rtrim(s) from t",
    "concat": "select concat(s, 'x') from t",
    "list_value": "select [i] from t",
    "||": "select s || 'x' from t",
    "+": "select i + 1 from t",
    "-": "select i - 1 from t",
}

CLOCK_EXAMPLES: dict[str, str] = {
    "current_date": "select current_date from t",
    "current_time": "select current_time from t",
    "current_timestamp": "select current_timestamp from t",
    "localtime": "select localtime from t",
    "localtimestamp": "select localtimestamp from t",
}


def _sandbox() -> guard._Sandbox:
    return guard._Sandbox({"t": COLUMNS}, guard.FUNCTIONS)


def _checked_tree(sql: str) -> dict[str, Any]:
    sandbox = _sandbox()
    try:
        tree = sandbox.check(sql)
        sandbox.run(sql)
        return tree
    finally:
        sandbox.connection.close()


def _walk_nodes(tree: dict[str, Any]) -> list[dict[str, Any]]:
    return [node for node, _ in guard._nodes(tree, frozenset({"t"}))]


def test_canary_tables_cover_every_guard_allowlist() -> None:
    assert CLASS_EXAMPLES.keys() == guard.CLASSES
    assert TABLE_REF_EXAMPLES.keys() == guard.TABLE_REFS
    assert NODE_EXAMPLES.keys() == guard.NODES
    assert FUNCTION_EXAMPLES.keys() == guard.FUNCTIONS
    assert EQUALS_EXAMPLES.keys() == guard.EQUALS
    assert AS_FAR_APART_EXAMPLES.keys() == guard.AS_FAR_APART
    assert CLOCK_EXAMPLES.keys() == guard.CLOCK


@pytest.mark.parametrize(("kind", "sql"), sorted(CLASS_EXAMPLES.items()))
def test_guard_class_serialization_contract(kind: str, sql: str) -> None:
    seen = {node.get("class") for node in _walk_nodes(_checked_tree(sql))}
    assert kind in seen, f"DuckDB {duckdb.__version__} no longer emits class {kind!r} for {sql!r}"


@pytest.mark.parametrize(("kind", "sql"), sorted(TABLE_REF_EXAMPLES.items()))
def test_guard_table_ref_serialization_contract(kind: str, sql: str) -> None:
    refs = [
        part["type"]
        for node in _walk_nodes(_checked_tree(sql))
        for key in ("from_table", "left", "right")
        if isinstance(part := node.get(key), dict) and "type" in part
    ]
    assert kind in refs, f"DuckDB {duckdb.__version__} no longer emits table ref {kind!r}"


@pytest.mark.parametrize(("kind", "sql"), sorted(NODE_EXAMPLES.items()))
def test_guard_node_serialization_contract(kind: str, sql: str) -> None:
    seen = {node.get("type") for node in _walk_nodes(_checked_tree(sql))}
    assert kind in seen, f"DuckDB {duckdb.__version__} no longer emits node {kind!r}"


@pytest.mark.parametrize(("name", "sql"), sorted(FUNCTION_EXAMPLES.items()))
def test_guard_function_serialization_contract(name: str, sql: str) -> None:
    nodes = _walk_nodes(_checked_tree(sql))
    if name == "coalesce":
        assert any(node.get("type") == "OPERATOR_COALESCE" for node in nodes)
        return
    matched = [
        node
        for node in nodes
        if node.get("class") in ("FUNCTION", "WINDOW")
        and str(node.get("function_name", "")).lower() == name
    ]
    assert matched, f"DuckDB {duckdb.__version__} no longer emits function {name!r} for {sql!r}"
    assert all(not node.get("catalog") and node.get("schema") in ("", "main") for node in matched)


@pytest.mark.parametrize(("name", "sql"), sorted(EQUALS_EXAMPLES.items()))
def test_guard_equals_serialization_contract(name: str, sql: str) -> None:
    expected = {"compare_not_in", "compare_in"} if name == "compare_not_in" else {name}
    matched = [node for node in _walk_nodes(_checked_tree(sql)) if guard._does(node) in expected]
    assert matched, f"DuckDB {duckdb.__version__} no longer emits {name!r} for {sql!r}"
    assert any(guard._picked(node, least=5) == {"i"} for node in matched)


@pytest.mark.parametrize(("name", "sql"), sorted(AS_FAR_APART_EXAMPLES.items()))
def test_guard_as_far_apart_serialization_contract(name: str, sql: str) -> None:
    expr = _checked_tree(sql)["select_list"][0]
    assert guard._does(expr) == name
    held = guard._as_they_stand(expr)
    assert held is not None and held[0] in ({"i"}, {"s"})


@pytest.mark.parametrize(("name", "sql"), sorted(CLOCK_EXAMPLES.items()))
def test_guard_clock_serialization_contract(name: str, sql: str) -> None:
    sandbox = _sandbox()
    try:
        tree = guard._tree(sandbox.connection, sql)
    finally:
        sandbox.connection.close()
    nodes = _walk_nodes(tree)
    assert any(
        [part.lower() for part in node.get("column_names") or []] == [name] for node in nodes
    )
    with pytest.raises(guard.ContractSqlRefused, match=name):
        for node in nodes:
            guard._refuse_what_differs(node)


def test_guard_and_sqltree_ast_shape_contracts() -> None:
    """Internal JSON keys read by guard.py and sqltree.py still match DuckDB's serializer."""
    sandbox = _sandbox()
    try:
        # CTE map structure: cte_map.map[].{key, value.query_node}
        cte = sandbox.check("with c as (select i from t) select i from c")
        assert [name for name, _ in guard._parts(cte)] == ["c"]
        assert [name for name, _ in sqltree.ctes(cte)] == ["c"]

        # Multi-argument LAMBDA binds parameters via function_name == "row"
        lam = sandbox.check("select list_filter(xs, lambda x, idx: x > idx) from t")
        (lam_node,) = [n for n in _walk_nodes(lam) if n.get("class") == "LAMBDA"]
        assert len(lam_node["lhs"]) == 2
        assert all(arg.get("class") == "COLUMN_REF" for arg in lam_node["lhs"])

        # CAST decimal detection and literal.text for whole rounding places
        dec = sandbox.check("select round(cast(n as decimal(10, 2)), -1) from t")
        (round_node,) = [
            n for n in _walk_nodes(dec) if str(n.get("function_name", "")).lower() == "round"
        ]
        value, places = (arg["expression"] for arg in round_node["arguments"])
        assert value.get("type") == "OPERATOR_CAST" and guard._is_decimal(value)
        assert guard._whole(places)

        # json_deserialize_sql round-trip used by _Sandbox._type
        assert sandbox._type(dec["select_list"][0], "select n from t") == "DECIMAL(10,0)"

        # Refused AST shapes: PARAMETER, sample, RECURSIVE_CTE_NODE, TABLE_FUNCTION, qualified
        for sql, expected in (
            ("select i from t where i = $1", "no setting"),
            ("select i from t using sample 1", "sample"),
            (
                "with recursive r as (select 1 as x union all select x + 1 from r where x < 2) "
                "select x from r",
                "RECURSIVE_CTE_NODE",
            ),
            ("select * from read_csv('/no/such/file.csv')", "table function"),
            ("select i from main.t", "not its own table"),
        ):
            with pytest.raises(guard.ContractSqlRefused, match=expected):
                sandbox.check(sql)

        # column_types._is_all_of relies on CAST + query_location_length
        assert column_types._is_all_of(sandbox.connection, "CAST(NULL AS DECIMAL(10, 2))")
        assert not column_types._is_all_of(sandbox.connection, "CAST(NULL AS INTEGER) + 1")
    finally:
        sandbox.connection.close()

    # sqltree expectations on sqlread.parsed()
    sql = (
        "select null, 42, cast(1 as integer), "
        "list_filter(xs, lambda x, idx: x > idx) from t "
        "where i between 1 and 10 group by i, xs order by i"
    )
    parsed = sqlread.parsed(sql)
    constants = [sqltree.constant(n) for n in sqltree.of_type(parsed, "VALUE_CONSTANT")]
    assert constants == [None, "42", "1", "1", "10"]
    assert sqltree.of_type(parsed, "COMPARE_BETWEEN")
    assert sqltree.of_type(parsed, "ORDER_DEFAULT")
    assert parsed.get("group_expressions") and parsed.get("group_sets")
    assert sqltree.span(parsed)[1] > 0
    model = sqltree.Model(sqlread.Rendered("t", sql.encode(), parsed, ("t.sql",), ((0, 0, 1),)))
    assert model.shape(parsed)
