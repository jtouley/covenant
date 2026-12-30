"""Contract SQL is one read-only read of declared columns. Cases from QuantFlux's tests."""

import re

import pytest
from conftest import columns, custom
from models import ROWS, built, expressed, run, table

from covenant.guard import ContractSqlRefused

RAW, MART = "contracts/orders.odcs.yaml", "contracts/models/fct_daily_sales.odcs.yaml"


def with_query(shop, query):
    rule = {"name": "r", "type": "sql", "query": query, "mustBe": 0}
    return shop.edit(RAW, lambda d: d["schema"][0].update(quality=[rule]))


@pytest.mark.parametrize(
    "query",
    [
        "select count(*) from {object} where amount < 0",
        "with f as (select _period, count(*) as n from {object} group by 1) "
        "select count(*) from f where n < (select median(n) from f)",
        "select count(*) from {object} as o where not exists "
        "(select 1 from int_orders as i where i.order_id = o.order_id)",
        "with a as (select amount from {object}), b as (select * from a where amount < 0) "
        "select count(*) from b where amount < (with c as (select * from a) select avg(amount) "
        "from c) or exists (select 1 from A)",
        "select count(*) from {object} where list_sum([amount, 1]) > 100 "
        "or len(list_filter([status], lambda s: regexp_matches(s, '[0-9]{1,2}'))) > 0",
        "select count(*) from {object} where len(list_filter([amount], lambda a, i: a > i)) > 9",
    ],
)
def test_a_read_of_declared_columns_passes(shop, query) -> None:
    with_query(shop, query).generate()


@pytest.mark.parametrize(
    ("query", "said"),
    [
        ("select count(*) from {object}, read_csv('/etc/passwd')", "table function"),
        ("select count(*) from {object} join read_text('/x') t on true", "function"),
        ("select count(*) from {object}, '/etc/passwd'", "not its own table"),
        ("select count(*) from {object}, raw.pinned_files", "not its own table"),
        ("select count(*) from {object}, duckdb_settings()", "table function"),
        ("select count(getenv('HOME')) from {object}", "getenv is not on the list"),
        ("select count(random()) from {object}", "random is not on the list"),
        ("select count(*) from {object} using sample 1", "sample"),
        ("select 0 from {object}; drop table x", "not one SELECT"),
        ("COPY {object} TO '/tmp/x'", "not one SELECT"),
        ("INSTALL httpfs from {object}", "not one SELECT"),
        ("delete from {object}", "not one SELECT"),
        ("select count(nope) from {object}", "nope"),
        ("select count(list_filter([status], lambda s: getenv(s) = '')) from {object}", "getenv"),
        ("select count(list_filter([status], lambda s: nope = s)) from {object}", "nope"),
        (
            "select count(list_filter([status], lambda s, i: getenv(s) = '')) from {object}",
            "getenv",
        ),
        ("select count(row(status, amount)) from {object}", "row is not on the list"),
        (
            "select count(list_filter([1], lambda x: exists (from read_text('/x')))) from {object}",
            "table function",
        ),
        ("select max(amount) from {object}", "no number for a table with no rows"),
        ("select list_aggregate([1], 'reservoir_quantile', 0.5) from {object}", "list_aggregate"),
        # A part of a WITH is there for what follows it, and nowhere else.
        (
            "select count(*) from {object}, duckdb_databases, "
            "(with duckdb_databases as (select 1 as x) select x from duckdb_databases) as t",
            "duckdb_databases, not its own table",
        ),
        (
            "with pg_settings as (select name from pg_settings) "
            "select count(*) from pg_settings, {object}",
            "pg_settings, not its own table",
        ),
        (
            "with a as (select sql from sqlite_master), sqlite_master as (select 1 as x) "
            "select count(*) from a, sqlite_master, {object}",
            "sqlite_master, not its own table",
        ),
        (
            "with recursive a as (select 1 as x union all select x + 1 from a where x < 3) "
            "select count(*) from a, {object}",
            "RECURSIVE_CTE_NODE",
        ),
        # `from orders` is the table, whatever a part of that name holds.
        (
            "with orders as (select * from {object} where amount < 0) select count(*) from orders",
            "takes the name of the table orders",
        ),
    ],
)
def test_anything_else_is_refused(shop, query, said) -> None:
    with pytest.raises(ContractSqlRefused, match=re.escape(said)) as refused:
        with_query(shop, query).generate()
    assert "orders.r" in str(refused.value)


@pytest.mark.parametrize("where", ["filter", "expression"])
@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("(select true from read_csv('/x'))", "table function"),
        ("getenv('HOME') = 'x'", "getenv"),
        ("nope = 'P'", "nope"),
        ("true) or (true", "not one SELECT or expression"),
        ("true -- and nothing after", "not one SELECT or expression"),
        ("ordered_on < current_date", "current_date can differ between two builds"),
        ("first(status) = 'P'", "first can differ between two builds"),
    ],
)
def test_filters_and_expressions_are_guarded(shop, where, text, said) -> None:
    def change(d):
        if where == "filter":
            d["customProperties"][2]["value"] = text
        else:
            column = {"name": "flag", "physicalType": "BOOLEAN", "logicalType": "boolean",
                      "description": "d"}  # fmt: skip
            custom(column, "expression", text)
            d["schema"][0]["properties"].append(column)

    with pytest.raises(ContractSqlRefused, match=re.escape(said)):
        shop.edit(MART, change).generate()


def test_a_project_may_allow_one_more_function(shop) -> None:
    query = "select count(jaro_winkler_similarity(status, 'x')) from {object} where false"
    with pytest.raises(ContractSqlRefused, match="not on the list"):
        with_query(shop, query).generate()
    shop.edit("covenant.yaml", lambda d: d.update(sql_functions=["jaro_winkler_similarity"]))
    shop.generate()


# ----------------------------------------------- one answer, however the rows lie


def with_expression(shop, kind: str, expression: str, **customs) -> str:
    """The SQL of a model with this column, over cups of which `cup` is the key."""
    expressed(shop, kind, expression, **customs)
    return built_sql(shop)


def built_sql(shop) -> str:
    return shop.generate()["models/intermediate/int_made.sql"]


GROUP = {"grain": ["shop"]}
TIES = [
    ("INTEGER", "row_number() over (partition by shop order by day)", {}),
    ("INTEGER", "ntile(2) over (order by day)", {}),
    ("INTEGER", "coalesce(lag(cup) over (partition by shop order by src.day), 0)", {}),
    ("INTEGER", "lead(cup) over (order by day, shop)", {}),
    ("INTEGER", "first_value(cup) over (partition by shop order by day)", {}),
    ("INTEGER", "last_value(cup) over (partition by shop order by day)", {}),
    ("INTEGER", "sum(cup) over (order by day rows unbounded preceding)", {}),
    ("VARCHAR", "string_agg(grade, ',' order by day)", GROUP),
    ("VARCHAR", "string_agg(cast(price as varchar), ',' order by grade)", GROUP),
]


@pytest.mark.parametrize(("kind", "expression", "customs"), TIES)
def test_an_expression_that_depends_on_how_the_rows_lie_is_refused(
    cups, kind, expression, customs
) -> None:
    with pytest.raises(ContractSqlRefused, match=r"int_made\.x: .*order leaves ties.*\(cup\)"):
        with_expression(cups, kind, expression, **customs)


@pytest.mark.parametrize(
    ("kind", "expression", "customs"),
    [
        ("INTEGER", "row_number() over (partition by shop order by day, src.cup)", {}),
        ("INTEGER", "row_number() over (partition by cup order by day)", {}),
        ("INTEGER", "ntile(2) over (order by day, cup)", {}),
        ("INTEGER", "first_value(cup) over (partition by shop order by day, cup)", {}),
        ("INTEGER", "sum(cup) over (order by day, cup rows unbounded preceding)", {}),
        # Rows that tie get one value: all of them count.
        ("INTEGER", "rank() over (order by day)", {}),
        ("INTEGER", "sum(cup) over (order by day)", {}),
        ("INTEGER", "max(cup) over (partition by shop)", {}),
        ("DATE", "first_value(day) over (partition by shop order by day)", {}),
        ("VARCHAR", "string_agg(grade, ',' order by day, cup)", GROUP),
        ("VARCHAR", "string_agg(distinct grade, ',' order by grade)", GROUP),
    ],
)
def test_an_expression_with_one_answer_passes_and_gives_it(cups, kind, expression, customs) -> None:
    sql = with_expression(cups, kind, expression, **customs)
    listed, name = ROWS["int_cups"].rsplit(") t(", 1)
    lines = listed.strip().rstrip(",").splitlines()
    turned = ",\n".join(line.rstrip(",") for line in reversed(lines))
    other = {"int_cups": f"{turned}) t({name}"}
    assert sorted(run(sql, ROWS), key=str) == sorted(run(sql, other), key=str)


def test_a_text_of_several_rows_without_an_order_is_refused(cups) -> None:
    with pytest.raises(ContractSqlRefused, match="string_agg: it has no order"):
        with_expression(cups, "VARCHAR", "string_agg(grade, ',')", **GROUP)


def test_a_figure_above_stands_beside_an_aggregate(cups) -> None:
    fields = {
        "shop": "VARCHAR!",
        "is_dear": ("BOOLEAN", {"expression": "bool_or(price > 3)"}),
        "x": ("BOOLEAN", {"expression": "is_dear and coalesce(max(cup) > 3, true)"}),
    }
    table(cups, "int_made", fields, source="int_cups", **GROUP)
    built_sql(cups)
    assert sorted(run(built(cups, "int_made"), ROWS)) == [("a", False, False), ("b", True, True)]
    # A column of the source is one of each row, and a figure below is not there yet.
    for text, name in (("is_hot and max(cup) > 3", "is_hot"), ("y > 1 and max(cup) > 3", "y")):
        fields |= {"x": ("BOOLEAN", {"expression": text}), "y": ("INTEGER", {"expression": "1"})}
        table(cups, "int_made", fields, source="int_cups", **GROUP)
        with pytest.raises(ContractSqlRefused, match=name):
            built_sql(cups)


@pytest.mark.parametrize("name", ["list", "array_agg"])
def test_a_list_needs_an_order_too_and_so_does_a_place_in_it(cups, name) -> None:
    cups.edit("covenant.yaml", lambda c: c.update(sql_functions=[name, "array_extract"]))
    for text in (f"{name}(cup)", f"{name}(cup order by day)"):
        for kind, expression in (("INTEGER[]", text), ("INTEGER", f"({text})[1]")):
            with pytest.raises(ContractSqlRefused, match=f"{name}: it.* order"):
                with_expression(cups, kind, expression, **GROUP)
    with_expression(cups, "INTEGER", f"({name}(cup order by day, cup))[1]", **GROUP)


def test_a_list_of_which_no_order_changes_the_answer_needs_none(cups) -> None:
    functions = ["list", "flatten", "list_reverse_sort"]
    cups.edit("covenant.yaml", lambda c: c.update(sql_functions=functions))
    for kind, text in (
        ("INTEGER[]", "list_sort(list(cup))"),
        ("VARCHAR[]", "list_reverse_sort(list_distinct(flatten(list(notes order by day))))"),
        ("BIGINT", "len(list_distinct(list(grade)))"),
    ):
        with_expression(cups, kind, text, **GROUP)
    for text in ("list_distinct(list(cup))", "list_sort(list(cup)) || list(cup)"):
        with pytest.raises(ContractSqlRefused, match="list: "):
            with_expression(cups, "INTEGER[]", text, **GROUP)


def test_a_source_that_promises_no_key_has_no_order_to_believe(cups) -> None:
    soft = {"primaryKey": {"severity": "warning", "reason": "a shop sends some twice"}}
    window = "row_number() over (partition by shop order by day, cup)"
    cups.edit("contracts/models/int_cups.odcs.yaml", lambda d: custom(d, "promises", soft))
    with pytest.raises(ContractSqlRefused, match="Declare the primary key of int_cups"):
        with_expression(cups, "INTEGER", window)


def test_the_key_may_go_by_the_name_that_this_table_gives_it(cups) -> None:
    window = {"expression": "row_number() over (partition by shop order by day, nr)"}
    fields = {"nr": ("INTEGER!", {"sourceField": "cup"}), "x": ("INTEGER", window)}
    table(cups, "int_made", fields, source="int_cups")
    built_sql(cups)
    fields["nr"] = ("INTEGER!", {"expression": "cup % 2"})
    table(cups, "int_made", fields, source="int_cups")
    with pytest.raises(ContractSqlRefused, match="order leaves ties"):
        built_sql(cups)


def test_a_row_for_each_element_makes_the_key_of_the_source_no_key(cups) -> None:
    window = {"expression": "row_number() over (order by cup)"}
    fields = {
        "cup": "INTEGER!",
        "nth": "BIGINT!",
        "note": "VARCHAR",
        "x": ("INTEGER", window),
    }
    each = {"of": "notes", "element": "note", "position": "nth"}
    table(cups, "int_made", fields, source="int_cups", elements=each)
    with pytest.raises(ContractSqlRefused, match="elements makes several rows of one"):
        built_sql(cups)
    fields["x"] = ("INTEGER", {"expression": "row_number() over (order by cup, nth)"})
    table(cups, "int_made", fields, source="int_cups", elements=each)
    built_sql(cups)  # the place in the list of one row is there once
    below = {"cup": "INTEGER!", "x": fields["x"], "nth": "BIGINT!", "note": "VARCHAR"}
    table(cups, "int_made", below, source="int_cups", elements=each)
    with pytest.raises(ContractSqlRefused):
        built_sql(cups)


@pytest.mark.parametrize(
    ("query", "said"),
    [
        (
            "select count(*) from (select row_number() over (partition by status order by "
            "ordered_on) as n, amount from {object}) where n = 1 and amount < 0",
            "row_number: its order leaves ties",
        ),
        (
            "select count(*) from (select any_value(amount) as a from {object} group by status) "
            "where a < 0",
            "gives what came first",
        ),
        (
            "select coalesce(sum(amount), 0) from (select amount from {object} limit 5)",
            "without an order gives any rows",
        ),
    ],
)
def test_a_rule_that_counts_another_number_in_every_build_is_refused(shop, query, said) -> None:
    with pytest.raises(ContractSqlRefused, match=said):
        with_query(shop, query).generate()


def test_a_unique_column_is_a_key_only_where_every_row_has_one(cups) -> None:
    path = "contracts/models/int_cups.odcs.yaml"
    window = "row_number() over (partition by shop order by grade)"
    cups.edit(path, lambda d: columns(d)["grade"].update(unique=True))
    with pytest.raises(ContractSqlRefused, match="order leaves ties"):
        with_expression(cups, "INTEGER", window)
    cups.edit(path, lambda d: columns(d)["grade"].update(required=True))
    with_expression(cups, "INTEGER", window)
