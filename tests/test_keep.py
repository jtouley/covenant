"""`keep`: rows stay by what the contract works out. Each table is held against the same one without
`keep`, whose rows are chosen by hand from outside, where a name can only be the table's own."""

import pytest
from models import CUPS, ROWS, built, run, table

from covenant.contracts import ContractError

MONEY = "DECIMAL(9, 2)"
SHOPS = "('a', true, 2.50), ('b', null, 9.00)) t(shop, is_open, usual)"
DEAR = ("BOOLEAN", {"expression": "price > 2"})


@pytest.fixture
def shops(cups):
    table(cups, "int_shops", {"shop": "VARCHAR!", "is_open": "BOOLEAN", "usual": MONEY})
    told = {**CUPS, "shop": ("VARCHAR*", {"to": "int_shops.shop"})}
    table(cups, "int_cups", told)
    return cups


def rows(shop, fields: dict, by_hand: str | None = None, *, cups=None, **customs) -> list[tuple]:
    """The rows of the table, once they are those that `by_hand` takes of it without `keep`."""
    given = ROWS | {"int_shops": SHOPS} | ({"int_cups": cups} if cups else {})
    asked = {"source": "int_cups"} | customs
    table(shop, "int_made", fields, **asked)
    shop.generate()  # judges the SQL
    found = sorted(run(built(shop, "int_made"), given), key=str)
    if by_hand is not None:
        kept = asked.pop("keep")
        table(shop, "int_made", fields, **asked)
        whole = f"select * from ({built(shop, 'int_made')}) as t {by_hand}"
        assert found == sorted(run(whole, given), key=str)
        table(shop, "int_made", fields, **asked, keep=kept)
    return found


def refused(shop, said: str, fields: dict, **customs) -> None:
    with pytest.raises(ContractError, match=said):
        rows(shop, fields, **customs)


def test_an_empty_value_is_kept_neither_by_a_name_nor_by_its_opposite(cups) -> None:
    """The third cup has no price, so nobody knows whether it is dear."""
    fields = {"cup": "INTEGER!", "is_dear": DEAR}
    assert rows(cups, fields, "where is_dear", keep=["is_dear"]) == [(2, True), (4, True)]
    assert rows(cups, fields, "where not is_dear", keep=["not is_dear"]) == [(1, False)]
    assert rows(cups, fields, keep="is_dear") == [(2, True), (4, True)]
    sql = built(cups, "int_made")
    assert sql.endswith('AS src\nwhere "is_dear"\n')


def test_every_name_has_to_hold_whatever_word_fills_it(shops) -> None:
    fields = {
        "cup": "INTEGER!",
        "open": ("BOOLEAN", {"from": "int_shops.is_open"}),
        "usual": (MONEY, {"from": "int_shops.usual"}),
        "is_usual": ("BOOLEAN", {"expression": "price <= usual"}),
        "is_ranked": ("BOOLEAN", {"sourceField": "grade", "mapped": {"map": {"good": True},
                      "otherwise": False}}),
        "was_hot": ("BOOLEAN", {"sourceField": "is_hot", "default": False}),
    }  # fmt: skip
    asked = {"open": [1, 2, 3], "is_usual": [1, 4], "not is_ranked": [2, 4], "not was_hot": [3, 4]}
    for name, cups in asked.items():
        assert [row[0] for row in rows(shops, fields, f"where {name}", keep=[name])] == cups
    both = ["is_usual", "not is_ranked"]
    assert [row[0] for row in rows(shops, fields, f"where {' and '.join(both)}", keep=both)] == [4]


def test_a_name_that_the_source_has_too_is_the_tables_own(cups) -> None:
    """DuckDB takes a name under `where` for the source's. An empty is_hot is true in this table."""
    fields = {
        "cup": "INTEGER!",
        "is_hot": ("BOOLEAN", {"default": True}),
        "is_big": ("BOOLEAN", {"expression": "cup > 2"}),
    }
    assert [r[0] for r in rows(cups, fields, "where is_hot", keep=["is_hot"])] == [1, 2, 4]
    assert [r[0] for r in rows(cups, fields, "where is_big", keep=["is_big"])] == [3, 4]
    fields = {"cup": "INTEGER!", "is_dear": DEAR, "is_hot": "BOOLEAN", "IS_BIG": ("BOOLEAN", {
              "sourceField": "is_hot"})}  # fmt: skip
    found = rows(cups, fields, "where is_dear and is_hot", keep=["is_dear", "is_hot"])
    assert found == [(2, True, True, True)]
    assert built(cups, "int_made").endswith('where "is_dear" and src."is_hot"\n')
    assert [r[0] for r in rows(cups, fields, "where is_dear and \"IS_BIG\"",
                               keep=["is_dear", "IS_BIG"])] == [2]  # fmt: skip


def test_a_group_is_worked_out_of_all_its_rows_and_then_kept(cups) -> None:
    fields = {
        "shop": "VARCHAR!",
        "cups": ("BIGINT", {"measure": {"count": "rows"}}),
        "has_bad": ("BOOLEAN", {"measure": {"any": "is_hot"}}),
        "is_busy": ("BOOLEAN", {"expression": "count(*) > 1"}),
    }
    assert rows(cups, fields, "where is_busy", grain=["shop"], keep=["is_busy"]) == [
        ("a", 3, True, True)
    ]
    assert rows(cups, fields, "where not has_bad", grain=["shop"], keep=["not has_bad"]) == []
    # The source has a column of that name.
    fields["is_big"] = ("BOOLEAN", {"measure": {"every": "is_big"}, "default": True})
    assert rows(cups, fields, "where is_big", grain=["shop"], keep=["is_big"]) == [
        ("b", 1, None, False, True)
    ]
    assert "\nhaving " in built(cups, "int_made")


BEST = "row_number() over (partition by shop order by price desc nulls last, cup) <= 2"
ALONG = {"previous": {"column": "cup", "per": ["shop"], "by": ["cup"]}}


def test_a_window_looks_along_every_row_and_then_rows_are_kept(cups) -> None:
    fields = {"cup": "INTEGER!", "is_of_the_best": ("BOOLEAN", {"expression": BEST})}
    kept = ["is_of_the_best"]
    assert [r[0] for r in rows(cups, fields, "where is_of_the_best", keep=kept)] == [1, 2, 4]
    # The second cup goes, and is the neighbour of the third all the same.
    fields = {"cup": "INTEGER!", "before": ("INTEGER", ALONG), "is_odd": ("BOOLEAN", {
              "expression": "cup % 2 = 1"})}  # fmt: skip
    assert rows(cups, fields, "where is_odd", keep=["is_odd"]) == [(1, None, True), (3, 2, True)]
    assert 'qualify "is_odd"\n' in built(cups, "int_made")
    # A figure of a window over groups.
    fields = {"shop": "VARCHAR!", "is_first": ("BOOLEAN", {
              "expression": "row_number() over (order by count(*) desc, shop) = 1"})}  # fmt: skip
    assert rows(cups, fields, "where is_first", grain=["shop"], keep=["is_first"]) == [("a", True)]


FIRST = "row_number() over (partition by shop order by price desc nulls last, cup) = 1"


def test_the_first_row_of_a_key_is_latest_and_nothing_else(cups) -> None:
    fields = {"cup": "INTEGER!", "is_big": "BOOLEAN", "shop": "VARCHAR", "price": "DECIMAL(9, 2)"}
    said = {"is_first": ("BOOLEAN", {"expression": FIRST})}
    with pytest.raises(ContractError, match="first row of each shop, and that is what latest is"):
        table(cups, "int_made", fields | said, source="int_cups", keep=["is_first"])
        cups.generate()
    # Of all cups, and kept if it is big: latest would take the first of the big ones.
    table(cups, "int_made", fields | said | {"is_ok": ("BOOLEAN", {"expression": "src.is_big"})},
          source="int_cups", keep=["is_first", "is_ok"])  # fmt: skip
    assert cups.generate()


def test_keep_comes_after_filter_and_matching_and_before_latest(shops) -> None:
    asked = {
        "filter": "cup <> 1 or is_big",
        "matching": [{"model": "int_shops", "on": {"shop": "shop"}, "rows": "keep"}],
        "latest": {"key": ["shop"], "order": ["day desc", "cup desc"]},
    }
    fields = {"shop": "VARCHAR!", "cup": "INTEGER", "is_dear": DEAR}
    assert rows(shops, fields, **asked) == [("a", 3, None), ("b", 4, True)]
    # Only a cup that is dear competes, so the shop's newest one is another.
    assert rows(shops, fields, **asked, keep=["is_dear"]) == [("a", 2, True), ("b", 4, True)]
    by_hand = """
        select shop, cup, price > 2 as is_dear from int_cups
        where (cup <> 1 or is_big) and shop in (select shop from int_shops) and price > 2
        qualify row_number() over (partition by shop order by day desc, cup desc) = 1"""
    assert sorted(run(by_hand, ROWS | {"int_shops": SHOPS})) == [("a", 2, True), ("b", 4, True)]


def test_elements_and_the_first_row_after_a_day_are_kept_by_what_they_give(cups) -> None:
    spread = {"of": "notes", "element": "note", "position": "place"}
    fields = {"cup": "INTEGER!", "place": "INTEGER!", "note": "VARCHAR",
              "is_sour": ("BOOLEAN", {"expression": "note = 'sour'"})}  # fmt: skip
    found = rows(cups, fields, "where is_sour", elements=spread, keep=["is_sour"])
    assert [r[:2] for r in found] == [(1, 1), (4, 1), (4, 3)]
    table(cups, "int_shops", {"shop": "VARCHAR!", "opened": "DATE!", "is_full": "BOOLEAN"})
    asof = {"model": "int_shops", "equal": ["shop"], "after": "day", "key": "opened"}
    fields = {"cup": "INTEGER!", "is_full": ("BOOLEAN", {"from": "int_shops.is_full"})}
    asked = {"source": "int_cups", "asofJoin": asof, "keep": ["not is_full"]}
    table(cups, "int_made", fields, **asked)
    days = "('a', date '2026-01-02', false), ('a', date '2026-01-05', true)) "
    days += "t(shop, opened, is_full)"
    assert sorted(run(built(cups, "int_made"), ROWS | {"int_shops": days})) == [
        (1, False),
        (2, False),
    ]


def test_an_empty_source_gives_no_row(cups) -> None:
    none = ROWS["int_cups"] + " where cup < 0"
    fields = {"cup": "INTEGER!", "is_dear": DEAR}
    assert rows(cups, fields, "where is_dear", cups=none, keep=["is_dear"]) == []


@pytest.mark.parametrize(
    ("column", "asked", "said"),
    [
        (DEAR, [], "keep lists true or false columns of this table"),
        (DEAR, {"is_dear": True}, "keep lists true or false columns of this table"),
        (DEAR, ["is_cheap"], "int_made has no column is_cheap"),
        (DEAR, ["is_dear", "not is_dear"], "keep names is_dear twice"),
        (DEAR, ["cup"], "true or false, and cup is a INTEGER"),
        (DEAR, ["has is_dear"], "keep lists true or false columns of this table"),
        (("BOOLEAN", {"sourceField": "is_hot"}), ["not is_dear"], "in filter: not is_hot"),
    ],
)
def test_what_says_nothing_or_what_filter_says_is_refused(cups, column, asked, said) -> None:
    refused(cups, said, {"cup": "INTEGER!", "is_dear": column}, keep=asked)


def test_beside_latest_nothing_looks_along_the_rows(cups) -> None:
    fields = {"shop": "VARCHAR!", "is_of_the_best": ("BOOLEAN", {"expression": BEST})}
    latest = {"key": ["shop"], "order": ["cup"]}
    refused(cups, "is_of_the_best looks along the rows, and with latest beside keep.*two models",
            fields, latest=latest, keep=["is_of_the_best"])  # fmt: skip


def test_several_sources_and_a_history_leave_keep_to_the_next_model(cups) -> None:
    both = [{"model": "int_cups"}, {"model": "int_cups"}]
    refused(cups, "keep: a table of several sources only", {"is_hot": "BOOLEAN"}, source=both,
            keep=["is_hot"])  # fmt: skip
    fields = {"cup": "INTEGER!", "valid_from": "DATE!", "is_current": "BOOLEAN"}
    given = {"from": "snapshots", "seen": "day"}
    refused(cups, "keep: history decides the rows", fields, history=given, keep=["is_current"])
