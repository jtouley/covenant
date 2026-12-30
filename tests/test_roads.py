"""An expression that only says what a word says, the lines to put for it, and what is let stand."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
import yaml
from conftest import columns, custom
from models import ROWS, built, expressed, run, table

from covenant import roads
from covenant.cli import main

MADE = "contracts/models/int_made.odcs.yaml"


def instead(shop, kind: str, expression: str, **customs) -> dict | None:
    """What covenant says to put for an expression, or None where it lets it stand."""
    expressed(shop, kind, expression, **customs)
    found = roads.found(shop.tables)
    assert len(found) < 2
    return found[0].instead if found else None


GROUP = {"grain": ["shop"]}
ROUNDED = "round(cast(cast({} as varchar) as decimal(38, 7)), 1)"
ALONG = {"per": ["shop"], "by": ["day", "cup"]}


@pytest.mark.parametrize(
    ("kind", "expression", "customs", "said"),
    [
        ("VARCHAR", "shop", {}, {"sourceField": "shop"}),
        ("VARCHAR", 'src."shop"', {}, {"sourceField": "shop"}),
        ("BIGINT", "count(*)", GROUP, {"measure": {"count": "rows"}}),
        ("BIGINT", "COUNT(DISTINCT day)", GROUP, {"measure": {"count_distinct": "day"}}),
        ("BOOLEAN", "bool_or(is_hot)", GROUP, {"measure": {"any": "is_hot"}}),
        (
            "DOUBLE",
            "sum(price) filter (where is_hot and not is_big)",
            GROUP,
            {"measure": {"sum": "price", "where": ["is_hot", "not is_big"]}},
        ),
        (
            "DOUBLE",
            "sum(price) filter (where grade = 'good')",
            GROUP,
            {"measure": {"sum": "price", "where": {"grade": "good"}}},
        ),
        (
            "BIGINT",
            "coalesce(count(*) filter (where src.grade = 'bad' and cup = 2), 0)",
            GROUP,
            {"measure": {"count": "rows", "where": {"grade": "bad", "cup": 2}}, "default": 0},
        ),
        (
            "INTEGER",
            "arg_max(cup, (day, cup)) filter (where grade = 'bad')",
            GROUP,
            {"measure": {"last": "cup", "by": ["day"], "where": {"grade": "bad"}}},
        ),
        (
            "DOUBLE",
            "quantile_cont(cup, 0.9)",
            GROUP,
            {"measure": {"quantile": "cup", "at": 0.9}},
        ),
        # arg_max passes over the last cup of shop a, which has no price.
        (
            "DOUBLE",
            "arg_max(price, (day, cup))",
            GROUP,
            {"measure": {"last": "price", "by": ["day", "cup"], "where": ["has price"]}},
        ),
        (
            "DOUBLE",
            "coalesce(arg_min(price, (day, price)) filter (where is_big), 0)",
            GROUP,
            {
                "measure": {"first": "price", "by": ["day"], "where": ["is_big", "has price"]},
                "default": 0,
            },
        ),
        ("INTEGER", "max_by(cup, cup)", GROUP, {"measure": {"last": "cup", "by": ["cup"]}}),
        (
            "DOUBLE",
            "arg_max_null(price, (day, price))",
            GROUP,
            {"measure": {"last": "price", "by": ["day"]}},
        ),
        (
            "VARCHAR",
            "last(grade order by day, cup)",
            GROUP,
            {"measure": {"last": "grade", "by": ["day", "cup"]}},
        ),
        (
            "DOUBLE",
            f"cast({ROUNDED.format('avg(price)')} as double)",
            GROUP,
            {"measure": {"average": "price"}, "rounded": 1},
        ),
        (
            "DOUBLE",
            f"coalesce({ROUNDED.format('avg(price)')}, 0.5)",
            GROUP,
            {"measure": {"average": "price"}, "rounded": 1, "default": 0.5},
        ),
        (
            "DOUBLE",
            ROUNDED.format("coalesce(avg(cup), 0.25)"),
            GROUP,
            {"measure": {"average": "cup"}, "default": 0.25, "rounded": 1},
        ),
        ("DOUBLE", ROUNDED.format("price * 2"), {}, {"expression": "price * 2", "rounded": 1}),
        ("DOUBLE", ROUNDED.format("src.price"), {}, {"expression": "src.price", "rounded": 1}),
        ("DOUBLE", "coalesce(sum(price), 0)", GROUP, {"measure": {"sum": "price"}, "default": 0}),
        ("VARCHAR", "coalesce(grade, 'none')", {}, {"sourceField": "grade", "default": "none"}),
        ("VARCHAR", "coalesce(grade, '')", {}, {"sourceField": "grade", "default": ""}),
        (
            "VARCHAR",
            "coalesce(grade, shop, 'none')",
            {},
            {"sourceField": "grade", "default": [{"column": "shop"}, "none"]},
        ),
        (
            "VARCHAR",
            "coalesce(upper(grade), 'none')",
            {},
            {"expression": "upper(grade)", "default": "none"},
        ),
        (
            "INTEGER",
            "lag(cup) over (partition by shop order by day, cup asc)",
            {},
            {"previous": {"column": "cup", **ALONG}},
        ),
        (
            "INTEGER",
            "lead(src.cup, 2) over (partition by shop order by day, cup)",
            {},
            {"next": {"column": "cup", **ALONG, "steps": 2}},
        ),
        (
            "INTEGER",
            "case grade when 'good' then 1 when 'best' then 2 end",
            {},
            {"sourceField": "grade", "mapped": {"map": {"good": 1, "best": 2}, "otherwise": None}},
        ),
        (
            "INTEGER",
            "case shop when 'a' then 1 when 'b' then null end",
            {},
            {"sourceField": "shop", "mapped": {"map": {"a": 1, "b": None}, "otherwise": None}},
        ),
        (
            "INTEGER",
            "case shop when 'a' then 1 when 'b' then null else error('new') end",
            {},
            {"sourceField": "shop", "mapped": {"map": {"a": 1, "b": None}}},
        ),
    ],
)
def test_what_a_word_says_is_found_and_the_word_gives_the_same(
    cups, kind, expression, customs, said
) -> None:
    assert instead(cups, kind, expression, **customs) == said
    before = run(built(cups, "int_made"), ROWS)
    roads.fix(cups.root)
    assert roads.found(cups.tables) == []
    assert sorted(run(built(cups, "int_made"), ROWS), key=str) == sorted(before, key=str)


@pytest.mark.parametrize(
    ("kind", "expression", "customs"),
    [
        ("DOUBLE", "sum(price * 2)", GROUP),
        ("DOUBLE", "sum(price) / count(*)", GROUP),
        ("DOUBLE", "sum(price) filter (where cup > 1)", GROUP),
        ("DOUBLE", "sum(distinct price)", GROUP),
        # `where: [has grade]` says it too, and either may stand.
        ("DOUBLE", "sum(price) filter (where grade is not null)", GROUP),
        ("DOUBLE", "sum(price) filter (where is_hot and grade is not null)", GROUP),
        # No form of `where` says these: two kinds of rule, another comparison, one of two values.
        ("DOUBLE", "sum(price) filter (where is_hot and grade = 'good')", GROUP),
        ("DOUBLE", "sum(price) filter (where grade <> 'good')", GROUP),
        ("DOUBLE", "sum(price) filter (where grade = 'good' or grade = 'bad')", GROUP),
        ("DOUBLE", "sum(price) filter (where grade = 'good' and grade = 'bad')", GROUP),
        ("DOUBLE", "sum(price) filter (where grade = shop)", GROUP),
        ("DOUBLE", "sum(price) filter (where upper(grade) = 'GOOD')", GROUP),
        ("DOUBLE", "sum(price) filter (where is_hot = true)", GROUP),
        ("DOUBLE", "arg_max(price, (day, cup)) filter (where grade = 'good')", GROUP),
        ("VARCHAR", "string_agg(grade, ',' order by grade)", GROUP),
        # `by` has to be there in every row, and goes from the least to the most.
        ("INTEGER", "arg_max(cup, price)", GROUP),
        ("INTEGER", "last(cup order by day desc)", GROUP),
        # These say another thing than previous: two rows can tie, or no row may be empty.
        ("INTEGER", "lag(cup) over (partition by shop order by day)", {}),
        ("INTEGER", "lag(cup) over (order by cup desc)", {}),
        ("INTEGER", "lag(cup, 1, 0) over (order by cup)", {}),
        ("INTEGER", "lag(cup ignore nulls) over (order by cup)", {}),
        # `else` takes an empty value too, and `mapped` leaves it empty.
        ("INTEGER", "case grade when 'good' then 1 else 0 end", {}),
        ("INTEGER", "case when grade = 'good' then cup end", {}),
        ("INTEGER", "case when grade = 'good' or is_hot then 1 end", {}),
        ("INTEGER", "cup + 1", {}),
        ("INTEGER", "coalesce(cup + 1, cup * 2)", {}),
        # The first of three that is there: `default` would forget the one in the middle.
        ("VARCHAR", "coalesce(coalesce(grade, 'none'), 'empty')", {}),
        # `rounded` keeps six decimals more than it gives, and is of a DOUBLE.
        ("DOUBLE", "round(cast(cast(price * 2 as varchar) as decimal(38, 9)), 1)", {}),
        ("DOUBLE", "round(cast(price * 2 as decimal(38, 7)), 1)", {}),
        ("DECIMAL(9, 1)", ROUNDED.format("price * 2"), {}),
    ],
)
def test_what_no_word_says_stands(cups, kind, expression, customs) -> None:
    assert instead(cups, kind, expression, **customs) is None


def test_a_group_by_what_is_worked_out_is_refused_and_keeps_its_rows(cups) -> None:
    """`grade` is a column of the source too, and DuckDB groups by that one where it reads a name:
    then a cup without a grade and one of the grade 'bad' are two rows of one key."""
    fields = {
        "grade": ("VARCHAR!", {"expression": "coalesce(grade, 'bad')"}),
        "n": ("BIGINT", {"measure": {"count": "rows"}}),
    }
    table(cups, "int_made", fields, source="int_cups", grain=["grade"])
    (found,) = roads.found(cups.tables)
    assert found.instead is None and "Work it out in a model before" in str(found)
    rows = sorted(run(built(cups, "int_made"), ROWS))
    assert rows == [("bad", 2), ("best", 1), ("good", 1)]


@pytest.mark.parametrize(
    ("given", "asked", "whole"),
    [
        ("INTEGER", "BIGINT", True),
        ("BIGINT", "INTEGER", False),
        ("DECIMAL(9, 2)", "DECIMAL(12, 4)", True),
        ("DECIMAL(9, 2)", "DECIMAL(9, 4)", False),
        ("TIMESTAMP", "DATE", False),
    ],
)
def test_a_group_loses_nothing_of_the_sources_column(shop, given, asked, whole) -> None:
    table(shop, "int_cups", {"cup": "INTEGER!", "x": f"{given}*"})
    table(shop, "int_made", {"x": f"{asked}!"}, source="int_cups", grain=["x"])
    assert (roads.found(shop.tables) == []) is whole


def second_road(shop) -> None:
    """The scaffold's own count of orders, as SQL again."""

    def change(d):
        d["schema"][0]["properties"][1]["customProperties"] = [
            {"property": "expression", "value": "count(*)"}
        ]

    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", change)
    shop.sync()


def test_check_refuses_it_until_the_project_writes_down_a_day(shop, capsys) -> None:
    second_road(shop)
    line = "fct_daily_sales.orders: 'count(*)' is what a word says. Instead of expression, put: "
    line += "{property: measure, value: {count: rows}}"
    check = ["--root", str(shop.root), "check"]
    assert main(check) == 1
    assert line in capsys.readouterr().err

    def until(day):
        rule = {"levels": {"expression": {"warn_until": day}}}
        return lambda d: d.update(sql=rule)

    shop.edit("covenant.yaml", until(date.today()))
    assert main(check) == 0
    assert "WARN" in (said := capsys.readouterr().err) and line in said
    shop.edit("covenant.yaml", until(date.today() - timedelta(days=1)))
    assert main(check) == 1


def test_a_warning_without_a_day_is_refused(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(sql={"levels": {"expression": "warn"}}))
    with pytest.raises(ValueError, match="levels"):
        _ = shop.project


def test_lint_fix_puts_the_words_and_leaves_the_rest_of_the_file(shop, capsys) -> None:
    path = shop.root / "contracts/models/fct_daily_sales.odcs.yaml"
    text = path.read_text()
    flow = "    - {property: measure, value: {count: rows}}"
    assert flow in text
    text = text.replace(flow, "    - {property: expression, value: count(*)}  # each once")
    text = text.replace(
        "    - {property: measure, value: {sum: amount}}",
        "    - property: expression\n      value: >-\n        coalesce(sum(amount),\n"
        "          0)\n    # Said by the till.\n    - {property: expectedToChange, value: late}",
    )
    path.write_text(text)
    assert main(["--root", str(shop.root), "lint", "--fix", "contracts"]) in (0, 1)
    assert "2 expressions are words now" in capsys.readouterr().out
    fixed = path.read_text()
    assert flow + "  # each once" in fixed
    assert (
        "    - {property: measure, value: {sum: amount}}\n    - {property: default, value: 0}\n"
        "    # Said by the till.\n    - {property: expectedToChange, value: late}" in fixed
    )
    assert roads.found(shop.tables) == []


def test_lint_fix_asks_an_expression_for_its_type_and_reads_no_file(cups, capsys) -> None:
    """`covenant check` refuses this one, and nobody has asked it yet."""
    files = f"coalesce((select count(*) from read_text('{__file__}')), 0)"
    expressed(cups, "BIGINT", files)
    roads.fix(cups.root)
    made = yaml.safe_load((cups.root / MADE).read_text())["schema"][0]["properties"][-1]
    assert made["customProperties"] == [{"property": "expression", "value": files}]
    assert "left as it is" in capsys.readouterr().out


def test_a_name_that_says_nothing_leaves_its_list(cups) -> None:
    late = "the till is late"
    fields = {
        "cup": ("INTEGER!", {"expression": "src.cup"}),
        "shop": ("VARCHAR", {"expression": "shop", "expectedToChange": late}),
    }
    table(cups, "int_made", fields, source="int_cups")
    roads.fix(cups.root)
    first, second = yaml.safe_load((cups.root / MADE).read_text())["schema"][0]["properties"]
    assert not first["customProperties"]
    assert second["customProperties"] == [{"property": "expectedToChange", "value": late}]


def test_an_expression_reads_a_renamed_column_of_the_same_table(cups) -> None:
    """The guard knows it as DuckDB does, so the word does not break the expression after it."""
    fields = {
        "id": ("INTEGER!", {"sourceField": "cup"}),
        "twice": ("INTEGER", {"expression": "id * 2"}),
    }
    table(cups, "int_made", fields, source="int_cups")
    sql = cups.generate()["models/intermediate/int_made.sql"]
    assert sorted(run(sql, ROWS))[:2] == [(1, 2), (2, 4)]


def test_a_projects_own_word_stays_its_own_on_raw_and_is_refused_in_a_model(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(custom_properties=["default"]))
    shop.edit("contracts/orders.odcs.yaml",
              lambda d: custom(d["schema"][0]["properties"][4], "default", 11))  # fmt: skip
    assert shop.generate()
    shop.edit("contracts/models/int_orders.odcs.yaml",
              lambda d: custom(d["schema"][0]["properties"][3], "default", 0))  # fmt: skip
    with pytest.raises(Exception, match="amount: default is covenant's word in a model"):
        shop.generate()


# Two prices whose mean is 1.005: a half cent, which the nearest DOUBLE is just below.
HALVES = {
    "int_cups": "(1, 'a', 1.00, 1.00::double), (2, 'a', 1.01, 1.01::double)) t(cup, shop, price, d)"
}
NEAREST = "and the expression from the nearest DOUBLE"
CUT = "and the expression cuts off what a DECIMAL(9,2) can't hold"


@pytest.mark.parametrize(
    ("expression", "said"),
    [
        ("avg(price)", f"average rounds from the exact mean, {NEAREST}"),
        ("coalesce(avg(price), 0)", f"average rounds from the exact mean, {NEAREST}"),
        ("median(d)", f"median rounds from the exact median, {NEAREST}"),
        ("quantile_cont(d, 0.5)", f"quantile rounds from the exact quantile, {NEAREST}"),
        ("median(price)", f"median keeps every digit between two values, {CUT}"),
    ],
)
def test_lint_fix_leaves_a_figure_that_a_word_rounds_another_way(
    shop, capsys, expression, said
) -> None:
    cups = {"cup": "INTEGER!", "shop": "VARCHAR*", "price": "DECIMAL(9, 2)", "d": "DOUBLE"}
    table(shop, "int_cups", cups)
    fields = {"shop": "VARCHAR!", "x": ("DECIMAL(9, 2)", {"expression": expression})}
    table(shop, "int_made", fields, source="int_cups", grain=["shop"])

    def x():
        return columns(yaml.safe_load((shop.root / MADE).read_text()))["x"]

    before = x()
    (road,) = roads.found(shop.tables)
    assert f"{said}, so the last digit of x can change" in str(road)
    assert run(built(shop, "int_made"), HALVES) == [("a", Decimal("1.00"))]
    roads.fix(shop.root)
    assert x() == before
    assert f"left as it is: {MADE}, int_made.x: {expression!r}" in capsys.readouterr().out
    fields["x"] = ("DECIMAL(9, 2)", road.instead)
    table(shop, "int_made", fields, source="int_cups", grain=["shop"])
    assert run(built(shop, "int_made"), HALVES) == [("a", Decimal("1.01"))]


@pytest.mark.parametrize(
    ("kind", "expression", "customs", "changes"),
    [
        ("DOUBLE", "avg(price)", GROUP, False),
        ("DECIMAL(9, 2)", "median(price)", GROUP, True),
        ("DOUBLE", "median(price)", GROUP, True),
        ("DOUBLE", "median(cup)", GROUP, False),
        ("DECIMAL(9, 1)", "coalesce(price, 0)", {}, False),
        ("VARCHAR", "coalesce(shop, 'none')", {}, False),
        ("DOUBLE", "coalesce(cup * 2, 0.5)", {}, False),
        # One type for both: the decimal goes through a DOUBLE, or the text through a date.
        ("DECIMAL(9, 1)", "coalesce(cup / 3, price * 1, 0)", {}, None),
        ("VARCHAR", "coalesce(day, '2026-1-1')", {}, True),
    ],
)
def test_what_goes_through_another_type_is_told(cups, kind, expression, customs, changes) -> None:
    expressed(cups, kind, expression, **customs)
    assert [bool(road.changes) for road in roads.found(cups.tables)] == (
        [] if changes is None else [changes]
    )


@pytest.mark.parametrize("beside", [0.25, {"column": "cup"}])
def test_a_default_that_the_word_would_round_too_leaves_the_sql(cups, beside) -> None:
    asked = {"expression": ROUNDED.format("price * 2"), "default": beside}
    table(cups, "int_made", {"cup": "INTEGER!", "x": ("DOUBLE", asked)}, source="int_cups")
    assert roads.found(cups.tables) == []
    asked["default"] = 0.5
    table(cups, "int_made", {"cup": "INTEGER!", "x": ("DOUBLE", asked)}, source="int_cups")
    (road,) = roads.found(cups.tables)
    assert road.instead == {"expression": "price * 2", "rounded": 1}
    inside = f"coalesce({ROUNDED.format('price * 2')}, 0.25)"
    assert instead(cups, "DOUBLE", inside) is None


def test_an_order_that_ties_is_told_and_left(cups) -> None:
    expressed(cups, "DOUBLE", "arg_max(price, day)", **GROUP)
    (road,) = roads.found(cups.tables)
    assert road.instead == {"measure": {"last": "price", "by": ["day"], "where": ["has price"]}}
    assert "Where rows tie the expression takes any of them" in road.changes


@pytest.mark.parametrize(
    ("name", "customs", "ties"),
    [
        ("cup", {"sourceField": "shop"}, True),  # its name is the key's, and its values are not
        ("cup", {"expression": "cup % 2"}, True),
        ("cup", {}, False),
        ("n", {"sourceField": "cup"}, False),
    ],
)
def test_the_key_of_a_group_is_the_column_it_takes(cups, name, customs, ties) -> None:
    kind = "VARCHAR!" if customs.get("sourceField") == "shop" else "INTEGER!"
    newest = ("DOUBLE", {"expression": "arg_max(price, day)"})
    fields = {name: (kind, customs), "v": newest}
    table(cups, "int_made", fields, source="int_cups", grain=[name])
    (road,) = (road for road in roads.found(cups.tables) if "measure" in (road.instead or {}))
    assert ("Where rows tie" in road.changes) is ties
    if ties:
        with pytest.raises(ValueError, match="arg_max can differ"):
            cups.generate()


def test_a_contract_that_takes_any_of_several_rows_hears_the_word_for_it(cups) -> None:
    expressed(cups, "DOUBLE", "arg_max(price, day)", **GROUP)
    with pytest.raises(ValueError, match=r"arg_max can differ .*say \{measure: \{last: <column>"):
        cups.generate()


def test_of_two_cases_that_are_alike_the_first_counts(cups) -> None:
    twice = "case grade when 'good' then 1 when 'bad' then 2 when 'good' then 3 end"
    said = instead(cups, "INTEGER", twice)
    assert said == {
        "sourceField": "grade",
        "mapped": {"map": {"good": 1, "bad": 2}, "otherwise": None},
    }


def test_a_number_that_yaml_would_shorten_stands(cups) -> None:
    long = "case grade when 'good' then 0.12345678901234567890 end"
    assert instead(cups, "DECIMAL(38, 20)", long) is None
