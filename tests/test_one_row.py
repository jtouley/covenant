"""`grain: []` is one row of a whole table, and `on: {}` reaches it. `latest` without a key in the
source, and `asofJoin` either way, against rows whose answer is known."""

from datetime import date

import duckdb
import pytest
from conftest import columns
from models import made, table

from covenant.contracts import ContractError
from covenant.guard import ContractSqlRefused
from covenant.quality import checks

TOTAL = {
    "cups": ("BIGINT", {"measure": {"count": "rows"}}),
    "paid": ("DECIMAL(9, 2)", {"measure": {"sum": "price"}, "default": 0}),
    "last_day": ("DATE", {"measure": {"max": "day"}}),
}


def refused(shop, said: str, fields: dict, **customs) -> None:
    with pytest.raises((ContractError, ContractSqlRefused), match=said):
        made(shop, fields, **customs)


# ------------------------------------------------------------- one row for the whole table

NONE = {"int_cups": "(1, 'a', date '2026-01-01', 'x', 1.0, true, true, ['a'])) "
        "t(cup, shop, day, grade, price, is_hot, is_big, notes) where false"}  # fmt: skip


def test_an_empty_grain_is_one_row_also_of_no_rows(cups) -> None:
    assert made(cups, TOTAL, grain=[]) == [(4, 10, date(2026, 1, 3))]
    assert made(cups, TOTAL, NONE, grain=[]) == [(0, 0, None)]


@pytest.mark.parametrize("field", ["VARCHAR", ("VARCHAR", {"expression": "upper(shop)"})])
def test_a_plain_column_has_no_one_value_in_it(cups, field) -> None:
    refused(cups, "shop", TOTAL | {"shop": field}, grain=[])


def test_a_table_of_fixed_values_would_be_a_row_for_each_row(cups) -> None:
    fixed = {"said": ("VARCHAR", {"expression": "'yes'"})}
    refused(cups, "a figure over all rows", fixed, grain=[])


def test_each_row_reaches_the_one_row(cups) -> None:
    table(cups, "int_run", TOTAL, source="int_cups", grain=[])
    run_ = {"joins": {"run": {"model": "int_run", "on": {}}}}
    fields = {"cup": "INTEGER!", "last_day": ("DATE", {"from": "run.last_day"}),
              "is_last": ("BOOLEAN", {"expression": "day = run.last_day"})}  # fmt: skip
    one = {"int_run": "(4, 10, date '2026-01-03')) t(cups, paid, last_day)"}
    day = date(2026, 1, 3)
    assert made(cups, fields, one, **run_) == [
        (1, day, False), (2, day, False), (3, day, True), (4, day, False)]  # fmt: skip
    # `keep` may have taken the row out: no cup is lost with it.
    none = {"int_run": one["int_run"] + " where false"}
    assert made(cups, fields, none, **run_) == [(n, None, None) for n in (1, 2, 3, 4)]


def test_only_a_table_of_one_row_is_joined_by_nothing(cups) -> None:
    table(cups, "int_shops", {"shop": "VARCHAR!", "name": "VARCHAR"})
    fields = {"cup": "INTEGER!", "name": ("VARCHAR", {"from": "of.name"})}
    refused(cups, "int_shops is none", fields, joins={"of": {"model": "int_shops", "on": {}}})
    table(cups, "int_run", TOTAL, source="int_cups", grain=[])
    fields = {"cup": "INTEGER!", "last_day": ("DATE", {"from": "of.last_day"})}
    by = {"of": {"model": "int_run", "on": {"last_day": "day"}}}
    refused(cups, "int_run is one", fields, joins=by)
    table(cups, "int_made", fields | {"last_day": ("DATE", {"from": "int_run.last_day"})},
          source="int_cups")  # fmt: skip
    with pytest.raises(ContractError, match=r"on: \{\}"):
        cups.generate()


def test_keep_may_take_the_one_row_out(cups) -> None:
    fields = {**TOTAL, "is_many": ("BOOLEAN", {"expression": "count(*) > 100"})}
    assert made(cups, fields, grain=[], keep=["is_many"]) == []


# --------------------------------------------------------- the latest of a source without a key

SAID = {"shop": "VARCHAR*", "day": "DATE", "grade": "VARCHAR", "price": "INTEGER"}
OF_SHOP = {"key": ["shop"], "order": ["day desc"]}
HELD = {"shop": "VARCHAR!", "grade": "VARCHAR"}


def said(*rows: tuple) -> dict[str, str]:
    listed = ", ".join(f"({s}, date '2026-01-0{d}', '{g}', {p})" for s, d, g, p in rows)
    return {"int_said": f"{listed}) t(shop, day, grade, price)"}


@pytest.fixture
def without_key(cups):
    table(cups, "int_said", SAID)
    return cups


def test_the_latest_row_of_a_source_without_a_key(without_key) -> None:
    rows = said(("'a'", 1, "old", 1), ("'a'", 2, "new", 2), ("'b'", 1, "only", 3))
    found = made(without_key, HELD, rows, source="int_said", latest=OF_SHOP)
    assert found == [("a", "new"), ("b", "only")]


def test_rows_that_tie_and_are_the_same_here_are_one(without_key) -> None:
    rows = said(("'a'", 2, "new", 1), ("'a'", 2, "new", 2), ("'a'", 1, "old", 3))
    assert made(without_key, HELD, rows, source="int_said", latest=OF_SHOP) == [("a", "new")]


def test_rows_that_tie_and_differ_stop_the_build(without_key) -> None:
    rows = said(("'a'", 2, "new", 1), ("'a'", 2, "other", 2), ("'b'", 1, "only", 3))
    found = made(without_key, HELD, rows, source="int_said", latest=OF_SHOP)
    assert found == [("a", "new"), ("a", "other"), ("b", "only")]
    tables = without_key.tables
    listed = checks(tables["int_made"], tables, promises=True)
    (key,) = [c for c in listed if c.name == "unique_key"]
    assert key.severity == "error"
    assert "tie" in key.description
    con = duckdb.connect()
    con.execute("create table held as from (values ('a', 1), ('a', 2), ('b', 1)) t(shop, n)")
    assert con.execute(key.query.replace("{object}", "held")).fetchall() == [(1,)]


def test_a_part_that_may_be_empty_is_one_group(without_key) -> None:
    table(without_key, "int_said", SAID | {"shop": "VARCHAR"})
    rows = said(("null", 1, "old", 1), ("null", 2, "new", 2), ("'b'", 1, "only", 3))
    may = {"shop": ("VARCHAR!", {"keyMayBeEmpty": "some are filed before the shop is known"}),
           "grade": "VARCHAR"}  # fmt: skip
    asked = {"source": "int_said", "latest": OF_SHOP}
    assert made(without_key, may, rows, **asked) == [("b", "only"), (None, "new")]
    refused(without_key, "keyMayBeEmpty", {"shop": "VARCHAR", "grade": "VARCHAR"}, **asked)


@pytest.mark.parametrize(
    ("fields", "more"),
    [
        ({"shop": "VARCHAR", "grade": "VARCHAR"}, {}),
        ({"shop": "VARCHAR!", "grade": "VARCHAR!"}, {}),
        ({"grade": "VARCHAR!"}, {}),
        (HELD, {"promises": {"primaryKey": {"severity": "warning", "reason": "some repeat"}}}),
    ],
)
def test_a_tie_that_no_key_would_tell_is_refused(without_key, fields, more) -> None:
    refused(without_key, "can tie", fields, source="int_said", latest=OF_SHOP, **more)


def test_the_order_may_be_worked_out_here(cups) -> None:
    fields = {"shop": "VARCHAR!", "cup": "INTEGER*",
              "rank": ("INTEGER", {"sourceField": "grade", "mapped": {
                  "map": {"best": 3, "good": 2, "bad": 1}, "otherwise": 0}})}  # fmt: skip
    order = {"key": ["shop"], "order": ["rank desc nulls last", "cup desc"]}
    assert made(cups, fields, latest=order) == [("a", 1, 2), ("b", 4, 3)]
    fields["rank"] = ("INTEGER", {"expression": "row_number() over (order by cup)"})
    refused(cups, "looks along|window", fields, latest=order)


# ----------------------------------------------------------------- the nearest row of a date

TAKEN = {"cup": "INTEGER!", "price": ("INTEGER", {"from": "int_prices.price"})}
PRICES = ("('a', date '2025-12-31', 1), ('a', date '2026-01-01', 2), ('a', date '2026-01-02', 3), "
          "('b', date '2026-01-03', 4)) t(shop, since, price)")  # fmt: skip


@pytest.mark.parametrize(
    ("word", "found"),
    [
        ("after", [3, 3, None, 4]),
        ("on_or_after", [2, 2, None, 4]),
        ("before", [1, 1, 3, None]),
        ("on_or_before", [2, 2, 3, None]),
    ],
)
def test_the_nearest_row_before_or_after(cups, word, found) -> None:
    table(cups, "int_prices", {"shop": "VARCHAR!", "since": "DATE!", "price": "INTEGER"})
    way = {"model": "int_prices", "equal": ["shop"], word: "day", "key": "since"}
    rows, all_ = {"int_prices": PRICES}, list(enumerate(found, 1))
    assert made(cups, TAKEN, rows, asofJoin={**way, "unmatched": "keep"}) == all_
    there = [(cup, price) for cup, price in all_ if price is not None]
    assert made(cups, TAKEN, rows, asofJoin={**way, "unmatched": "drop"}) == there
    if word == "on_or_after":
        refused(cups, "lint --fix contracts", TAKEN, asofJoin=way)
    else:
        assert made(cups, TAKEN, rows, asofJoin=way) == all_


def test_a_model_of_one_row_for_each_date_needs_nothing_equal(cups) -> None:
    table(cups, "int_prices", {"since": "DATE!", "price": "INTEGER"})
    way = {"model": "int_prices", "equal": [], "on_or_before": "day", "key": "since"}
    rows = {"int_prices": "(date '2026-01-02', 7), (date '2026-01-03', 9)) t(since, price)"}
    assert made(cups, TAKEN, rows, asofJoin=way) == [(1, None), (2, None), (3, 9), (4, 7)]


@pytest.mark.parametrize(
    "wrong", [{"after": "day", "before": "day"}, {}, {"after": "day", "unmatched": "later"}]
)
def test_an_asof_join_says_one_way(cups, wrong) -> None:
    table(cups, "int_prices", {"since": "DATE!", "price": "INTEGER"})
    refused(cups, "asofJoin is", TAKEN, asofJoin={"model": "int_prices", "equal": [],
                                                  "key": "since", **wrong})  # fmt: skip


# ------------------------------------------------------------- what covenant checks of a grain


def grain_check(shop, fields: dict, **customs):
    """The check of a table's grain, and what it measures on rows that a contract can't make."""
    table(shop, "int_made", fields, source="int_cups", **customs)
    tables = shop.tables
    listed = [c for c in checks(tables["int_made"], tables) if c.name.startswith("one_row")]
    con = duckdb.connect()

    def measured(rows: str) -> list[float]:
        con.execute(f"create or replace table made as select * from {rows}")
        return [con.execute(c.query.replace("{object}", "made")).fetchone()[0] for c in listed]

    return listed, measured


def test_one_row_of_the_whole_source_is_checked_by_itself(cups) -> None:
    (check,), measured = grain_check(cups, TOTAL, grain=[])
    assert (check.name, check.severity, check.condition) == ("one_row", "error", "value = 0.0")
    assert [measured(f"range({n})") for n in (1, 0, 3)] == [[0], [1], [2]]
    assert "odcs__int_made__one_row" in str(cups.generate())


def test_one_that_keep_may_take_out_is_one_row_at_most(cups) -> None:
    fields = {**TOTAL, "is_many": ("BOOLEAN", {"expression": "count(*) > 100"})}
    _, measured = grain_check(cups, fields, grain=[], keep=["is_many"])
    assert [measured(f"range({n})") for n in (1, 0, 3)] == [[0], [0], [2]]


CUPS = {"measure": {"count": "rows"}}
OF_SHOP_AND_DAY = {"shop": "VARCHAR", "day": "DATE", "cups": ("BIGINT", CUPS)}


@pytest.mark.parametrize("key", [(), ("cups",)])
def test_a_grain_that_no_key_holds_is_checked_by_itself(cups, key) -> None:
    fields = {**OF_SHOP_AND_DAY, "cups": ("BIGINT!" if key else "BIGINT", CUPS)}
    (check,), measured = grain_check(cups, fields, grain=["shop", "day"])
    assert check.name == "one_row_per_grain"
    one = "(values ('a', 1, 5), ('a', 2, 5), (null, 1, 5)"
    assert measured(f"{one}) t(shop, day, cups)") == [0]
    # An empty value is one of its values, as it is to group by.
    assert measured(f"{one}, ('a', 1, 6), (null, 1, 6)) t(shop, day, cups)") == [2]


@pytest.mark.parametrize("key", [("shop",), ("shop", "day")])
def test_a_key_of_the_grain_asks_more_already(cups, key) -> None:
    fields = {**OF_SHOP_AND_DAY, **{name: f"{OF_SHOP_AND_DAY[name]}!" for name in key}}
    assert grain_check(cups, fields, grain=["shop", "day"])[0] == []


def test_a_rule_that_says_it_again_is_named(cups) -> None:
    table(cups, "int_made", TOTAL, source="int_cups", grain=[])
    said = {"name": "one_row", "metric": "rowCount", "mustBe": 1, "dimension": "coverage"}
    cups.edit("contracts/models/int_made.odcs.yaml",
              lambda d: d["schema"][0].update(quality=[said]))  # fmt: skip
    with pytest.raises(ContractError, match="covenant writes the check one_row itself"):
        cups.generate()


# ------------------------------------------------------- the nearest row, more than once

SPANS = {"first": "INTEGER!", "last": ("INTEGER*", {}), "word": "VARCHAR"}
ROWS_OF_SPANS = "(1, 2, 'low'), (4, 4, 'mid'), (6, 9, null)) t(first, last, word)"
FROM_LAST = {"model": "int_spans", "equal": [], "on_or_before": "cup", "key": "first"}
TO_FIRST = {"model": "int_spans", "equal": [], "on_or_after": "cup", "key": "last"}
BOTH = {"at_or_before": FROM_LAST, "at_or_after": TO_FIRST | {"unmatched": "keep"}}


def spans(cups, unique: object = True, **more: object) -> None:
    """Spans of cups, of which none reaches into another: so its last cup is as good a key."""
    table(cups, "int_spans", SPANS)

    def change(d) -> None:
        columns(d)["last"].update(unique=unique, **more)

    cups.edit("contracts/models/int_spans.odcs.yaml", change)


def test_a_table_takes_the_nearest_row_from_both_sides(cups) -> None:
    """Both are the same span where the cup lies in one, and two others where it lies in none."""
    spans(cups)
    fields = {
        "cup": "INTEGER!",
        "before": ("VARCHAR", {"from": "at_or_before.word"}),
        "inside": ("BOOLEAN", {"expression": "at_or_before.first = at_or_after.first"}),
        "until": ("INTEGER", {"from": "at_or_after.last"}),
    }
    rows = {"int_spans": ROWS_OF_SPANS}
    found = [(1, "low", True, 2), (2, "low", True, 2), (3, "low", False, 4), (4, "mid", True, 4)]
    assert made(cups, fields, rows, joins=BOTH) == found
    # A row that one of them leaves out is out, whatever the other finds.
    short = {"int_spans": "(2, 3, 'low')) t(first, last, word)"}
    dropped = {**BOTH, "at_or_before": FROM_LAST | {"unmatched": "drop"}}
    assert made(cups, fields, short, joins=dropped) == [
        (2, "low", True, 3), (3, "low", True, 3), (4, "low", None, None),
    ]  # fmt: skip


def test_the_nearest_rows_are_found_before_the_latest_row_is_taken(cups) -> None:
    spans(cups)
    fields = {"shop": "VARCHAR!", "cup": "INTEGER", "of": ("VARCHAR", {"from": "at_or_after.word"})}
    way = {"at_or_after": TO_FIRST | {"unmatched": "drop"}}
    rows = {"int_spans": "(1, 2, 'low')) t(first, last, word)"}  # cups 3 and 4 find none
    latest = {"key": ["shop"], "order": ["cup desc"]}
    assert made(cups, fields, rows, joins=way, latest=latest) == [("a", 2, "low")]


@pytest.mark.parametrize(
    ("promise", "said"),
    [
        ({"unique": False}, r"at_or_after takes one row of int_spans by its whole primary key"),
        ({"required": False}, r"\(missing: first\), or by a column there that is unique and req"),
        (
            {"customProperties": [{"property": "promises", "value": {
                "unique": {"severity": "warning", "reason": "two were seen once"}}}]},
            r"at_or_after takes one row of int_spans",
        ),
    ],
)  # fmt: skip
def test_two_rows_that_could_tie_for_the_nearest_are_refused(cups, promise, said) -> None:
    spans(cups, **promise)
    fields = {"cup": "INTEGER!", "of": ("VARCHAR", {"from": "at_or_after.word"})}
    refused(cups, said, fields, joins={"at_or_after": BOTH["at_or_after"]})


@pytest.mark.parametrize(
    ("way", "said"),
    [
        (TO_FIRST, "joins: near: on_or_after says what becomes of a row that finds none"),
        (FROM_LAST | {"after": "cup"}, "joins: near: asofJoin is"),
        (FROM_LAST | {"on": {"first": "cup"}}, "joins is"),
        (FROM_LAST | {"on_or_before": "day"}, "joins: near compares int_cups.day, a DATE"),
    ],
)
def test_a_named_join_to_the_nearest_row_says_one_way(cups, way, said) -> None:
    spans(cups)
    fields = {"cup": "INTEGER!", "of": ("VARCHAR", {"from": "near.word"})}
    refused(cups, said, fields, joins={"near": way})


def test_two_named_joins_to_one_nearest_row_are_one(cups) -> None:
    spans(cups)
    fields = {"cup": "INTEGER!", "of": ("VARCHAR", {"from": "near.word"}),
              "at": ("INTEGER", {"from": "same.first"})}  # fmt: skip
    twice = {"near": FROM_LAST, "same": FROM_LAST}
    refused(cups, "near and same are one join", fields, joins=twice)
