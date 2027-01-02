"""Each word of a contract against rows whose answer is known, and refused where it has two."""

from datetime import date

import duckdb
import pytest
import yaml
from models import CUPS, ROWS, built, made, run, table

from covenant.contracts import ContractError


def refused(shop, said: str, fields: dict, **customs) -> None:
    with pytest.raises(ContractError, match=said):
        made(shop, fields, **customs)


def same(shop, by_hand: str) -> bool:
    """Whether the model gives the rows of SQL that was written by hand."""
    return sorted(run(built(shop, "int_made"), ROWS), key=str) == sorted(
        run(by_hand, ROWS), key=str
    )


# ------------------------------------------------------------- a figure of a group


@pytest.mark.parametrize(
    ("figure", "kind", "a", "b"),
    [
        ({"count": "rows"}, "BIGINT", 3, 1),
        ({"count": "price"}, "BIGINT", 2, 1),
        ({"count_distinct": "day"}, "BIGINT", 2, 1),
        ({"sum": "price"}, "DOUBLE", 5, 5),
        ({"min": "price"}, "DOUBLE", 2, 5),
        ({"max": "price"}, "DOUBLE", 3, 5),
        ({"average": "price"}, "DOUBLE", 2.5, 5),
        ({"median": "price"}, "DOUBLE", 2.5, 5),
        ({"quantile": "price", "at": 0.25}, "DOUBLE", 2.25, 5),
        ({"any": "is_hot"}, "BOOLEAN", True, None),
        ({"every": "is_hot"}, "BOOLEAN", False, None),
        ({"last": "grade", "by": ["day", "cup"], "where": ["has grade"]}, "VARCHAR", "bad", "best"),
        ({"first": "grade", "by": ["day", "cup"]}, "VARCHAR", "good", "best"),
        # Two cups of one day: the grade itself decides, and never the place of a row in a file.
        ({"last": "grade", "by": ["day"], "where": ["is_hot"]}, "VARCHAR", "good", None),
        ({"first": "grade", "by": ["day"]}, "VARCHAR", "bad", "best"),
        # The last cup of shop a has no price: that is what it holds, and not the one before.
        ({"last": "price", "by": ["day", "cup"]}, "DOUBLE", None, 5),
        ({"last": "price", "by": ["day", "cup"], "where": ["has price"]}, "DOUBLE", 3, 5),
        ({"first": "is_hot", "by": ["cup"]}, "BOOLEAN", True, None),
        ({"first": "is_big", "by": ["cup"], "where": ["not is_hot"]}, "BOOLEAN", None, None),
        ({"count": "rows", "where": ["has grade", "is_big"]}, "BIGINT", 1, 1),
        ({"count": "rows", "where": ["is_hot"]}, "BIGINT", 2, 0),
        ({"sum": "price", "where": ["is_hot", "not is_big"]}, "DOUBLE", 3, None),
        # A cup without a grade has none of them, and a group that has no such cup holds nothing.
        ({"sum": "price", "where": {"grade": "bad"}}, "DOUBLE", 3, None),
        ({"count": "rows", "where": {"grade": "good", "price": 2}}, "BIGINT", 1, 0),
        ({"max": "cup", "where": {"day": date(2026, 1, 1)}}, "INTEGER", 2, None),
        ({"median": "cup", "where": {"day": "2026-01-01"}}, "DOUBLE", 1.5, None),
        ({"average": "price", "where": {"cup": 2}}, "DECIMAL(9, 2)", 3, None),
        ({"last": "price", "by": ["cup"], "where": {"day": "2026-01-03"}}, "DOUBLE", None, None),
        ({"count": "rows", "where": {"grade": "it's"}}, "BIGINT", 0, 0),
    ],
)
def test_a_measure_is_one_figure_of_a_group(cups, figure, kind, a, b) -> None:
    fields = {"shop": "VARCHAR!", "n": (kind, {"measure": figure})}
    assert made(cups, fields, grain=["shop"]) == [("a", a), ("b", b)]


@pytest.mark.parametrize(
    ("figure", "said"),
    [
        ({"sum": "price", "min": "price"}, "measure is one of"),
        ({"sum": "price", "at": 0.5}, "measure is one of"),
        ({"sum": "grade"}, "sum is of a number, and grade is VARCHAR"),
        ({"any": "grade"}, "any is of a BOOLEAN column"),
        ({"quantile": "price", "at": 2}, "at is a number between 0 and 1"),
        ({"sum": "price", "where": ["grade"]}, "Say the rule once, as a BOOLEAN column of int_cu"),
        ({"last": "cup", "by": ["grade"]}, "grade may be empty in int_cups, and then nothing"),
        ({"sum": "nope"}, "no column nope"),
        ({"sum": "price", "where": {}}, "where lists columns, .*, or gives each its value"),
        ({"sum": "price", "where": {"nope": "bad"}}, "int_cups has no column nope"),
        ({"sum": "price", "where": {"cup": "bad"}}, "where: cup: 'bad' is no INTEGER"),
        ({"sum": "price", "where": {"cup": 1.5}}, "where: cup: 1.5 is no INTEGER"),
        ({"sum": "price", "where": {"grade": 1}}, "1 is no VARCHAR; put it in quotes"),
        ({"sum": "price", "where": {"grade": None}}, "grade is None, and an empty value equals no"),
        ({"sum": "price", "where": {"grade": ["bad"]}}, r"\['bad'\], and that is not one value"),
        # A list of names says that already.
        ({"sum": "price", "where": {"is_hot": True}}, r"its name says it: \[is_hot\] or \[not is_"),
        ({"sum": "price", "where": ["is_hot", {"grade": "bad"}]}, "where lists columns, "),
        ({"sum": "price", "where": {"grade": "$usual"}}, r"\$usual is no setting"),
        ({"sum": "price", "where": {"grade": "$build_id"}}, "build_id"),
        ({"sum": "price", "where": {"of_shop.kind": "bar"}}, "has no join of_shop"),
    ],
)
def test_a_measure_that_says_two_things_or_none_is_refused(cups, figure, said) -> None:
    fields = {"shop": "VARCHAR!", "n": ("DOUBLE", {"measure": figure})}
    refused(cups, said, fields, grain=["shop"])


def test_a_value_that_the_columns_enum_does_not_list_is_refused(cups) -> None:
    table(cups, "int_cups", {**CUPS, "grade": ("VARCHAR", {"enum": ["good", "bad", "best"]})})
    count = {"count": "rows", "where": {"grade": "god"}}
    fields = {"shop": "VARCHAR!", "n": ("BIGINT", {"measure": count})}
    refused(cups, "'god' is no value of grade, by its enum", fields, grain=["shop"])
    count["where"] = {"grade": "good"}
    assert made(cups, fields, grain=["shop"]) == [("a", 1), ("b", 0)]


def test_a_value_of_more_than_16_digits_is_found_by_each_of_them(cups) -> None:
    """1e+16 is a DOUBLE, and then the price a cent beside it is one of its rows."""
    table(cups, "int_cups", {**CUPS, "price": "DECIMAL(19, 2)"})
    count = {"count": "rows", "where": {"price": 1e16}}
    fields = {"shop": "VARCHAR!", "n": ("BIGINT", {"measure": count})}
    made(cups, fields, grain=["shop"])
    assert 'src."price" = 10000000000000000)' in built(cups, "int_made")
    table(cups, "int_cups", {**CUPS, "price": "DOUBLE"})
    count["where"] = {"price": 1e-50}
    refused(cups, "measure: where: price: 1e-50 takes 51 digits", fields, grain=["shop"])


def test_the_rows_of_a_value_are_those_of_a_filter_by_hand(cups) -> None:
    figure = {"max": "price", "where": {"grade": "good", "day": "2026-01-01"}}
    fields = {"shop": "VARCHAR!", "n": ("DOUBLE", {"measure": figure})}
    made(cups, fields, grain=["shop"])
    asked = """src."grade" = 'good' and src."day" = '2026-01-01'"""
    assert f"""max(src."price") filter (where {asked})""" in built(cups, "int_made")


def test_rows_counted_beside_a_column_of_that_name_is_refused(cups) -> None:
    table(cups, "int_cups", {**CUPS, "rows": "INTEGER"})
    fields = {"shop": "VARCHAR!", "n": ("BIGINT", {"measure": {"count": "rows"}})}
    refused(cups, "int_cups has a column rows", fields, grain=["shop"])


def test_a_measure_belongs_to_a_group(cups) -> None:
    refused(cups, "on a table with a grain", {"n": ("BIGINT", {"measure": {"count": "rows"}})})


def test_a_group_is_made_of_the_sources_column_even_where_a_new_one_takes_its_name(cups) -> None:
    fields = {"day": ("VARCHAR!", {"sourceField": "shop"}), "n": ("BIGINT", {"measure":
              {"count": "rows"}})}  # fmt: skip
    assert made(cups, fields, grain=["day"]) == [("a", 3), ("b", 1)]
    assert 'group by\n  src."shop"\n' in built(cups, "int_made")


# ----------------------------------------------------------- the row before and after


def test_previous_and_next_look_along_an_order(cups) -> None:
    along = {"per": ["shop"], "by": ["day", "cup"]}
    fields = {
        "cup": "INTEGER!",
        "before": ("INTEGER", {"previous": {"column": "cup", **along}}),
        "after": ("INTEGER", {"next": {"column": "cup", **along}}),
        "after_that": ("INTEGER", {"next": {"column": "cup", **along, "steps": 2}}),
        "anywhere": ("INTEGER", {"previous": {"column": "cup", "by": ["day", "cup"]}}),
    }
    assert made(cups, fields) == [
        (1, None, 2, 3, None),
        (2, 1, 3, None, 1),
        (3, 2, None, None, 4),
        (4, None, None, None, 2),
    ]


def test_a_row_that_is_left_out_is_no_neighbour(cups) -> None:
    fields = {"cup": "INTEGER!", "before": ("INTEGER", {"previous": {"column": "cup", "by":
              ["cup"]}})}  # fmt: skip
    assert made(cups, fields, filter="cup <> 2") == [(1, None), (3, 1), (4, 3)]


def test_an_order_in_which_two_rows_tie_names_the_column_to_add(cups) -> None:
    before = {"previous": {"column": "cup", "per": ["shop"], "by": ["day"]}}
    said = "two rows of int_cups can tie, and either could be taken. Add cup to by"
    refused(cups, said, {"cup": "INTEGER!", "before": ("INTEGER", before)})


def test_a_neighbour_and_a_group_are_two_steps(cups) -> None:
    before = ("INTEGER", {"previous": {"column": "cup", "by": ["cup"]}})
    refused(cups, "use two models", {"shop": "VARCHAR!", "n": before}, grain=["shop"])


# ------------------------------------------------------------ values for values, defaults


GRADES = {"map": {"good": 1, "best": 2}, "otherwise": 0}


def test_values_are_mapped_and_an_empty_one_stays_empty(cups) -> None:
    fields = {"cup": "INTEGER!", "rank": ("INTEGER", {"sourceField": "grade", "mapped": GRADES})}
    assert made(cups, fields) == [(1, 1), (2, 0), (3, None), (4, 2)]
    assert same(
        cups,
        "select cup, case when grade is null then null when grade = 'good' then 1 when grade = "
        "'best' then 2 else 0 end from {{ ref('int_cups') }}",
    )


def test_values_that_the_table_works_out_are_mapped(cups) -> None:
    low = {"low": ("VARCHAR", {"expression": "lower(grade)"})}
    rank = {"rank": ("INTEGER", {"sourceField": "low", "mapped": GRADES})}
    fields = {"cup": "INTEGER!", **low, **rank}
    assert made(cups, fields) == [(1, "good", 1), (2, "bad", 0), (3, None, None), (4, "best", 2)]
    # A third step, over one that may stop the build, is for the model after this one.
    steps = {"step": ("INTEGER", {"sourceField": "rank", "mapped": {"map": {0: 0, 1: 1, 2: 1}}})}
    strict = {"rank": ("INTEGER", {"sourceField": "low",
              "mapped": {"map": {"good": 1, "bad": 0, "best": 2}}})}  # fmt: skip
    refused(cups, "rank: mapped takes the values of low, .*work low out in the model before",
            {**fields, **strict, **steps})  # fmt: skip
    refused(cups, "mapped reads low, which this table works out further down. Put low above rank",
            {"cup": "INTEGER!", **rank, **low})  # fmt: skip
    itself = {"rank": ("INTEGER", {"mapped": GRADES})}
    refused(
        cups, "neither int_cups nor this table has another column", {"cup": "INTEGER!", **itself}
    )
    # The source's column comes first, as in an expression.
    again = {"grade": ("VARCHAR", {"expression": "upper(src.grade)"})}
    fields = {
        "cup": "INTEGER!",
        **again,
        "rank": ("INTEGER", {"sourceField": "grade", "mapped": GRADES}),
    }
    assert made(cups, fields)[0] == (1, "GOOD", 1)


def test_a_value_that_is_not_mapped_stops_the_build(cups) -> None:
    given = {"sourceField": "grade", "mapped": {"map": {"good": 1, "best": 2}}}
    with pytest.raises(Exception, match="rank: a value of grade is not in mapped"):
        made(cups, {"cup": "INTEGER!", "rank": ("INTEGER", given)})


def test_a_mapped_value_that_becomes_empty_is_said(cups) -> None:
    given = {"sourceField": "grade", "mapped": {"map": {"good": 1}, "otherwise": None}}
    found = made(cups, {"cup": "INTEGER!", "rank": ("INTEGER", given)})
    assert found == [(1, 1), (2, None), (3, None), (4, None)]


def test_a_value_that_is_listed_may_become_empty_and_another_stops_the_build(cups) -> None:
    pairs = {"good": 1, "bad": None, "best": 2}
    rank = {"sourceField": "grade", "mapped": {"map": pairs}}
    fields = {"cup": "INTEGER!", "rank": ("INTEGER", rank)}
    assert made(cups, fields) == [(1, 1), (2, None), (3, None), (4, 2)]
    assert "then null" in built(cups, "int_made")
    del pairs["best"]
    with pytest.raises(Exception, match="rank: a value of grade is not in mapped"):
        made(cups, fields)
    pairs["best"] = 2
    refused(cups, "rank: mapped makes a value null, and the column is required", {
        "cup": "INTEGER!", "rank": ("INTEGER*", rank)})  # fmt: skip
    kept = ("INTEGER*", rank | {"default": 0})
    assert made(cups, {"cup": "INTEGER!", "rank": kept}) == [(1, 1), (2, 0), (3, 0), (4, 2)]


@pytest.mark.parametrize(
    ("column", "said"),
    [
        ({"mapped": {"map": {"good": "one"}}}, "'one' is no INTEGER"),
        ({"mapped": {"map": {"good": 1.5}}}, "1.5 is no INTEGER"),
        ({"mapped": {"map": {1: 1}}}, "1 is no VARCHAR; put it in quotes"),
        ({"mapped": {"map": {"worst": 1}, "otherwise": 0}}, "'worst' is no value of grade, by its"),
        ({"mapped": {"map": {"good": 1}}}, "grade may be 'bad', by its enum, and nothing says"),
        ({"mapped": GRADES, "enum": [1, 2]}, "mapped gives 0, which its enum does not list"),
        ({"mapped": {}}, "mapped is {map:"),
    ],
)
def test_a_map_with_a_gap_or_a_stranger_is_refused(cups, column, said) -> None:
    table(cups, "int_cups", {**CUPS, "grade": ("VARCHAR", {"enum": ["good", "bad", "best"]})})
    refused(cups, said, {"rank": ("INTEGER", {"sourceField": "grade", **column})})


def test_a_default_is_a_fixed_value_another_column_or_the_first_that_is_there(cups) -> None:
    fields = {
        "cup": "INTEGER!",
        "grade": ("VARCHAR", {"default": "none"}),
        "is_big": ("BOOLEAN", {"default": {"column": "is_hot"}}),
        "price": ("DECIMAL(9, 2)", {"default": [{"column": "cup"}, 0]}),
        "notes": ("VARCHAR[]", {"default": []}),
        "is_hot": ("BOOLEAN", {"default": False}),
    }
    assert made(cups, fields)[1:3] == [
        (2, "bad", False, 3, [], True),
        (3, "none", False, 3, [], False),
    ]
    assert same(
        cups,
        "select cup, coalesce(grade, 'none'), coalesce(is_big, is_hot), coalesce(price, cup, 0), "
        "coalesce(notes, []), coalesce(is_hot, false) from {{ ref('int_cups') }}",
    )


def test_a_default_may_come_from_a_table_that_is_joined(cups) -> None:
    table(cups, "int_shops", {"shop": "VARCHAR!", "price": "DECIMAL(9, 2)"})
    table(cups, "int_cups", {**CUPS, "shop": ("VARCHAR*", {"to": "int_shops.shop"})})
    usual = {"default": [{"from": "int_shops.price"}, 0]}
    fields = {"cup": "INTEGER!", "price": ("DECIMAL(9, 2)", usual)}
    shops = {"int_shops": "('a', 2.50), ('b', 9)) t(shop, price)"}
    assert made(cups, fields, shops) == [(1, 2), (2, 3), (3, 2.5), (4, 5)]


def test_a_figure_of_no_rows_takes_its_default(cups) -> None:
    asked = {"measure": {"sum": "price", "where": ["is_hot"]}, "default": 0}
    fields = {"shop": "VARCHAR!", "paid": ("DOUBLE", asked)}
    assert made(cups, fields, grain=["shop"]) == [("a", 5), ("b", 0)]


@pytest.mark.parametrize(
    ("kind", "default", "said"),
    [
        ("INTEGER", "none", "'none' is no INTEGER"),
        ("VARCHAR", False, "False is no VARCHAR; put it in quotes"),
        ("VARCHAR", ["none", {"column": "shop"}], "a fixed value stands last"),
        ("VARCHAR", {"columns": "shop"}, "default is a fixed value"),
        ("VARCHAR", {"column": "nope"}, "no column nope"),
        ("DATE", "2026-02-30", "'2026-02-30' is no DATE"),
    ],
)
def test_a_default_that_is_no_such_value_is_refused(cups, kind, default, said) -> None:
    source = {"DATE": "day", "INTEGER": "cup"}.get(kind, "grade")
    refused(cups, said, {"x": (kind, {"sourceField": source, "default": default})})


# ------------------------------------------------------------------ whether a row matches


OPEN = {"int_open": "('a', date '2026-01-01'), ('b', date '2026-01-02')) t(shop, day)"}


@pytest.fixture
def opened(cups):
    table(cups, "int_open", {"shop": "VARCHAR!", "day": "DATE!"})
    return cups


@pytest.mark.parametrize(("rows", "found"), [("keep", [1, 2, 4]), ("drop", [3])])
def test_rows_are_kept_or_dropped_by_whether_one_matches(opened, rows, found) -> None:
    asked = {"model": "int_open", "on": {"shop": "shop", "day": "day"}, "rows": rows}
    kept = made(opened, {"cup": "INTEGER!"}, OPEN, matching=[asked])
    assert [cup for (cup,) in kept] == found
    both = made(opened, {"cup": "INTEGER!"}, OPEN, matching=[asked], filter="cup = 1 OR cup = 3")
    assert [cup for (cup,) in both] == [cup for cup in found if cup in (1, 3)]


def test_a_column_says_whether_a_row_matches(opened) -> None:
    asked = {"model": "int_open", "on": {"shop": "shop", "day": "day"}}
    fields = {"cup": "INTEGER!", "was_open": ("BOOLEAN*", {"matching": asked})}
    assert made(opened, fields, OPEN) == [(1, True), (2, True), (3, False), (4, True)]


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        ({"on": {"shop": "cup"}, "rows": "keep"}, "int_cups.cup, a INTEGER, with int_open.shop"),
        ({"on": {"shop": "shop"}, "rows": "some"}, "rows is keep, for those that match, or drop"),
        ({"on": {"shop": "shop"}}, "matching is {model"),
        ({"on": {"shop": "nope"}, "rows": "keep"}, "no column nope"),
        ({"on": {"cup": "shop"}, "rows": "keep"}, "of int_open on the left: write shop: cup"),
    ],
)
def test_a_match_that_could_mean_either_is_refused(opened, asked, said) -> None:
    refused(opened, said, {"cup": "INTEGER!"}, matching=[{"model": "int_open", **asked}])


_SOLD = "('a', true, false), ('a', true, null), ('b', true, true), ('c', false, false)) t"
SALES = {"int_sales": _SOLD + "(shop, is_open, is_old)"}
OF_SALES = {"model": "int_sales", "on": {"shop": "shop"}}


@pytest.mark.parametrize(
    ("where", "found"),
    [
        (["is_open", "not is_old"], {"a": True, "b": False}),
        (["is_open"], {"a": True, "b": True}),
        ("is_old", {"a": False, "b": True}),
        (["not is_open"], {"a": False, "b": False}),
    ],
)
def test_only_the_rows_count_that_where_names(cups, where, found) -> None:
    table(cups, "int_sales", {"shop": "VARCHAR*", "is_open": "BOOLEAN", "is_old": "BOOLEAN"})
    asked = OF_SALES | {"where": where}
    sold = ("BOOLEAN*", {"matching": asked})
    fields = {"cup": "INTEGER!", "shop": "VARCHAR*", "sold": sold}
    rows = made(cups, fields, SALES)
    assert {shop: held for _, shop, held in rows} == found
    # What is read again is worked out by a join.
    fields["unsold"] = ("BOOLEAN", {"expression": "not sold"})
    assert made(cups, fields, SALES) == [(*row, not row[2]) for row in rows]
    kept = made(cups, {"cup": "INTEGER!", "shop": "VARCHAR*"}, SALES,
                matching=[asked | {"rows": "keep"}])  # fmt: skip
    assert {shop for _, shop in kept} == {shop for shop, held in found.items() if held}


@pytest.mark.parametrize(
    ("where", "said"),
    [
        (["shop"], "true or false, and int_sales.shop is a VARCHAR"),
        (["is_new"], "int_sales has no column is_new"),
        ([], "where lists columns"),
        ({"is_open": True}, "where lists columns"),
    ],
)
def test_where_of_a_matching_names_true_or_false_columns(cups, where, said) -> None:
    table(cups, "int_sales", {"shop": "VARCHAR*", "is_open": "BOOLEAN"})
    asked = OF_SALES | {"where": where, "rows": "keep"}
    refused(cups, said, {"cup": "INTEGER!"}, matching=[asked])


# ---------------------------------------------------------------------- what a row is


def test_a_list_gives_a_row_for_each_element_and_its_place(cups) -> None:
    fields = {"cup": "INTEGER!", "place": "INTEGER!", "note": "VARCHAR"}
    spread = {"of": "notes", "element": "note", "position": "place"}
    assert made(cups, fields, elements=spread) == [
        (1, 1, "sour"),
        (1, 2, "sweet"),
        (4, 1, "sour"),
        (4, 2, None),
        (4, 3, "sour"),
    ]


def test_the_place_alone_is_enough_to_read_the_element(cups) -> None:
    spread = {"of": "notes", "position": "place"}
    said = ("VARCHAR", {"expression": "upper(notes[place])"})
    fields = {"cup": "INTEGER!", "place": "INTEGER!", "said": said}
    assert made(cups, fields, elements=spread) == [
        (1, 1, "SOUR"), (1, 2, "SWEET"), (4, 1, "SOUR"), (4, 2, None), (4, 3, "SOUR")
    ]  # fmt: skip
    refused(cups, "int_cups.grade is VARCHAR, which is no list", fields,
            elements={"of": "grade", "position": "place"})  # fmt: skip
    refused(cups, "with element: <a column of this table>, position: .*, or both", fields,
            elements={"of": "notes"})  # fmt: skip


def test_an_element_of_another_type_is_refused(cups) -> None:
    spread = {"of": "notes", "element": "note"}
    refused(cups, "note is INTEGER, and an element of", {"note": "INTEGER"}, elements=spread)
    filled = {"note": ("VARCHAR", {"default": "x"})}
    refused(cups, "elements fills note, so no other", filled, elements=spread)


def ranked(*order) -> dict:
    return {"key": ["shop"], "order": list(order)}


GRADE = {"column": "grade", "ranking": ["best", "good"]}


@pytest.mark.parametrize(
    ("order", "found"),
    [
        ([GRADE, "cup desc"], [("a", 1), ("b", 4)]),
        (["day desc", GRADE, "cup"], [("a", 3), ("b", 4)]),
        (["price desc nulls last", "cup"], [("a", 2), ("b", 4)]),
    ],
)
def test_the_first_of_a_key_by_rank_and_order(cups, order, found) -> None:
    fields = {"shop": "VARCHAR!", "cup": "INTEGER"}
    assert made(cups, fields, latest=ranked(*order)) == found


def test_an_order_of_latest_that_can_tie_is_refused(cups) -> None:
    fields = {"shop": "VARCHAR!", "cup": "INTEGER"}
    refused(cups, "Add cup to order, which completes", fields, latest=ranked(GRADE, "day desc"))
    # A rank says two values apart, not two rows.
    by_rank = {"column": "cup", "ranking": [2]}
    refused(cups, "Add cup to order", fields, latest=ranked("day desc", by_rank))


BEANS = "('x', 9, date '2026-01-09')) t(maker, bag, sold_on)"


def stacked(shop, **more) -> list[tuple]:
    table(shop, "int_beans", {"maker": "VARCHAR*", "bag": "INTEGER!", "sold_on": "DATE*"})
    fields = {"kind": "VARCHAR!", "id": "INTEGER!", "day": "DATE", "price": "DOUBLE"}
    listed = [
        {"model": "int_cups", "columns": {"id": "cup"}, "values": {"kind": "cup"}},
        {"model": "int_beans", "columns": {"id": "bag", "day": "sold_on"},
         "values": {"kind": "bean", "price": None}} | more,
    ]  # fmt: skip
    return made(shop, fields, {"int_beans": BEANS}, source=listed)


def test_rows_of_several_models_stand_one_below_the_other(cups) -> None:
    found = stacked(cups)
    assert found[0] == ("bean", 9, date(2026, 1, 9), None) and len(found) == 5
    assert found[1] == ("cup", 1, date(2026, 1, 1), 2)


@pytest.mark.parametrize(
    ("more", "said"),
    [
        ({"values": {"kind": "bean"}}, "int_beans: price: int_beans has no column price. Name the"),
        ({"columns": {"id": "bag", "nope": "bag"}}, "names nope, which is no column of this"),
        ({"values": {"kind": 1, "price": None}}, "1 is no VARCHAR"),
        ({"values": {"kind": "bean", "price": None, "id": 1}}, "id is a column or a value"),
        ({"rows": "all"}, "each source of a list is"),
    ],
)
def test_a_source_that_lacks_a_column_says_what_stands_there(cups, more, said) -> None:
    with pytest.raises(ContractError, match=said):
        stacked(cups, **more)


def test_a_table_of_several_sources_does_nothing_else(cups) -> None:
    both = [{"model": "int_cups"}, {"model": "int_cups"}]
    refused(cups, "filter: a table of several sources only", {"cup": "INTEGER"}, source=both,
            filter="cup = 1")  # fmt: skip


def test_two_words_for_one_column_or_one_table_are_refused(cups) -> None:
    two = {"expression": "cup", "mapped": {"map": {1: 1}}}
    refused(cups, "expression and mapped each say what it holds", {"cup": ("INTEGER", two)})
    spread = {"of": "notes", "element": "grade"}
    fields = {"shop": "VARCHAR!", "grade": "VARCHAR"}
    refused(cups, "elements and grain both decide the rows", fields, grain=["shop"],
            elements=spread)  # fmt: skip


def test_the_layers_hold_every_model_that_a_word_names(opened) -> None:
    """A `matching` against a mart reads out of order as much as a source would."""
    asked = [{"model": "fct_daily_sales", "on": {"day": "ordered_on"}, "rows": "keep"}]
    table(opened, "int_made", {"cup": "INTEGER!"}, source="int_cups", matching=asked)
    with pytest.raises(ContractError, match=r"int_made \(intermediate\) reads fct_daily_sales"):
        opened.generate()


def test_a_derived_output_is_not_followed_through_several_sources(cups) -> None:
    both = [{"model": "int_cups"}, {"model": "int_cups"}]
    table(cups, "int_both", {"cup": "INTEGER!", "shop": "VARCHAR*"}, source=both)
    fields = {"shop": "VARCHAR!", "n": ("BIGINT", {"measure": {"count": "rows"}})}
    asked = {"reason": "counts of cups", "reviewed": "2026-01-02", "minimumRows": 10}
    table(cups, "fct_made", fields, source="int_both", grain=["shop"], derivedOutput=asked,
          layer="marts")  # fmt: skip
    with pytest.raises(ValueError, match="not followed through int_both"):
        cups.generate()


# ------------------------------------------------- columns that take a row by one order

# Two orders of one day, changed at the same time, as rows of int_placed.
PLACED, SHIPPED = "('A1', 1, 'placed', 20.00, 17)", "('B1', 1, 'shipped', 10.00, 17)"
ORDERS = {"id": "VARCHAR!", "day": "INTEGER*", "status": "VARCHAR", "amount": "DOUBLE"}
ORDERS |= {"seen": "INTEGER*", "is_paid": "BOOLEAN"}


def rolled(shop, figures: dict, rows: list[str], **customs) -> list[tuple]:
    """A row of each day of int_placed, whose columns are `figures`."""
    table(shop, "int_placed", ORDERS)
    fields = {"day": "INTEGER!"}
    for name, given in figures.items():
        fields[name] = (ORDERS.get(given[next(iter(given))], "VARCHAR"), {"measure": given})
    listed = ", ".join(row[:-1] + ", NULL)" if row.count(",") == 4 else row for row in rows)
    values = {"int_placed": f"{listed}) t(id, day, status, amount, seen, is_paid)"}
    return made(shop, fields, values, **({"source": "int_placed", "grain": ["day"]} | customs))


def both(figure: str, by: list[str] | None = None, **more) -> dict:
    """status and amount, taken by one order."""
    by = by or ["seen"]
    return {n: {figure: n, "by": by, **more} for n in ("status", "amount")}


@pytest.mark.parametrize("rows", [[PLACED, SHIPPED], [SHIPPED, PLACED]])
@pytest.mark.parametrize("figure", ["last", "first"])
def test_rows_that_tie_and_differ_give_no_row(cups, figure, rows) -> None:
    said = (
        rf"int_made: status and amount take the {figure} row by seen\. Rows of int_placed of one "
        rf"day tie there and differ in status, amount, .* which is {figure}, such as id\."
    )
    with pytest.raises(duckdb.Error, match=said):
        rolled(cups, both(figure), rows)


# An empty value is a value: the row that holds it is another than the one that holds none.
@pytest.mark.parametrize("figure", ["last", "first"])
@pytest.mark.parametrize(
    ("other", "agrees"),
    [
        ("('B1', 1, 'placed', 20.00, 17)", True),
        ("('B1', 1, 'placed', NULL, 17)", False),
        ("('B1', 1, NULL, 20.00, 17)", False),
    ],
)
def test_rows_that_tie_and_agree_are_one_answer(cups, figure, other, agrees) -> None:
    if not agrees:
        with pytest.raises(duckdb.Error, match="differ in status, amount"):
            rolled(cups, both(figure), [PLACED, other])
        return
    assert rolled(cups, both(figure), [PLACED, other]) == [(1, "placed", 20.0)]
    empty = ["('A1', 1, NULL, 20.00, 17)", "('B1', 1, NULL, 20.00, 17)"]
    assert rolled(cups, both(figure), empty) == [(1, None, 20.0)]


def test_where_says_which_rows_have_to_agree(cups) -> None:
    paid = ["('A1', 1, 'placed', 20.00, 17, true)", "('B1', 1, 'shipped', 10.00, 17, false)"]
    # The rows that `where` leaves out tie with none.
    assert rolled(cups, both("last", where=["is_paid"]), paid) == [(1, "placed", 20.0)]
    unpaid = [row.replace("false", "true") for row in paid]
    for where in (["is_paid"], {"day": 1}):
        with pytest.raises(duckdb.Error, match="differ in status, amount"):
            rolled(cups, both("last", where=where), unpaid)


def _own(figure: str, **columns: str) -> dict:
    """Each column by `seen`, of the rows where it is not empty."""
    return {n: {figure: of, "by": ["seen"], "where": [f"has {of}"]} for n, of in columns.items()}


def held_as(number: int, seen: int, status: str, amount: str) -> str:
    return f"('{number}', 1, {status}, {amount}, {seen})"


# What two rows of one day hold as status and amount, and when each was seen.
TIES = {
    "both differ": ([("'b'", "10.00", 17), ("'a'", "20.00", 17)], None, None),
    "one differs": ([("'b'", "10.00", 17), ("'a'", "10.00", 17)], ("b", 10.0), ("a", 10.0)),
    "one row holds both": ([("'b'", "20.00", 17), ("'a'", "10.00", 17)], ("b", 20.0), ("a", 10.0)),
    "gaps filled": ([("'a'", "NULL", 17), ("NULL", "20.00", 17)], ("a", 20.0), ("a", 20.0)),
    "a gap and a row": ([("'b'", "NULL", 17), ("'a'", "10.00", 17)], ("b", 10.0), ("a", 10.0)),
    "other places": ([("'b'", "10.00", 16), ("'a'", "20.00", 17)], ("a", 20.0), ("b", 10.0)),
}


@pytest.mark.parametrize("turned", [1, -1], ids=["as sent", "turned round"])
@pytest.mark.parametrize("figure", ["last", "first"])
@pytest.mark.parametrize("case", TIES)
def test_columns_that_skip_their_own_empty_values_make_no_row_of_two(
    cups, case, figure, turned
) -> None:
    sent, last, first = TIES[case]
    rows = [held_as(n, seen, status, amount) for n, (status, amount, seen) in enumerate(sent)]
    rows = rows[::turned]
    figures = _own(figure, status="status", amount="amount")
    if case == "both differ":
        said = rf"status and amount take the {figure} row by seen\. .* tie there, and no one"
        with pytest.raises(duckdb.Error, match=said):
            rolled(cups, figures, rows)
        return
    assert rolled(cups, figures, rows) == [(1, *(last if figure == "last" else first))]


@pytest.mark.parametrize("turned", [1, -1], ids=["as sent", "turned round"])
def test_three_columns_whose_gaps_hide_two_rows_that_differ_are_held(cups, turned) -> None:
    """Each two of the rows fill each other's gaps, and no order of all three gives the taken."""
    rows = [
        "('x', 1, 'b', 1.00, 17, NULL)",
        "('y', 1, NULL, 2.00, 17, false)",
        "('z', 1, 'a', NULL, 17, true)",
    ][::turned]
    figures = _own("last", status="status", amount="amount", is_paid="is_paid")
    with pytest.raises(duckdb.Error, match="status and amount and is_paid take the last row"):
        rolled(cups, figures, rows)


@pytest.mark.parametrize(
    "figures",
    [
        # The whole key of int_placed is in the order.
        both("last", ["seen", "id"]),
        # One column alone, or beside the column that the order goes by.
        {"status": {"last": "status", "by": ["seen"]}, "seen": {"last": "seen", "by": ["seen"]}},
        # Other orders, and the other end of one.
        {
            "status": {"last": "status", "by": ["seen"]},
            "amount": {"first": "amount", "by": ["seen"]},
        },
        {"status": {"last": "status", "by": ["seen"]}, "amount": {"last": "amount", "by": ["day"]}},
    ],
)
def test_an_order_that_asks_nothing_leaves_the_sql_as_it_was(cups, figures) -> None:
    rolled(cups, figures, [PLACED, SHIPPED])
    sql = built(cups, "int_made")
    assert "having" not in sql and "error(" not in sql


def test_a_key_that_the_grain_holds_a_part_of_can_not_tie(cups) -> None:
    table(cups, "int_cups", {**CUPS, "cup": "INTEGER!", "shop": "VARCHAR!"})
    figures = {n: ("VARCHAR", {"measure": {"last": n, "by": ["cup"]}}) for n in ("grade", "day")}
    figures["day"] = ("DATE", figures["day"][1])
    made(cups, {"shop": "VARCHAR!", **figures}, grain=["shop"])
    assert "having" not in built(cups, "int_made")


def test_a_served_view_that_asks_for_ties_is_stored(shop) -> None:
    """A view is asked only of the rows that are read, which may be after its build."""
    shop.edit("covenant.yaml", lambda d: d["layers"]["marts"].update(materialized="view"))
    fields = {"ordered_on": "DATE!", "status": ("VARCHAR", {"measure": LAST_STATUS})}
    figure = {"last": "amount", "by": ["updated_at"]}
    fields["amount"] = ("DECIMAL(18, 2)", {"measure": figure})
    told = {"source": "stg_orders", "grain": ["ordered_on"], "layer": "marts"}
    table(shop, "fct_last", fields, **told)
    shop.sync()
    (written,) = shop.root.rglob("fct_last.yml")
    assert yaml.safe_load(written.read_text())["models"][0]["config"]["materialized"] == "table"


LAST_STATUS = {"last": "status", "by": ["updated_at"]}


@pytest.mark.parametrize("rows", [[PLACED, SHIPPED], [SHIPPED, PLACED]])
@pytest.mark.parametrize(
    ("figure", "expected"), [("first", (1, "placed", 20.0)), ("last", (1, "shipped", 10.0))]
)
@pytest.mark.parametrize("amount_only", [True, False])
def test_adding_id_to_by_picks_the_same_order_for_each_value(
    cups, rows, figure, expected, amount_only
) -> None:
    figures = both(figure, ["seen", "id"])
    if amount_only:
        del figures["status"]
        expected = (expected[0], expected[2])
    assert rolled(cups, figures, rows) == [expected]
