"""A half cent goes the same way on every DuckDB version."""

import random
import re
from decimal import Context
from fractions import Fraction
from pathlib import Path

import duckdb
import pytest
from conftest import custom
from models import built, made, run, table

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


WIDE = Context(prec=60)
FIGURES = {"a": {"average": "x"}, "m": {"median": "x"}}
FIGURES |= {
    "q9": {"quantile": "x", "at": 0.9},
    "q25": {"quantile": "x", "at": 0.25},
    "q333": {"quantile": "x", "at": 0.333},
}


def by_hand(raw: list[int], figure: dict) -> Fraction:
    """The figure of whole numbers, with nothing rounded."""
    if "average" in figure:
        return Fraction(sum(raw), len(raw))
    placed = sorted(raw)
    at = (len(raw) - 1) * Fraction(str(figure.get("at", 0.5)))
    low, above = placed[int(at)], placed[min(int(at) + 1, len(raw) - 1)]
    return low + (above - low) * (at - int(at))


def half_up(number: Fraction) -> int:
    whole = (2 * abs(number) + 1) // 2
    return -int(whole) if number < 0 else int(whole)


def groups(rng: random.Random, digits: int, apart: int) -> dict[int, list[int]]:
    """Values close to each other, somewhere in all that a type holds. Many end in a half."""
    most = 10**digits - 1 - apart
    middles = [rng.randint(-most, most) if n % 3 else 0 for n in range(400)]
    return {
        n: [middle + rng.randint(-apart, apart) for _ in range(rng.randint(1, 9))]
        for n, middle in enumerate(middles)
    }


def figures_of(shop, kind: str, into: str, **figures: dict) -> str:
    """The SQL of a model that has these figures of x for each g."""
    table(shop, "int_cups", {"cup": "INTEGER!", "g": "INTEGER*", "x": kind})
    fields = {"g": "INTEGER!"} | {n: (into, {"measure": one}) for n, one in figures.items()}
    table(shop, "int_made", fields, source="int_cups", grain=["g"])
    return built(shop, "int_made")


@pytest.mark.parametrize(
    ("kind", "digits", "into"),
    [
        ("DECIMAL(9,2)", 9, "DECIMAL(9,2)"),
        ("DECIMAL(9,2)", 9, "DECIMAL(9,1)"),
        ("DECIMAL(5,3)", 5, "DECIMAL(9,2)"),
        ("DECIMAL(18,2)", 18, "DECIMAL(18,2)"),
        ("DECIMAL(38,0)", 30, "DECIMAL(38,0)"),
        ("DECIMAL(38,10)", 28, "DECIMAL(38,10)"),
        ("DECIMAL(38,18)", 32, "DECIMAL(38,18)"),
        ("BIGINT", 18, "DECIMAL(28,4)"),
    ],
)
def test_a_figure_between_values_is_rounded_as_by_hand(shop, kind, digits, into) -> None:
    held, places = (int(name.rstrip(")").partition(",")[2] or 0) for name in (kind, into))
    given = groups(random.Random(39), digits, 30)  # noqa: S311
    rows = ", ".join(
        f"({n}, '{WIDE.scaleb(value, -held):f}'::{kind})"
        for n, values in given.items()
        for value in values
    )
    sql = figures_of(shop, kind, into, **FIGURES)
    scale = Fraction(10) ** (places - held)
    asked = {
        n: [half_up(by_hand(values, one) * scale) for one in FIGURES.values()]
        for n, values in given.items()
    }
    found = {n: rest for n, *rest in run(sql, {"int_cups": f"{rows}) t(g, x)"})}
    assert {n: [int(WIDE.scaleb(v, places)) for v in rest] for n, rest in found.items()} == asked


@pytest.mark.parametrize(
    ("kind", "into", "figure", "values", "is_"),
    [
        ("DECIMAL(9,2)", "DECIMAL(9,2)", {"median": "x"}, "6.79 6.80", "6.80"),
        ("DECIMAL(9,2)", "DOUBLE", {"median": "x"}, "6.79 6.80", "6.795"),
        ("DECIMAL(9,2)", "DECIMAL(9,2)", {"average": "x"}, "-1.00 -1.01", "-1.01"),
        # The half cent that a DOUBLE of this size has no digit for.
        ("DECIMAL(18,2)", "DECIMAL(18,2)", {"average": "x"}, "90071992547409.93 90071992547409.94",
         "90071992547409.94"),
        # A little below a half stays below it, and is not made a half on the way.
        ("DECIMAL(18,10)", "DECIMAL(9,2)", {"average": "x"}, "0.0049999999 0.0049999999", "0.00"),
        ("DOUBLE", "DECIMAL(18,2)", {"average": "x"}, "71758881.615 71758881.615", "71758881.62"),
        ("DOUBLE", "DECIMAL(9,2)", {"median": "x"}, "6.79 6.80", "6.80"),
        ("DOUBLE", "DECIMAL(9,2)", {"quantile": "x", "at": 0.5}, "1.00 1.01", "1.01"),
    ],
)  # fmt: skip
def test_a_half_cent_of_a_figure_goes_up(shop, kind, into, figure, values, is_) -> None:
    rows = ", ".join(f"(1, {value}::{kind})" for value in values.split())
    sql = figures_of(shop, kind, into, n=figure)
    ((_, found),) = run(sql, {"int_cups": f"{rows}) t(g, x)"})
    assert str(found) == is_


def test_a_group_without_a_value_has_no_figure_beside_those_that_have(cups) -> None:
    fields = {"shop": "VARCHAR!"} | {
        name: ("DECIMAL(9, 2)", {"measure": {name: "price", "where": ["is_hot"]}})
        for name in ("average", "median")
    }
    assert [(shop, *map(str, found)) for shop, *found in made(cups, fields, grain=["shop"])] == [
        ("a", "2.50", "2.50"),
        ("b", "None", "None"),
    ]


@pytest.mark.parametrize("figure", [{"average": "x"}, {"median": "x"}])
def test_a_figure_that_no_decimal_can_round_is_refused(shop, figure) -> None:
    said = "n: measure: to round this figure of x, a DECIMAL.38,38., takes 39 decimals"
    with pytest.raises(ContractError, match=said):
        figures_of(shop, "DECIMAL(38,38)", "DECIMAL(38,38)", n=figure)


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
