"""`joins`: a row of another model by a key that no contract declares, against SQL by hand."""

import pytest
from models import CUPS, ROWS, built, run, table

from covenant.contracts import ContractError

# A style of a scope: of a shop, or of a grade. No roast is a style of its own.
STYLES = (
    "('shop', 'a', 'fine', 'Sweet'), ('grade', 'good', 'fine', 'Clean'), "
    "('grade', 'poor', 'fine', null), ('shop', 'b', null, 'Plain')) t(scope, scope_id, roast, body)"
)
STYLE = {"scope": "VARCHAR!", "scope_id": "VARCHAR!", "roast": "VARCHAR", "body": "VARCHAR"}
OF_SHOP = {"model": "int_styles", "on": {"scope": {"value": "shop"}, "scope_id": "shop"}}
OF_GRADE = {"model": "int_styles", "on": {"scope": {"value": "grade"}, "scope_id": "grade"}}
BY_HAND = """
select c.cup, s.body as shop_body, g.body as grade_body, coalesce(g.body, s.body, 'none') as body
from int_cups as c
left join int_styles as s on s.scope = 'shop' and s.scope_id = c.shop
left join int_styles as g on g.scope = 'grade' and g.scope_id = c.grade"""


@pytest.fixture
def styles(cups):
    table(cups, "int_styles", STYLE)
    return cups


FIELDS = {
    "cup": "INTEGER!",
    "shop_body": ("VARCHAR", {"from": "of_shop.body"}),
    "grade_body": ("VARCHAR", {"from": "of_grade.body"}),
    "body": ("VARCHAR", {"from": "of_grade.body", "default": [{"from": "of_shop.body"}, "none"]}),
}


def made(shop, fields: dict, joins: object, rows: str = STYLES, **customs) -> list[tuple]:
    asked = {"source": "int_cups", "joins": joins} | customs
    table(shop, "int_made", fields, **asked)
    shop.generate()  # judges the SQL
    given = {**ROWS, "int_styles": rows}
    return sorted(run(built(shop, "int_made"), given), key=str)


def by_hand(sql: str, rows: str = STYLES) -> list[tuple]:
    return sorted(run(sql, {**ROWS, "int_styles": rows}), key=str)


def test_one_model_is_joined_by_two_keys(styles) -> None:
    joins = {"of_shop": OF_SHOP, "of_grade": OF_GRADE}
    found = made(styles, FIELDS, joins)
    assert found == by_hand(BY_HAND)
    # A style without a body leaves the word to the next.
    assert (1, "Sweet", "Clean", "Clean") in found and (4, "Plain", None, "Plain") in found
    assert made(styles, FIELDS, joins, STYLES + " where scope = 'x'") == [
        (cup, None, None, "none") for cup in (1, 2, 3, 4)
    ]


def test_a_part_of_the_key_that_may_be_empty_is_compared_as_a_value(cups) -> None:
    table(cups, "int_styles", STYLE | {"roast": ("VARCHAR!", {"keyMayBeEmpty": "any roast"})})

    def optional(contract: dict) -> None:
        contract["schema"][0]["properties"][2]["required"] = False

    cups.edit("contracts/models/int_styles.odcs.yaml", optional)
    fields = {"cup": "INTEGER!", "body": ("VARCHAR", {"from": "of_shop.body"})}
    of_none = {
        "of_shop": {"model": "int_styles", "on": {**OF_SHOP["on"], "roast": {"value": None}}}
    }
    hand = """select c.cup, s.body from int_cups as c left join int_styles as s
        on s.scope = 'shop' and s.scope_id = c.shop and s.roast """
    assert made(cups, fields, of_none) == by_hand(hand + "is null")
    of_grade = {"of_shop": {"model": "int_styles", "on": {**OF_SHOP["on"], "roast": "grade"}}}
    assert made(cups, fields, of_grade) == by_hand(hand + "is not distinct from c.grade")


def test_a_source_is_joined_to_itself_by_another_key(cups) -> None:
    """By a pointer that no contract declares."""
    table(cups, "int_cups", {**CUPS, "next_cup": "INTEGER"})
    rows = "(1, 'a', 2), (2, 'b', 9), (3, null, null)) t(cup, shop, next_cup)"
    fields = {"cup": "INTEGER!", "shop": "VARCHAR", "then": ("VARCHAR", {"from": "next.shop"})}
    joins = {"next": {"model": "int_cups", "on": {"cup": "next_cup"}}}
    table(cups, "int_made", fields, source="int_cups", joins=joins)
    found = run(built(cups, "int_made"), {"int_cups": rows})
    assert sorted(found) == [(1, "a", "b"), (2, "b", None), (3, None, None)]


def test_a_table_is_never_joined_to_itself_row_by_row(cups) -> None:
    """Each row would find itself, also where a column points at another row of the table."""
    pointer = ("INTEGER", {"to": "int_cups.cup"})
    table(cups, "int_cups", {**CUPS, "next_cup": pointer})
    taken = {"cup": "INTEGER!", "next_cup": pointer, "then": ("VARCHAR", {"from": "int_cups.shop"})}
    table(cups, "int_made", taken, source="int_cups")
    with pytest.raises(ContractError, match=r"joined to itself.*say which with joins"):
        built(cups, "int_made")
    asked = {"then": ("VARCHAR", {"from": "same.shop"})}
    joins = {"same": {"model": "int_cups", "on": {"cup": "cup"}}}
    table(cups, "int_made", {**taken, **asked}, source="int_cups", joins=joins)
    with pytest.raises(ContractError, match="same: each row of int_cups would be joined to"):
        built(cups, "int_made")


def test_a_foreign_key_counts_where_the_table_itself_declares_it(cups) -> None:
    table(cups, "int_shops", {"id": "VARCHAR!", "town": "VARCHAR"})
    key = ("VARCHAR", {"sourceField": "shop", "to": "int_shops.id"})
    town = {"town": ("VARCHAR", {"from": "int_shops.town"})}
    table(cups, "int_made", {"cup": "INTEGER!", "of_shop": key, **town}, source="int_cups")
    shops = {**ROWS, "int_shops": "('a', 'Oslo')) t(id, town)"}
    found = sorted(run(built(cups, "int_made"), shops))
    assert found[0] == (1, "a", "Oslo") and found[-1] == (4, "b", None)
    # Of two, via says which, by the name of either contract.
    other = {"at_grade": ("VARCHAR", {"sourceField": "grade", "to": "int_shops.id"})}
    fields = {"cup": "INTEGER!", "of_shop": key, **other}
    table(cups, "int_made", {**fields, **town}, source="int_cups")
    with pytest.raises(ContractError, match="via"):
        built(cups, "int_made")
    for via in ("of_shop", "shop"):
        by = {"town": ("VARCHAR", {"from": "int_shops.town", "via": via})}
        table(cups, "int_made", {**fields, **by}, source="int_cups")
        assert sorted(run(built(cups, "int_made"), shops))[0][-1] == "Oslo"
    # One that the table works out is no column of the source.
    made_up = ("VARCHAR", {"expression": "lower(shop)", "to": "int_shops.id"})
    table(cups, "int_made", {"cup": "INTEGER!", "of_shop": made_up, **town}, source="int_cups")
    with pytest.raises(ContractError, match="of_shop is the foreign key to int_shops, and this"):
        built(cups, "int_made")


def _warned(shop, name: str) -> None:
    soft = {"property": "promises", "value": {
        "primaryKey": {"severity": "warning", "reason": "the shop sends some twice"}}}  # fmt: skip
    path = f"contracts/models/{name}.odcs.yaml"
    shop.edit(path, lambda d: d["schema"][0].setdefault("customProperties", []).append(soft))


def test_a_key_that_only_warns_is_joined_where_the_table_is_made_to_hold_it_once(cups) -> None:
    fields = {"cup": "INTEGER!", "last": ("VARCHAR", {"from": "of_shop.grade"})}
    joins = {"of_shop": {"model": "int_last", "on": {"shop": "shop"}}}
    last = {"shop": "VARCHAR!", "grade": "VARCHAR"}
    table(cups, "int_made", fields, source="int_cups", joins=joins)
    for asked in ({}, {"latest": {"key": ["shop", "day"], "order": ["cup desc"]}}):
        table(cups, "int_last", last, source="int_cups", **asked)
        _warned(cups, "int_last")
        with pytest.raises(ContractError, match="int_last promises its primary key as a warning"):
            built(cups, "int_made")
    table(
        cups, "int_last", last, source="int_cups", latest={"key": ["shop"], "order": ["cup desc"]}
    )
    _warned(cups, "int_last")
    assert "from {{ ref('int_last') }}" in built(cups, "int_made")
    counted = {"shop": "VARCHAR!", "grade": ("VARCHAR", {"measure": {"max": "grade"}})}
    table(cups, "int_last", counted, source="int_cups", grain=["shop"])
    _warned(cups, "int_last")
    assert "from {{ ref('int_last') }}" in built(cups, "int_made")


def test_the_rows_that_are_kept_and_the_latest_of_them_know_the_join(styles) -> None:
    fields = {
        "shop": "VARCHAR!",
        "cup": "INTEGER",
        "body": ("VARCHAR", {"from": "of_grade.body"}),
        "is_clean": ("BOOLEAN", {"expression": "body = 'Clean'"}),
    }
    latest = {"key": ["shop"], "order": ["cup desc"]}
    found = made(styles, fields, {"of_grade": OF_GRADE}, filter="shop is not null",
                 keep=["is_clean"], latest=latest)  # fmt: skip
    assert found == by_hand("""
        select c.shop, c.cup, g.body, g.body = 'Clean' from int_cups as c
        left join int_styles as g on g.scope = 'grade' and g.scope_id = c.grade
        where c.shop is not null and g.body = 'Clean'
        qualify row_number() over (partition by c.shop order by c.cup desc) = 1""")


def test_a_fixed_part_may_be_a_setting(styles) -> None:
    styles.edit("covenant.yaml", lambda d: d.update(settings={"scope": {"type": "VARCHAR"}}))
    fields = {"cup": "INTEGER!", "body": ("VARCHAR", {"from": "of_shop.body"})}
    on = {"scope": {"value": "$scope"}, "scope_id": "shop"}
    joins = {"of_shop": {"model": "int_styles", "on": on}}
    table(styles, "int_made", fields, source="int_cups", joins=joins)
    assert 'covenant_setting(var("scope")' in styles.generate()["models/intermediate/int_made.sql"]


@pytest.mark.parametrize(
    ("joins", "said"),
    [
        ({"of_shop": {"model": "int_styles", "on": {"scope_id": "shop"}}},
         "joins: of_shop: on lacks scope, and without the whole primary key of int_styles"),
        ({"of_shop": {"model": "int_styles", "on": {**OF_SHOP["on"], "body": "grade"}}},
         "body is no part of the primary key of int_styles"),
        ({"of_shop": {"model": "int_styles", "on": {**OF_SHOP["on"], "scope": "shops"}}},
         r"int_cups has no column shops.*\{value: shops\}"),
        ({"of_shop": {"model": "int_styles", "on": {**OF_SHOP["on"], "scope": "cup"}}},
         "compares int_cups.cup, a INTEGER, with scope, a VARCHAR"),
        ({"of_shop": {"model": "int_styles", "on": {**OF_SHOP["on"], "scope": {"value": 3}}}},
         "joins: of_shop: scope"),
        ({"of_shop": {"model": "int_styles", "on": {**OF_SHOP["on"], "scope": {"value": None}}}},
         "joins: of_shop: scope"),
        ({"of_shop": OF_SHOP, "of_grade": OF_GRADE}, "no column is taken from of_grade"),
        ({"of_shop": OF_SHOP, "again": OF_SHOP}, "joins: of_shop and again are one join"),
        ({"int_cups": OF_SHOP}, "joins: int_cups is a model; give the join another name"),
        ({"of_shop": {"model": "int_made", "on": {"cup": "cup"}}}, "models read each other"),
        ({"Of Shop": OF_SHOP}, "Of Shop is no snake_case name"),
        ({"of_shop": {"model": "int_styles"}}, "joins is {<name>: {model"),
        ([OF_SHOP], "joins is {<name>: {model"),
        ({}, "joins is {<name>: {model"),
    ],
)  # fmt: skip
def test_what_could_give_two_rows_or_says_nothing_is_refused(styles, joins, said) -> None:
    fields = {"cup": "INTEGER!", "body": ("VARCHAR", {"from": "of_shop.body"})}
    with pytest.raises(ContractError, match=said):
        made(styles, fields, joins)


def test_a_join_says_its_key_so_via_says_nothing(styles) -> None:
    fields = {"cup": "INTEGER!", "body": ("VARCHAR", {"from": "of_shop.body", "via": "shop"})}
    with pytest.raises(ContractError, match="of_shop says by which key, so via shop says nothing"):
        made(styles, fields, {"of_shop": OF_SHOP})


def test_a_key_that_a_contract_declares_is_said_there(cups) -> None:
    table(cups, "int_shops", {"shop": "VARCHAR!", "city": "VARCHAR"})
    told = {**CUPS, "shop": ("VARCHAR*", {"to": "int_shops.shop"})}
    table(cups, "int_cups", told)
    fields = {"cup": "INTEGER!", "city": ("VARCHAR", {"from": "of_shop.city"})}
    joins = {"of_shop": {"model": "int_shops", "on": {"shop": "shop"}}}
    with pytest.raises(ContractError, match="the contracts declare that key.*from: int_shops.<col"):
        made(cups, fields, joins)


def test_a_group_and_several_sources_leave_the_join_to_another_model(styles) -> None:
    fields = {"shop": "VARCHAR!", "body": ("VARCHAR", {"from": "of_shop.body"})}
    with pytest.raises(
        ContractError, match="body: a row is joined before rows are grouped, so in a"
    ):
        made(styles, fields, {"of_shop": OF_SHOP}, grain=["shop"])
    both = [{"model": "int_cups"}, {"model": "int_cups"}]
    with pytest.raises(ContractError, match="joins: a table of several sources only"):
        made(styles, {"shop": "VARCHAR"}, {"of_shop": OF_SHOP}, source=both)


def test_the_layers_hold_the_model_of_a_join(cups) -> None:
    fields = {"cup": "INTEGER!", "taken": ("DOUBLE", {"from": "sales.revenue"})}
    joins = {"sales": {"model": "fct_daily_sales", "on": {"ordered_on": "day"}}}
    with pytest.raises(ContractError, match=r"int_made \(intermediate\) reads fct_daily_sales"):
        made(cups, fields, joins)
