"""A half cent goes the same way on every DuckDB version."""

import random
import re
from decimal import Context
from fractions import Fraction
from pathlib import Path

import duckdb
import pytest
from builds import HEADER, ask, land, row
from conftest import custom
from incremental_shop import ANY, HISTORY, beside_a_plain_one, contract
from models import built, made, run, table

from covenant import roads
from covenant.build.run import build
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
    said = "n: measure: to round this figure of x, a DECIMAL.38,38., takes 39 digits"
    with pytest.raises(ContractError, match=said):
        figures_of(shop, "DECIMAL(38,38)", "DECIMAL(38,38)", n=figure)


HALF = {"int_cups": "(1, 6.79::double), (1, 6.80), (2, null), (3, -1.005)) t(g, x)"}


def test_a_figure_has_the_decimals_that_rounded_says(shop) -> None:
    table(shop, "int_cups", {"cup": "INTEGER!", "g": "INTEGER*", "x": "DOUBLE"})
    middle = {"measure": {"median": "x"}}
    fields = {
        "g": "INTEGER!",
        "as_is": ("DOUBLE", middle),
        "cents": ("DOUBLE", {**middle, "rounded": 2}),
        "whole": ("DOUBLE", {**middle, "rounded": 0}),
        "twice": ("DOUBLE", {"expression": "median(x) * 2", "rounded": 1}),
        # What stands in for a value has no more decimals than the value.
        "filled": ("DOUBLE", {**middle, "rounded": 1, "default": 0.25}),
    }
    table(shop, "int_made", fields, source="int_cups", grain=["g"])
    shop.generate()
    sql = built(shop, "int_made")
    assert run(f"select * from ({sql}) order by g", HALF) == [
        (1, 6.795, 6.8, 7.0, 13.6, 6.8),
        (2, None, None, None, None, 0.3),
        (3, -1.005, -1.01, -1.0, -2.0, -1.0),
    ]
    by_hand = rounded('median(src."x")', 2).partition("cast(")[2]
    assert f"cast({by_hand}" in sql.lower()


def test_rounded_goes_with_any_word_that_works_a_value_out(cups) -> None:
    table(cups, "int_shops", {"shop": "VARCHAR!", "rent": "DOUBLE"})
    table(cups, "int_cups", {"cup": "INTEGER!", "shop": ("VARCHAR*", {"to": "int_shops.shop"}),
                             "price": "DOUBLE"})  # fmt: skip
    before = {"previous": {"column": "price", "by": ["cup"]}}
    fields = {
        "cup": "INTEGER!",
        "rent": ("DOUBLE", {"from": "int_shops.rent", "rounded": 1}),
        "before": ("DOUBLE", {**before, "rounded": 1}),
        "price": ("DOUBLE", {"expression": "src.price", "rounded": 1}),
        # Another column reads the value as it is given here.
        "share": ("DOUBLE", {"expression": "rent / 0.1", "rounded": 0}),
    }
    rows = {
        "int_cups": "(1, 'a', 2.25), (2, 'a', 2.35)) t(cup, shop, price)",
        "int_shops": "('a', 0.85::double)) t(shop, rent)",
    }
    assert made(cups, fields, rows) == [(1, 0.9, None, 2.3, 9.0), (2, 0.9, 2.3, 2.4, 9.0)]


@pytest.mark.parametrize(
    ("kind", "words", "said"),
    [
        ("DOUBLE", {"expression": "price", "rounded": -1}, "from 0 to 12, not -1"),
        ("DOUBLE", {"expression": "price", "rounded": 13}, "from 0 to 12, not 13"),
        ("DOUBLE", {"expression": "price", "rounded": 2.0}, "from 0 to 12, not 2.0"),
        ("DOUBLE", {"expression": "price", "rounded": "2"}, "from 0 to 12, not '2'"),
        ("DOUBLE", {"expression": "price", "rounded": True}, "from 0 to 12, not True"),
        ("DECIMAL(9, 2)", {"expression": "price", "rounded": 1}, "this is DECIMAL.9,2.. A DECIMAL"),
        (
            "VARCHAR",
            {"expression": "grade", "rounded": 1},
            "rounded is for a DOUBLE, and this is V",
        ),
        ("DOUBLE", {"rounded": 2}, "say {property: expression, value: price} beside it"),
        ("DOUBLE", {"default": 0, "rounded": 2}, "goes with the word that works the value out"),
    ],
)
def test_rounded_is_refused_where_it_says_nothing(cups, kind, words, said) -> None:
    with pytest.raises(ContractError, match=said):
        made(cups, {"cup": "INTEGER!", "price": (kind, words)})


def test_a_group_is_not_made_of_what_is_rounded(cups) -> None:
    fields = {
        "price": ("DOUBLE!", {"expression": "price", "rounded": 0}),
        "n": ("BIGINT", {"measure": {"count": "rows"}}),
    }
    table(cups, "int_made", fields, source="int_cups", grain=["price"])
    (road,) = roads.found(cups.tables)
    assert "price is worked out on the way" in str(road)


def test_a_value_that_is_no_number_stops_the_build_and_an_empty_one_does_not(cups) -> None:
    fields = {"cup": "INTEGER!", "x": ("DOUBLE", {"expression": "price::double / 0", "rounded": 2})}
    with pytest.raises(duckdb.ConversionException):
        made(cups, fields)
    assert made(cups, fields, filter="price is null") == [(3, None)]


def test_a_table_of_several_sources_rounds_nothing(cups) -> None:
    fields = {"cup": "INTEGER", "price": ("DOUBLE", {"expression": "price", "rounded": 1})}
    both = [{"model": "int_cups"}, {"model": "int_cups"}]
    with pytest.raises(ContractError, match="price: a table of several sources only puts"):
        made(cups, fields, source=both)


def test_a_history_rounds_nothing(shop) -> None:
    fields = [f.replace("amount DECIMAL(18, 2)", "amount DOUBLE") for f in HISTORY]
    path = "contracts/models/int_past.odcs.yaml"
    given = [("source", "stg_orders"), ("history", {"from": "snapshots", "mayEnd": ANY})]
    shop.write(path, contract("int_past", fields, *given))

    def change(d) -> None:
        (amount,) = (c for c in d["schema"][0]["properties"] if c["name"] == "amount")
        custom(amount, "expression", "amount")
        custom(amount, "rounded", 1)

    with pytest.raises(ContractError, match="amount: history takes its source's columns as is"):
        shop.edit(path, change).generate()


def test_other_decimals_work_a_table_that_keeps_its_rows_out_again(shop) -> None:
    beside_a_plain_one(shop, "int_cost", "cost DOUBLE", "amount::double / 3")
    path = "contracts/models/int_cost.odcs.yaml"

    def decimals(places: int) -> dict[str, bool]:
        """The tables that kept rows, of a build with so many decimals."""

        def change(d) -> None:
            cost = d["schema"][0]["properties"][2]
            of = [c for c in cost["customProperties"] if c["property"] == "expression"]
            cost["customProperties"] = [*of, {"property": "rounded", "value": places}]

        shop.edit(path, change).sync()
        carried = build(shop.project).carried
        return {name: bool(carried[name]["from"]) for name in ("int_cost", "int_plain")}

    def wrong(places: int) -> list[tuple]:
        # In whole numbers: 160.35 / 3 is 53.45, a half that DuckDB's own division misses.
        exact = f"(((amount * 100)::bigint * {2 * 10**places} + 300) // 600)::double"
        exact += f" / {10**places}"
        newest = "select * from staging.stg_orders qualify row_number() over "
        newest += "(partition by order_id order by updated_at desc) = 1"
        sql = f"select order_id, cost, amount from intermediate.int_cost join ({newest}) "
        return ask(shop, f"{sql} using (order_id) where cost is distinct from {exact}")

    land(shop, shop.sample)
    assert decimals(2) == {"int_cost": False, "int_plain": False} and wrong(2) == []
    land(shop, HEADER + row("Z1", amount="0.05") + row("Z2", amount="10.00"), "2026-02")
    assert decimals(2) == {"int_cost": True, "int_plain": True} and wrong(2) == []
    costs = "select cost from intermediate.int_cost where order_id in ('Z1', 'Z2') order by all"
    assert ask(shop, costs) == [(0.02,), (3.33,)]
    assert decimals(1) == {"int_cost": False, "int_plain": True} and wrong(1) == []
    assert ask(shop, costs) == [(0.0,), (3.3,)]


def test_a_figure_of_a_derived_output_may_be_rounded(cups) -> None:
    asked = {"reason": "what cups cost", "reviewed": "2026-01-02", "minimumRows": 10}
    mean = ("DOUBLE", {"measure": {"average": "price"}, "rounded": 0})
    fields = {"shop": "VARCHAR!", "mean": mean}
    customs = {"source": "int_cups", "grain": ["shop"], "derivedOutput": asked, "layer": "marts"}
    table(cups, "fct_made", fields, **customs)
    # Ten cups of shop a cost 2.5 on the mean, and shop b has nine.
    sold = [(n, "a", 2 + n % 2) for n in range(10)] + [(n, "b", 1) for n in range(10, 19)]
    rows = {"int_cups": f"{', '.join(map(str, sold))}) t(cup, shop, price)"}
    assert run(built(cups, "fct_made"), rows) == [("a", 3.0)]
    fields["mean"] = ("DOUBLE", {"expression": "max(price)", "rounded": 0})
    table(cups, "fct_made", fields, **customs)
    with pytest.raises(ContractError, match="may be a single row's"):
        cups.generate()


def test_what_is_taken_and_rounded_says_what_it_is(cups) -> None:
    """It is not the column below any more, so it takes over neither its type nor its words."""
    table(cups, "int_shops", {"shop": "VARCHAR!", "rent": "DOUBLE"})
    joins = {"of_shop": {"model": "int_shops", "on": {"shop": "shop"}}}
    fields = {"cup": "INTEGER!", "rent": ("DOUBLE", {"from": "of_shop.rent", "rounded": 1})}
    table(cups, "int_made", fields, source="int_cups", joins=joins)
    path = "contracts/models/int_made.odcs.yaml"
    cups.edit(path, lambda d: d["schema"][0]["properties"][1].pop("description"))
    with pytest.raises(ValueError, match="description"):
        cups.generate()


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
    shop.let_in()
    assert main(["--root", str(shop.root), "check"]) == 0
    warned = [line for line in capsys.readouterr().err.splitlines() if line.startswith("WARN")]
    assert [line.split(". Of")[0] for line in warned] == [
        "WARN transform/models/intermediate/int_mean.sql rounds with round() on line 2",
        "WARN transform/macros/cents.sql rounds with round() on line 1",
    ]
    assert Path(shop.root / "transform/macros/covenant/round.sql").is_file()
