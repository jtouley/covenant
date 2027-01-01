"""`reasonFor`: why a value is missing stays beside it, from the publisher's cell on."""

from decimal import Decimal

import duckdb
import pytest
from builds import HEADER, ask, land, row
from conftest import columns, custom
from models import table

from covenant import handed_on, reasons
from covenant.build import run
from covenant.build.run import BuildFailed, BuildHeld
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
        (" 1,005 ", Decimal("1005.00"), None),  # a grouped number is a value, and gives no reason
        ("1,00", None, "1,00"),  # which its digit makes a problem too: the next test but one
        ("  ", None, None),
        (None, None, None),
    ],
)
def test_a_cell_holds_a_value_or_why_there_is_none(shop, sent, value, why) -> None:
    def grouped(contract) -> None:
        with_reasons(contract)
        custom(columns(contract)["amount"], "thousandsSeparator", ",")

    found = orders(shop, grouped)
    amount, reason = found.column("amount"), found.column("why")
    assert reason.source_field == amount.source_field
    con = duckdb.connect()
    asked = f"select {typed(amount)}, {typed(reason)} from (select ?::varchar as amount)"
    assert con.execute(asked, [sent]).fetchall() == [(value, why)]


@pytest.mark.parametrize(
    ("customs", "forms"),
    [
        ({}, ("1,005", "<5", "\uff11\uff10", "1,00")),
        ({"thousandsSeparator": ","}, ("<5", "\uff11\uff10", "1,00")),
    ],
)
def test_a_text_without_a_digit_is_a_reason_and_no_value_in_another_form(
    shop, customs, forms
) -> None:
    def said(contract) -> None:
        with_reasons(contract)
        for key, value in customs.items():
            custom(columns(contract)["amount"], key, value)

    con = duckdb.connect()
    con.execute("create schema raw")
    con.execute(
        "create table raw.orders as select 'A' || i as order_id, '2026-01-02' as ordered_on, "
        "'placed' as status, sent as amount, sent as why, '2026-01-02 10:00:00' as updated_at, "
        "'h' as _raw_sha256, '2026-01' as _period "
        "from (values (1, 'S'), (2, 'NR \u2020'), (3, '4.00'), (4, ''), (5, '1,005'), (6, '<5'), "
        "(7, '\uff11\uff10'), (8, '1,00')) as given(i, sent)"
    )
    refused = con.execute(problem_select(orders(shop, said), tolerated=False)).fetchall()
    assert [(one[0], one[2]) for one in refused] == [("amount", sent) for sent in forms]
    # The new one is told of by the check of the list, which is the contract's own.
    (listed,) = [c for c in checks(shop.tables["orders"], shop.tables) if c.name == "enum_why"]
    assert listed.severity == "warning"


def test_that_no_value_is_missing_is_no_fault(shop) -> None:
    def may_be_absent() -> bool:
        return shop.tables["orders"].column("why").may_be_absent

    asked = {one.name: one.query for one in checks(orders(shop), shop.tables)}
    assert '"why"' not in asked["columns_have_values"]
    assert not any(name.startswith("either_") for name in asked)  # one cell holds one of them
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


@pytest.mark.parametrize("of", [["amount"], ["amount", "status"]])
def test_a_cell_has_one_reason_for_one_value(shop, of) -> None:
    def twice(contract) -> None:
        with_reasons(contract)
        listed = contract["schema"][0]["properties"]
        columns(contract)["status"].pop("required")
        more = {**listed[-1], "name": "more"}
        more["customProperties"] = [{"property": "reasonFor", "value": of}]
        listed.append(more)

    with pytest.raises(ContractError, match="is of one value here"):
        orders(shop, twice)


def test_a_code_is_no_word_for_true_or_false(shop) -> None:
    def flag(contract) -> None:
        with_reasons(contract)
        amount = columns(contract)["amount"]
        for word in ("logicalTypeOptions", "quality"):
            amount.pop(word, None)
        amount.update(physicalType="BOOLEAN", logicalType="boolean")
        custom(amount, "booleanValues", {"true": ["Y"], "false": ["s"]})

    with pytest.raises(ContractError, match="has S in its enum, which is a value of amount"):
        orders(shop, flag)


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
ELSE = "case when cases > 3 then 'big' else 'not known' end"
WARNS = {"severity": "warning", "reason": "r"}


@pytest.mark.parametrize(
    ("fields", "customs"),
    [
        (ID | {"cases": "BIGINT", "cases_why": "VARCHAR"}, {}),
        (ID | {"n": ("BIGINT", {"sourceField": "cases"}),
               "why": ("VARCHAR", {"sourceField": "cases_why"})}, {}),
        (ID | {"cases": "BIGINT"}, {"leavesOut": ["day", "people", "cases_why"]}),
        (ID | {"rate": ("DOUBLE", {"expression": "cases / people"}),
               "cases_why": ("VARCHAR", {"reasonFor": "rate"})}, {}),
        (ID | {"cases": "BIGINT", "rate": ("DOUBLE", {"expression": "cases / people"}),
               "twice": ("DOUBLE", {"expression": "rate * 2"}),
               "cases_why": ("VARCHAR", {"reasonFor": ["cases", "rate", "twice"]})}, {}),
        # Worked out of two values, it can be missing for either.
        (ID | {"full": ("DOUBLE", {"expression": "cases / of_place.beds"}),
               "cases_why": ("VARCHAR", {"reasonFor": "full"}),
               "beds_why": ("VARCHAR", {"from": "of_place.beds_why", "reasonFor": "full"})},
         {"joins": BED}),
        # Whether there is a value is told of each.
        (ID | {"sent": ("BOOLEAN", {"expression": "src.cases is not null"})}, {}),
        (ID | {"day": "DATE"}, {}),
        # Taken twice, and one reason beside both.
        (ID | {"cases": "BIGINT", "cases_why": "VARCHAR",
               "again": ("BIGINT", {"sourceField": "cases"})}, {}),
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
        (ID | {"beds": "BIGINT", "beds_why": ("VARCHAR", {"reasonFor": "beds"})},
         {"source": [{"model": "int_places", "values": {"beds": {"expression": "beds + 2"}}},
                     {"model": "int_counts", "columns": {"beds": "people"},
                      "values": {"beds_why": None}}]}),
        # Never missing, so it says no more than `required`, and what is made from it nothing.
        (ID | {"size": ("VARCHAR!", {"expression": ELSE}), "cases_why": "VARCHAR"}, {}),
        (ID | {"best": ("BIGINT!", {"expression": "coalesce(cases, 1)"}), "cases_why": "VARCHAR",
               "twice": ("BIGINT", {"expression": "best * 2"})}, {}),
        (ID | {"best": ("BIGINT!", {"sourceField": "cases", "default": {"column": "people"}}),
               "cases_why": "VARCHAR"}, {}),
        (ID | {"best": ("BIGINT!", {"sourceField": "people", "default": {"column": "cases"}}),
               "cases_why": "VARCHAR"}, {}),
        (ID | {"k": ("BOOLEAN!", {"matching": {"model": "int_places", "on": {"beds": "cases"}}}),
               "cases_why": "VARCHAR"}, {}),
        # A count is of the known ones by its name, and a measure that says `has`.
        (PART | {"counted": ("BIGINT!", {"measure": {"count": "cases"}}),
                 "orders": ("BIGINT!", {"measure": {"count": "rows"}}),
                 "share": ("DOUBLE", {"expression": "counted / orders"})}, {"grain": ["place"]}),
        (PART | {"known": ("HUGEINT", {"measure": {"sum": "cases", "where": ["has cases"]}}),
                 "ppl": ("HUGEINT", {"measure": {"sum": "people"}}),
                 "rate": ("DOUBLE", {"expression": "known / ppl"})}, {"grain": ["place"]}),
        (PART | {"known": ("HUGEINT", {"measure": {"sum": "people", "where": ["has cases"]}}),
                 "big": ("BOOLEAN", {"expression": "known > 10"})}, {"grain": ["place"]}),
        # Whether a column of this table has a value can be asked without its reason.
        (ID | {"n": ("BIGINT", {"expression": "cases * 2"}),
               "gone": ("BOOLEAN", {"expression": "n is null"}),
               "cases_why": ("VARCHAR", {"reasonFor": "n"})}, {}),
    ],
)  # fmt: skip
def test_a_table_takes_a_value_with_its_reason(shop, fields, customs) -> None:
    assert made(shop, fields, **customs)


@pytest.mark.parametrize(
    ("fields", "customs", "said"),
    [
        (ID | {"cases": "BIGINT"}, {}, "Take cases_why too, with cases under its reasonFor"),
        (ID | {"rate": ("DOUBLE", {"expression": "src.Cases / people"})}, {}, "rate is made from"),
        (ID | {"few": ("BOOLEAN", {"mapped": {"map": {1: True}, "otherwise": False},
                                   "sourceField": "cases"})}, {}, "few is made from"),
        (ID | {"few": ("BOOLEAN", {"mapped": {"map": {1: True}}, "sourceField": "cases"}),
               "is_few": ("BOOLEAN", {"expression": "few is true"})}, {}, "few is made from"),
        (ID | {"before": ("BIGINT", {"previous": {"column": "cases", "by": ["day", "place"]}})}, {},
         "before is made from"),
        # However the SQL names it.
        *((ID | {"n": ("BIGINT", {"expression": sql})}, {}, "n is made from int_counts.cases")
          for sql in ("SRC.cases * 2", "columns('^cases$') * 2", "struct_extract(src, 'cases') + 1",
                      "case when cases is null then 0 else cases end")),
        # Worked out, and the reason stands beside it without a word of that.
        (ID | {"n": ("BIGINT", {"expression": "cases * 2"}), "cases_why": "VARCHAR"}, {},
         "with n under its reasonFor"),
        # By way of another column, and hidden behind it.
        (ID | {"n": ("BIGINT", {"expression": "cases * 2"}),
               "m": ("BIGINT", {"expression": "n + 1"}),
               "cases_why": ("VARCHAR", {"reasonFor": "n"})}, {}, "m is made from"),
        (ID | {"n": ("BIGINT", {"expression": "cases * 2"}),
               "m": ("BIGINT", {"expression": "n + 1"}),
               "cases_why": ("VARCHAR", {"reasonFor": "m"})}, {}, "n is made from"),
        (ID | {"n": ("BIGINT", {"expression": "of_place.beds * 2"}),
               "m": ("BIGINT", {"expression": "n + 1"}),
               "why": ("VARCHAR", {"from": "of_place.beds_why", "reasonFor": "n"})},
         {"joins": BED}, "m is made from int_places.beds"),
        # A withheld key of a match reads as no match, also where the answer is read again.
        *((ID | {"k": ("BOOLEAN", {"matching": {"model": "int_places", "on": {"beds": "cases"}}}),
                 **more}, {}, "k is made from")
          for more in ({}, {"not_k": ("BOOLEAN", {"expression": "not k"})})),
        *((ID | {"n": ("BIGINT", {**words, "default": default}),
                 "cases_why": ("VARCHAR", {"reasonFor": "n"})}, {},
           "default would put another in its place")
          for words, default in (
              ({"expression": "cases * 2"}, 0),
              ({"sourceField": "people"}, [{"column": "cases"}, 0]),
              ({"sourceField": "cases", "mapped": {"map": {1: 2}}}, 0),
              ({"previous": {"column": "cases", "by": ["day", "place"]}}, 0))),
        (PART | {"n": ("BIGINT", {"measure": {"max": "cases", "where": ["has cases"]},
                                  "default": 0})}, {"grain": ["place"]}, "default would put"),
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
        # Both ways are named, and `required` alone is not one of them.
        (ID | {"size": ("VARCHAR", {"expression": ELSE}), "cases_why": "VARCHAR"}, {},
         "with size under its reasonFor, or say required: true on size"),
        (ID | {"size": ("VARCHAR!", {"expression": ELSE})}, {},
         "size is required, so nothing more is asked of it"),
        # A promise that only warns is none.
        (ID | {"size": ("VARCHAR!", {"expression": ELSE, "promises": {"required": WARNS}}),
               "cases_why": "VARCHAR"}, {}, "size is made from"),
        (ID | {"n": ("BIGINT!", {"sourceField": "cases", "default": 0}), "cases_why": "VARCHAR"},
         {}, "default would put another in its place"),
        (PART | {"n": ("HUGEINT!", {"measure": {"sum": "cases"}})}, {"grain": ["place"]},
         "where: .has cases."),
        # A count ends the trail of what it counts, and of nothing that is read beside it.
        (PART | {"counted": ("BIGINT", {"measure": {"count": "cases"}}),
                 "n": ("HUGEINT", {"expression": "counted + sum(cases)"})}, {"grain": ["place"]},
         "n is made from"),
        # The two ways for a column that only some withheld values leave missing.
        (ID | {"n": ("BOOLEAN", {"expression": "cases > 3 and people > 1"}),
               "cases_why": "VARCHAR"}, {},
         "`case when n is null then cases_why end` under reasonFor: n.*`case when cases is not"),
    ],
)  # fmt: skip
def test_a_table_that_loses_a_reason_is_refused(shop, fields, customs, said) -> None:
    with pytest.raises(ContractError, match=said):
        made(shop, fields, **customs)


SHOPS = {"code": "BIGINT!", "lane": "BIGINT!", "day": "DATE!", "nm": "VARCHAR"}
SALES = {"id": "VARCHAR!", "code": "BIGINT", "lane": "BIGINT*", "day": "DATE*"}
SALES |= {"code_why": ("VARCHAR", {"reasonFor": "code"})}
REST = ["lane", "day", "code", "code_why"]
NM = ("VARCHAR", {"from": "j.nm"})
NM_OR = ("VARCHAR!", {"from": "j.nm", "default": "no such shop"})
IS_THERE = ("BOOLEAN!", {"expression": "j.nm is not null"})
BY_ONE = {"joins": {"j": {"model": "int_one", "on": {"code": "code"}}}}
BY_KEY = {"joins": {"j": {"model": "int_shops",
                          "on": {"code": "code", "lane": "lane",
                                 "day": {"value": "2026-01-01"}}}}}  # fmt: skip
NEAREST = {"asofJoin": {"model": "int_shops", "equal": ["code", "lane"], "on_or_before": "day",
                        "key": "day"}}  # fmt: skip


@pytest.mark.parametrize(
    ("column", "customs", "needs"),
    [
        (NM, BY_ONE, "with nm under its reasonFor, or say required: true"),
        (NM_OR, BY_ONE, "nm is required, so nothing more is asked"),
        (IS_THERE, BY_ONE, "nm is required, so nothing more is asked"),
        (NM, BY_KEY, "with nm under its reasonFor"),
        (("VARCHAR", {"from": "int_one.nm"}), {}, "with nm under its reasonFor"),
        (("VARCHAR!", {"from": "int_one.nm", "default": "none"}), {}, "nm is required"),
        (("VARCHAR", {"from": "int_shops.nm"}), NEAREST, "with nm under its reasonFor"),
        (("VARCHAR", {"expression": "upper(j.nm)"}), BY_ONE, "with nm under its reasonFor"),
    ],
)
def test_a_join_by_a_withheld_key_keeps_its_reason(shop, column, customs, needs) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    one = {"code": "BIGINT!", "nm": "VARCHAR"}
    for name, fields in (("int_one", one), ("int_shops", SHOPS), ("int_sales", SALES)):
        table(shop, name, fields, source=None)
        shop.write(f"transform/models/intermediate/{name}.sql", "select 1")
    foreign = [{"type": "foreignKey", "to": "int_one.code"}]
    if not customs:  # a declared key needs no join
        shop.edit(
            "contracts/models/int_sales.odcs.yaml",
            lambda c: columns(c)["code"].update(relationships=foreign),
        )

    def made(fields, **more):
        table(shop, "int_made", {"id": "VARCHAR!"} | fields, source="int_sales",
              **(customs | more))  # fmt: skip
        return shop.generate()

    with pytest.raises(ContractError, match=f"nm is made from int_sales.code.*{needs}"):
        made({"nm": column})
    # Left out, or taken: a column that may be missing says so, and a required one no more.
    assert made({"nm": column}, leavesOut=REST)
    words = column[1]
    under = {} if column[0].endswith("!") else {"reasonFor": "nm"}
    assert made({"nm": (column[0], words), "why": ("VARCHAR", {"sourceField": "code_why"} | under)})


def test_without_the_word_the_feature_changes_nothing(shop, monkeypatch) -> None:
    """The example project of `covenant init` says no reasonFor."""
    with_it = shop.generate()
    monkeypatch.setattr(reasons, "check", lambda *_: None)
    monkeypatch.setattr(reasons, "check_said", lambda _: None)
    monkeypatch.setattr(reasons, "in_one_cell", list)
    monkeypatch.setattr(handed_on._Reader, "reason_for", lambda *_: ())
    assert shop.generate() == with_it


def test_a_flag_that_may_be_withheld_chooses_rows_by_has(shop) -> None:
    """The reason beside a figure is no way for a table with a grain, and `has` is."""
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    flags = {"place": "VARCHAR!", "people": "BIGINT", "ok": "BOOLEAN"}
    flags["ok_why"] = ("VARCHAR", {"reasonFor": "ok"})
    table(shop, "int_flags", flags, source=None)
    shop.write("transform/models/intermediate/int_flags.sql", "select 1")

    def made(*where):
        figure = ("HUGEINT", {"measure": {"sum": "people", "where": list(where)}})
        fields = PART | {"n": figure, "twice": ("HUGEINT", {"expression": "n * 2"})}
        table(shop, "int_made", fields, source="int_flags", grain=["place"])
        return shop.generate()

    with pytest.raises(ContractError, match=r"say \[ok, has ok\] there"):
        made("ok")
    assert made("ok", "has ok")


def test_the_word_goes_along_under_the_new_name(shop) -> None:
    fields = ID | {"n": ("BIGINT", {"sourceField": "cases"})}
    made(shop, fields | {"why": ("VARCHAR", {"sourceField": "cases_why"})})
    table(shop, "int_last", ID | {"m": ("BIGINT", {"sourceField": "n"}), "why": "VARCHAR"},
          source="int_made")  # fmt: skip
    found = shop.tables
    assert found["int_made"].column("why").custom(reasons.WORD) == "n"
    assert found["int_last"].column("why").custom(reasons.WORD) == "m"
    assert [one.value for one in found["int_last"].column("why").enum] == ["S", "U"]


def test_two_joins_of_one_model_keep_their_reasons_apart(shop) -> None:
    one = {"model": "int_places", "on": {"place": {"value": "x"}}}
    joins = {"p": BED["of_place"], "q": one}
    fields = ID | {
        "a": ("BIGINT", {"from": "p.beds"}),
        "b_why": ("VARCHAR", {"from": "q.beds_why"}),
    }
    with pytest.raises(ContractError, match="a is made from int_places.beds"):
        made(shop, fields, joins=joins)
    left = ["day", "cases", "people", "cases_why", "p.beds_why"]
    made(shop, fields, joins=joins, leavesOut=left)
    assert shop.tables["int_made"].column("b_why").custom(reasons.WORD) is None


def test_a_field_of_an_object_is_read_as_the_object(shop) -> None:
    info = {"logicalType": "object", "physicalType": "STRUCT(total BIGINT)"}
    given = {"place": "VARCHAR!", "info": "VARCHAR",
             "why": ("VARCHAR", {"enum": ["S"], "reasonFor": "info"})}  # fmt: skip
    made(shop, ID)
    table(shop, "int_places", given, source=None)
    shop.edit("contracts/models/int_places.odcs.yaml", lambda c: columns(c)["info"].update(info))
    for sql in ("info.total * 2", "src.info.total"):
        fields = ID | {"n": ("BIGINT", {"expression": sql})}
        table(shop, "int_made", fields, source="int_places")
        with pytest.raises(ContractError, match="n is made from int_places.info"):
            shop.generate()


def test_the_rows_served_now_keep_their_reasons(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d["build"].update(served_layers=["intermediate"]))
    fields = ID | {"was": ("BIGINT", {"sourceField": "cases"})}
    with pytest.raises(ContractError, match="was is made from"):
        made(shop, fields, source={"served": "int_counts"})
    made(shop, fields | {"cases_why": "VARCHAR"}, source={"served": "int_counts"})
    assert shop.tables["int_made"].column("cases_why").custom(reasons.WORD) == "was"


def test_a_column_with_a_dot_in_its_name_can_be_left_out(shop) -> None:
    made(shop, ID)
    table(shop, "int_places", ID | {"a.b": "BIGINT"}, source=None)
    table(shop, "int_made", ID, source="int_places", leavesOut=["a.b"])
    assert shop.generate()


# ------------------------------------------------------------------ a whole build


def keeping_reasons(shop, mart=lambda _: None) -> None:
    """The sample shop with its reasons: the next table keeps them, and the mart adds up what is
    known."""
    orders(shop)

    def silver(contract) -> None:
        columns(contract)["amount"].pop("required", None)
        contract["schema"][0]["properties"].append({"name": "why"})

    def gold(contract) -> None:
        mart(contract)
        sales = columns(contract)["sales"]
        sales.pop("required", None)
        for one in sales["customProperties"]:
            if one["property"] == "measure":
                one["value"] = {"sum": "amount", "where": ["has amount"]}

    shop.edit("contracts/models/int_orders.odcs.yaml", silver)
    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", gold)


@pytest.mark.usefixtures("no_pause")
def test_a_build_keeps_the_reason_and_holds_a_row_with_both(shop) -> None:
    keeping_reasons(shop)
    shop.sync()
    sent = [row(f"A{at}", amount=amount) for at, amount in enumerate(("S", "5.00", ""), 1)]
    land(shop, b"".join([HEADER, *sent]))
    run.build(shop.project)
    assert ask(shop, "select order_id, amount, why from intermediate.int_orders order by 1") == [
        ("A1", None, "S"), ("A2", Decimal("5.00"), None), ("A3", None, None)
    ]  # fmt: skip
    # That nothing is withheld any more is good news, and empties the column with the reasons.
    assert run._may_empty(shop.tables["orders"].column("why"), ())
    assert not run._may_empty(shop.tables["orders"].column("why"), {"amount"})
    assert run._may_empty(shop.tables["orders"].column("amount"), ()) is None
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


@pytest.mark.usefixtures("no_pause")
@pytest.mark.parametrize(("then", "held"), [("", True), ("7.00", False)])
def test_reasons_may_all_go_only_where_no_value_is_missing(shop, then, held) -> None:
    shop.edit("covenant.yaml", lambda d: d.pop("products"))
    anew = {"limit": "not judged", "reason": "the publisher corrects it"}
    keeping_reasons(shop, lambda contract: custom(contract, "mayChange", anew))
    fields = {"order_id": "VARCHAR!", "amount": "DECIMAL(18, 2)", "why": "VARCHAR"}
    table(shop, "fct_all", fields, source="int_orders", layer="marts", mayChange=anew)
    shop.sync()

    def send(amount: str) -> None:
        sent = [row(f"A{at:02}", amount=amount if at < 14 else "5.00") for at in range(24)]
        land(shop, b"".join([HEADER, *sent]))
        run.build(shop.project)

    send("S")
    if not held:
        send(then)
        return
    with pytest.raises(BuildHeld, match="fct_all.why holds nothing in 24 rows"):
        send(then)


BIG = "amount > 3 and status = 'shipped'"


@pytest.mark.usefixtures("no_pause")
@pytest.mark.parametrize(
    ("fields", "built"),
    [
        # A reason of its own, where only some withheld values leave it missing.
        ({"big": ("BOOLEAN", {"expression": BIG}),
          "big_why": ("VARCHAR", {"expression": "case when big is null then why end",
                                  "reasonFor": "big"}),
          "why": "VARCHAR"},
         [(False, None, "S"), (False, None, None), (None, "S", "S")]),
        # Missing with each withheld value.
        ({"big": ("BOOLEAN", {"expression": f"case when amount is not null then {BIG} end"}),
          "why": ("VARCHAR", {"reasonFor": ["amount", "big"]})},
         [(None, "S"), (False, None), (None, "S")]),
    ],
)  # fmt: skip
def test_a_column_that_is_sometimes_missing_with_a_value_can_be_built(shop, fields, built) -> None:
    shop.edit("covenant.yaml", lambda d: d.pop("products"))
    keeping_reasons(shop)
    fields = {"order_id": "VARCHAR!", "amount": "DECIMAL(18, 2)"} | fields
    table(shop, "fct_big", fields, source="int_orders", layer="marts")
    shop.sync()
    sent = [
        row("A1", amount="S"),
        row("A2", amount="5.00"),
        row("A3", status="shipped", amount="S"),
    ]
    land(shop, b"".join([HEADER, *sent]))
    run.build(shop.project)
    asked = ", ".join(name for name in fields if name not in ("order_id", "amount"))
    assert ask(shop, f"select {asked} from marts.fct_big order by order_id") == built
