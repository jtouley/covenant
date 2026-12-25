"""Contract SQL is one read-only read of declared columns. Cases from QuantFlux's tests."""

import re

import pytest
from conftest import custom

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
        "select count(*) from {object} where list_sum([amount, 1]) > 100 "
        "or len(list_filter([status], lambda s: regexp_matches(s, '[0-9]{1,2}'))) > 0",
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
        ("INSTALL httpfs -- {object}", "not one SELECT"),
        ("delete from {object}", "not one SELECT"),
        ("select count(nope) from {object}", "nope"),
        ("select count(list_filter([status], lambda s: getenv(s) = '')) from {object}", "getenv"),
        ("select count(list_filter([status], lambda s: nope = s)) from {object}", "nope"),
        (
            "select count(list_filter([1], lambda x: exists (from read_text('/x')))) from {object}",
            "table function",
        ),
        ("select max(amount) from {object}", "no number for a table with no rows"),
        ("select count(*) from {object} where '{{ x }}' = ''", "template"),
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
