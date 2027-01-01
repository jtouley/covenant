"""`reasonFor`: why a value is missing stays beside it, from the publisher's cell on."""

from decimal import Decimal

import duckdb
import pytest
from builds import HEADER, ask, land, row
from conftest import columns, custom
from models import table

from covenant import reasons
from covenant.build import run
from covenant.build.run import BuildFailed
from covenant.contracts import ContractError
from covenant.quality import checks
from covenant.staging import problem_select, typed

WITHHELD = [{"value": "S", "label": "suppressed"}, {"value": "-9", "label": "not asked"}]
COUNTS = {"place": "VARCHAR!", "day": "DATE*", "cases": "BIGINT", "people": "BIGINT"}
COUNTS |= {"cases_why": ("VARCHAR", {"enum": ["S", "U"], "reasonFor": "cases"})}
PLACES = {"place": "VARCHAR!", "beds": "BIGINT"}
PLACES |= {"beds_why": ("VARCHAR", {"enum": ["S"], "reasonFor": "beds"})}


def with_reasons(contract) -> None:
    """The amounts of the sample shop, of which the publisher withholds some."""
    amount = columns(contract)["amount"]
    del amount["required"]
    contract["schema"][0]["properties"].append(
        {"name": "why", "physicalType": "VARCHAR", "logicalType": "string", "description": "Why.",
         "enum": [dict(one) for one in WITHHELD],
         "customProperties": [{"property": "reasonFor", "value": "amount"}]}
    )  # fmt: skip


def orders(shop, change=with_reasons):
    shop.edit("contracts/orders.odcs.yaml", change)
    return shop.tables["orders"]


@pytest.mark.parametrize(
    ("sent", "value", "why"),
    [
        (" 5.00 ", Decimal("5.00"), None),
        ("S", None, "S"),
        (" -9 ", None, "-9"),  # which would be a number
        ("-9.0", Decimal("-9.00"), None),
        ("s", None, "s"),  # the code as the publisher spells it, and no other
        ("n/a", None, "n/a"),
        ("  ", None, None),
        (None, None, None),
    ],
)
def test_a_cell_holds_a_value_or_why_there_is_none(shop, sent, value, why) -> None:
    found = orders(shop)
    amount, reason = found.column("amount"), found.column("why")
    assert reason.source_field == amount.source_field
    con = duckdb.connect()
    asked = f"select {typed(amount)}, {typed(reason)} from (select ?::varchar as amount)"
    assert con.execute(asked, [sent]).fetchall() == [(value, why)]


def test_only_a_listed_code_is_read_as_missing(shop) -> None:
    con = duckdb.connect()
    con.execute("create schema raw")
    con.execute(
        "create table raw.orders as select 'A' || i as order_id, '2026-01-02' as ordered_on, "
        "'placed' as status, sent as amount, sent as why, '2026-01-02 10:00:00' as updated_at, "
        "'h' as _raw_sha256, '2026-01' as _period "
        "from (values (1, 'S'), (2, 'n/a'), (3, '4.00'), (4, '')) as given(i, sent)"
    )
    refused = con.execute(problem_select(orders(shop), tolerated=False)).fetchall()
    assert [(one[0], one[2]) for one in refused] == [("amount", "n/a")]


def test_that_no_value_is_missing_is_no_fault(shop) -> None:
    def may_be_absent() -> bool:
        return shop.tables["orders"].column("why").may_be_absent

    asked = {one.name: one.query for one in checks(orders(shop), shop.tables)}
    assert '"why"' not in asked["columns_have_values"]
    assert "reason_amount" not in asked  # one cell holds one of them
    assert not may_be_absent()
    absent = ("mayBeAbsent", True)
    shop.edit("contracts/orders.odcs.yaml", lambda c: custom(columns(c)["amount"], *absent))
    assert may_be_absent()


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda why, _: why.pop("enum"), "takes the codes that stand in the cell of amount"),
        (lambda why, _: why["enum"].append({"value": " "}), "without blanks around it"),
        (lambda why, _: custom(why, "sourceField", "flag"), "so sourceField says nothing here"),
        (lambda why, _: custom(why, "missingCodes", ["S"]), "so missingCodes says nothing here"),
        (lambda why, _: why.update(required=True), "why is required or a key"),
        (lambda _, value: value.update(required=True), "amount is required or a key"),
        (lambda _, value: custom(value, "missingCodes", ["S"]), "take missingCodes out of amount"),
        (lambda why, _: why.update(customProperties=[]) or custom(why, "reasonFor", "price"),
         "price is none"),
        (lambda why, _: why.update(customProperties=[]) or custom(why, "reasonFor", "why"),
         "why is none"),
        (lambda _, value: custom(value, "reasonFor", "why"), "holds a value, and"),
        (lambda why, _: why.update(physicalType="BIGINT", logicalType="integer",
                                   enum=[{"value": 1}]), "is for a VARCHAR"),
    ],
)  # fmt: skip
def test_what_says_no_reason_is_refused(shop, change, said) -> None:
    def edit(contract) -> None:
        with_reasons(contract)
        change(columns(contract)["why"], columns(contract)["amount"])

    with pytest.raises(ContractError, match=said):
        orders(shop, edit)


def test_a_value_has_one_reason(shop) -> None:
    fields = COUNTS | {"more": ("VARCHAR", {"reasonFor": "cases"})}
    table(shop, "int_counts", fields, source=None)
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    with pytest.raises(ContractError, match="cases is said by more too"):
        _ = shop.tables


# ------------------------------------------------------- what a later table takes


def made(shop, fields, **customs):
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    table(shop, "int_counts", COUNTS, source=None)
    table(shop, "int_places", PLACES, source=None)
    table(shop, "int_made", fields, **({"source": "int_counts"} | customs))
    shop.write("transform/models/intermediate/int_counts.sql", "select 1")
    shop.write("transform/models/intermediate/int_places.sql", "select 1")
    return shop.generate()


BED = {"of_place": {"model": "int_places", "on": {"place": "place"}}}
ID = {"place": "VARCHAR!"}
PART = {"place": "VARCHAR*"}


@pytest.mark.parametrize(
    ("fields", "customs"),
    [
        (ID | {"cases": "BIGINT", "cases_why": "VARCHAR"}, {}),
        (ID | {"n": ("BIGINT", {"sourceField": "cases"}),
               "why": ("VARCHAR", {"sourceField": "cases_why"})}, {}),
        (ID | {"cases": "BIGINT"}, {"leavesOut": ["day", "people", "cases_why"]}),
        (ID | {"rate": ("DOUBLE", {"expression": "cases / people"}), "cases_why": "VARCHAR"}, {}),
        (ID | {"day": "DATE"}, {}),
        # Two values that one reason is for: of each, the contract says which.
        (ID | {"cases": "BIGINT", "cases_why": ("VARCHAR", {"reasonFor": "cases"}),
               "again": ("BIGINT", {"sourceField": "cases"}),
               "again_why": ("VARCHAR", {"sourceField": "cases_why", "reasonFor": "again"})}, {}),
        (PART | {"known": ("HUGEINT", {"measure": {"sum": "cases", "where": ["has cases"]}}),
                 "withheld": ("BIGINT", {"measure": {"count": "rows", "where": ["has cases_why"]}}),
                 "counted": ("BIGINT", {"measure": {"count": "cases"}})}, {"grain": ["place"]}),
        (PART | {"people": ("HUGEINT", {"measure": {"sum": "people"}})}, {"grain": ["place"]}),
        (ID | {"beds": ("BIGINT", {"from": "of_place.beds"}),
               "beds_why": ("VARCHAR", {"from": "of_place.beds_why"})}, {"joins": BED}),
        (ID | {"beds": ("BIGINT", {"from": "of_place.beds"})},
         {"joins": BED, "leavesOut": ["day", "cases", "people", "cases_why", "of_place.beds_why"]}),
        (ID | {"n": "BIGINT", "why": ("VARCHAR", {"enum": ["S", "U"]})},
         {"source": [{"model": "int_counts", "columns": {"n": "cases", "why": "cases_why"}},
                     {"model": "int_places", "columns": {"n": "beds", "why": "beds_why"}}]}),
        (ID | {"beds": "BIGINT", "beds_why": "VARCHAR"},
         {"source": [{"model": "int_places", "values": {"beds": {"expression": "beds * 2"}}},
                     {"model": "int_counts", "columns": {"beds": "people"},
                      "values": {"beds_why": None}}]}),
    ],
)  # fmt: skip
def test_a_table_takes_a_value_with_its_reason(shop, fields, customs) -> None:
    assert made(shop, fields, **customs)


@pytest.mark.parametrize(
    ("fields", "customs", "said"),
    [
        (ID | {"cases": "BIGINT"}, {}, "Take cases_why too, with reasonFor: cases"),
        (ID | {"rate": ("DOUBLE", {"expression": "src.Cases / people"})}, {}, "rate is made from"),
        (ID | {"few": ("BOOLEAN", {"mapped": {"map": {1: True}, "otherwise": False},
                                   "sourceField": "cases"})}, {}, "few is made from"),
        (ID | {"few": ("BOOLEAN", {"mapped": {"map": {1: True}}, "sourceField": "cases"}),
               "is_few": ("BOOLEAN", {"expression": "few is true"})}, {}, "few is made from"),
        (ID | {"before": ("BIGINT", {"previous": {"column": "cases", "by": ["day", "place"]}})}, {},
         "before is made from"),
        # Both are taken, and the second says nothing of its own.
        (ID | {"cases": "BIGINT", "cases_why": "VARCHAR",
               "again": ("BIGINT", {"sourceField": "cases"})}, {}, "cases_why too, with reasonFor"),
        (ID | {"cases": ("BIGINT", {"default": 0}), "cases_why": "VARCHAR"}, {},
         "default would put another in its place"),
        (ID | {"cases": "BIGINT", "why": ("VARCHAR", {"expression": "null", "reasonFor": "cases"})},
         {}, "Take cases_why too"),
        (PART | {"n": ("HUGEINT", {"measure": {"sum": "cases"}})}, {"grain": ["place"]},
         "where: .has cases."),
        (PART | {"n": ("BIGINT", {"measure": {"max": "cases", "where": ["has people"]}})},
         {"grain": ["place"]}, "where: .has cases."),
        (PART | {"n": ("BIGINT", {"measure": {"last": "cases", "by": ["day", "place"]}})},
         {"grain": ["place"]}, "where: .has cases."),
        (PART | {"n": ("HUGEINT", {"expression": "sum(cases)"})}, {"grain": ["place"]},
         "n is made from"),
        (ID | {"beds": ("BIGINT", {"from": "of_place.beds"})}, {"joins": BED},
         "name of_place.beds_why under leavesOut"),
        (ID | {"full": ("BOOLEAN", {"expression": "people > of_place.beds"})}, {"joins": BED},
         "full is made from int_places.beds"),
        (ID | {"people": ("BIGINT", {"default": {"from": "of_place.beds"}})}, {"joins": BED},
         "people is made from int_places.beds"),
        (ID, {"leavesOut": ["day", "cases", "people", "cases_why", "of_place.beds_why"]},
         "of_place.beds_why is no column with the reason"),
        (ID | {"n": "BIGINT"},
         {"source": [{"model": "int_places", "columns": {"n": "beds"}},
                     {"model": "int_counts", "columns": {"n": "people"}}]}, "n is made from"),
        (ID | {"n": "BIGINT", "why": ("VARCHAR", {"reasonFor": "n"})},
         {"source": [{"model": "int_counts", "columns": {"n": "cases", "why": "cases_why"}},
                     {"model": "int_places", "columns": {"n": "beds"}, "values": {"why": None}}]},
         "n is made from int_places.beds"),
    ],
)  # fmt: skip
def test_a_table_that_loses_a_reason_is_refused(shop, fields, customs, said) -> None:
    with pytest.raises(ContractError, match=said):
        made(shop, fields, **customs)


def test_the_word_goes_along_under_the_new_name(shop) -> None:
    fields = ID | {"n": ("BIGINT", {"sourceField": "cases"})}
    made(shop, fields | {"why": ("VARCHAR", {"sourceField": "cases_why"})})
    table(shop, "int_last", ID | {"m": ("BIGINT", {"sourceField": "n"}), "why": "VARCHAR"},
          source="int_made")  # fmt: skip
    found = shop.tables
    assert found["int_made"].column("why").custom(reasons.WORD) == "n"
    assert found["int_last"].column("why").custom(reasons.WORD) == "m"
    assert [one.value for one in found["int_last"].column("why").enum] == ["S", "U"]


# ------------------------------------------------------------------ a whole build


@pytest.mark.usefixtures("no_pause")
def test_a_build_keeps_the_reason_and_holds_a_row_with_both(shop) -> None:
    orders(shop)

    def silver(contract) -> None:
        columns(contract)["amount"].pop("required", None)
        contract["schema"][0]["properties"].append({"name": "why"})

    shop.edit("contracts/models/int_orders.odcs.yaml", silver)

    def gold(contract) -> None:
        sales = columns(contract)["sales"]
        sales.pop("required", None)
        for one in sales["customProperties"]:
            if one["property"] == "measure":
                one["value"] = {"sum": "amount", "where": ["has amount"]}

    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", gold)
    shop.sync()
    sent = [row(f"A{at}", amount=amount) for at, amount in enumerate(("S", "5.00", ""), 1)]
    land(shop, b"".join([HEADER, *sent]))
    run.build(shop.project)
    assert ask(shop, "select order_id, amount, why from intermediate.int_orders order by 1") == [
        ("A1", None, "S"), ("A2", Decimal("5.00"), None), ("A3", None, None)
    ]  # fmt: skip
    # A model by hand that puts both in one row is held.
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    fields = {
        "order_id": "VARCHAR!",
        "amount": "BIGINT",
        "why": ("VARCHAR", {"reasonFor": "amount"}),
    }
    table(shop, "int_by_hand", fields, source=None)
    sql = "select 'A1' as order_id, cast(5 as bigint) as amount, 'S' as why"
    shop.write("transform/models/intermediate/int_by_hand.sql", sql)
    shop.sync()
    with pytest.raises(BuildFailed, match="a reason why it has none"):
        run.build(shop.project)
