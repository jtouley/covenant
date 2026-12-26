"""A half cent goes the same way on every DuckDB version."""

import re
from pathlib import Path

import duckdb
import pytest
from conftest import custom

from covenant.cli import main
from covenant.contracts import ContractError
from covenant.generate import MACROS
from covenant.guard import ContractSqlRefused
from covenant.rounding import lines

MART = "contracts/models/fct_daily_sales.odcs.yaml"


def rounded(value: str, places: int) -> str:
    """The macro's SQL, as dbt would write it."""
    macro = (MACROS / "round.sql").read_text()
    body = macro.split("-%}\n")[1].split("\n{%-")[0]
    given = {"value": value, "places + 6": str(places + 6), "places": str(places)}
    return re.sub(r"\{\{ (.+?) \}\}", lambda found: given[found[1]], body)


def test_the_macro_rounds_every_half_cent_as_a_person_would() -> None:
    by_hand = "(m // 10 + 1)::double / 100"
    for sign in ("", "-"):
        sql = f"select count(*) from (select {sign}m / 1000.0::double as x, {sign}{by_hand} as y "
        sql += (
            f"from (select i * 10 + 5 as m from range(100000) t(i))) where {rounded('x', 2)} <> y"
        )
        assert duckdb.sql(sql).fetchall() == [(0,)]


@pytest.mark.parametrize(
    ("value", "places", "is_"),
    [
        ("6.795::double", 2, 6.8),
        ("1.005::double", 2, 1.01),
        ("6.7949::double", 2, 6.79),
        ("2.25::double", 1, 2.3),
        ("median(x) from (values (6.79::double), (6.80)) t(x)", 2, 6.8),
        ("null::double", 2, None),
    ],
)
def test_the_macro_keeps_the_type_and_takes_any_places(value, places, is_) -> None:
    what, _, source = value.partition(" from ")
    relation = duckdb.sql(f"select {rounded(what, places)}" + (f" from {source}" if source else ""))
    assert relation.fetchall() == [(is_,)] and [str(t) for t in relation.types] == ["DOUBLE"]


def rounds(shop, sql: str) -> None:
    def add(contract) -> None:
        column = {"name": "mean", "physicalType": "DOUBLE", "logicalType": "number"}
        column["description"] = "The mean order."
        custom(column, "expression", sql)
        contract["schema"][0]["properties"].append(column)

    shop.edit(MART, add).generate()


@pytest.mark.parametrize(
    "sql",
    [
        "round(avg(src.amount), 2)",
        "coalesce(ROUND(median(src.amount)::double, 1), 0)",
        "sum(round(src.amount::float, 2))",
        "round(ordered_on - date '2026-01-01' + avg(src.amount), 2)",
        "(select round(max(v), 2) from (select avg(src.amount) as v))",
        "round(avg(src.amount), 1 + 1)",
    ],
)
def test_a_contract_that_rounds_a_double_is_refused(shop, sql) -> None:
    with pytest.raises(
        (ContractSqlRefused, ContractError), match="mean.*it rounds a (DOUBLE|value whose type)"
    ):
        rounds(shop, sql)


@pytest.mark.parametrize(
    "sql",
    [
        "round(avg(src.amount)::decimal(38, 8), 2)",
        "round(sum(src.amount), 1)",
        "round(avg(src.amount))",
        "round(avg(src.amount), 0)",
        "round(avg(src.amount), -2)",
        "(select round(max(v)::decimal(38, 8), 2) from (select avg(src.amount) as v))",
        "avg(src.amount)",
    ],
)
def test_a_contract_that_rounds_a_decimal_or_to_a_whole_number_is_not(shop, sql) -> None:
    rounds(shop, sql)


def test_the_macro_rounds_a_half_cent_of_a_large_sum_too() -> None:
    cents = [71_758_881_615 + 10 * n for n in range(2_000)] + [999_999_999_995_005]
    values = ", ".join(f"({c // 1000}.{c % 1000:03}::double, {c})" for c in cents)
    (wrong,) = duckdb.sql(
        f"select count(*) from (values {values}) t(x, c) "
        f"where {rounded('x', 2)} <> ((c + 5) // 10)::decimal(38, 0) / 100"
    ).fetchall()
    assert wrong == (0,)


def test_the_lines_that_round_are_found_and_no_others() -> None:
    sql = """select -- round(a, 2)
  round(median(price), 2) as a,
  '-- it''s round(b, 2)' as b, round(price) as c, {# round(d, 2) #}
  round((x)::DECIMAL(18, 6), 2)::double as d,
  Round (
    coalesce(e, 0), 1) as e, /* round(f,
    2) */ {{ covenant_round('g', 2) }}, round(h, 0), ground(i, 2)
  , round(least(j, 3), {{ places }})
"""
    assert lines(sql) == [2, 5]


@pytest.mark.parametrize(
    ("sql", "found"),
    [
        ("select a.round(2)", True),
        ('select "round"(a, 2)', True),
        ("select round(a, 2::int)", True),
        ("select a.round()", False),
        ("select round(2)", False),  # to a whole number
        ('select 1 as "round(a, 2)"', False),
    ],
)
def test_a_line_that_rounds_is_found_however_it_is_said(sql, found) -> None:
    assert lines(sql) == ([1] if found else [])


def test_check_names_the_lines_and_refuses_nothing(shop, capsys) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow")).sync()
    shop.write("transform/models/intermediate/int_mean.sql", "select\n  round(1.005, 2) as mean\n")
    shop.write("transform/macros/cents.sql", "{% macro cents(x) %}round({{ x }}, 2){% endmacro %}")
    assert main(["--root", str(shop.root), "check"]) == 0
    warned = [line for line in capsys.readouterr().err.splitlines() if line.startswith("WARN")]
    assert [line.split(". Of")[0] for line in warned] == [
        "WARN transform/models/intermediate/int_mean.sql rounds with round() on line 2",
        "WARN transform/macros/cents.sql rounds with round() on line 1",
    ]
    assert Path(shop.root / "transform/macros/covenant/round.sql").is_file()
