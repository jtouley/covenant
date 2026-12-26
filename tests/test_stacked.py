"""A source of several models, each part with its own rows and values, against SQL by hand."""

import pytest
from models import ROWS, built, run, table

from covenant.contracts import ContractError
from covenant.guard import ContractSqlRefused
from covenant.sqlrules import Judge

BEANS = "('x', 9, 250.0), ('y', 8, null), (null, 7, 30.0)) t(maker, bag, grams)"
SHUT = "('b', 'full'), (null, 'gone')) t(shop, why)"
KINDS = {"kind": "VARCHAR!", "id": "INTEGER!", "said": "VARCHAR", "price": "DOUBLE"}


@pytest.fixture
def beans(cups):
    table(cups, "int_beans", {"maker": "VARCHAR", "bag": "INTEGER!", "grams": "DOUBLE"})
    table(cups, "int_shut", {"shop": "VARCHAR!", "why": "VARCHAR"})
    return cups


def questions() -> list[dict]:
    return [
        {
            "model": "int_cups",
            "columns": {"id": "cup"},
            "values": {"kind": "dear", "said": {"expression": "shop || ' asks ' || price"}},
            "filter": "price > 2 or grade is null",
            "matching": [{"model": "int_shut", "on": {"shop": "shop"}, "rows": "drop"}],
        },
        {
            "model": "int_cups",
            "columns": {"id": "cup"},
            "values": {"kind": "hot", "said": None, "price": {"expression": "price * 2"}},
            "filter": "is_hot",
        },
        {
            "model": "int_beans",
            "columns": {"id": "bag"},
            "values": {"kind": "bean", "said": {"expression": "upper(maker)"}, "price": None},
        },
    ]


def made(shop, listed: list[dict], fields=KINDS, **rows: str) -> list[tuple]:
    table(shop, "int_made", fields, source=listed)
    shop.generate()  # judges the SQL
    given = {**ROWS, "int_beans": BEANS, "int_shut": SHUT, **rows}
    return sorted(run(built(shop, "int_made"), given), key=str)


BY_HAND = """
select 'dear' as kind, cup as id, shop || ' asks ' || price as said, cast(price as double) as price
from int_cups as c where (price > 2 or grade is null)
    and not exists (select 1 from int_shut as s where s.shop = c.shop)
union all
select 'hot', cup, null, price * 2 from int_cups where is_hot
union all
select 'bean', bag, upper(maker), null from int_beans"""


def test_each_part_has_its_own_rows_and_values(beans) -> None:
    given = {**ROWS, "int_beans": BEANS, "int_shut": SHUT}
    found = made(beans, questions())
    assert found == sorted(run(BY_HAND, given), key=str)
    assert ("dear", 2, "a asks 3.00", 3) in found and ("dear", 3, None, None) in found
    assert ("hot", 2, None, 6) in found and ("bean", 7, None, None) in found
    # A model without rows leaves the rows of the others.
    none = made(beans, questions(), int_cups=ROWS["int_cups"] + " where cup < 0")
    assert [row[:2] for row in none] == [("bean", 7), ("bean", 8), ("bean", 9)]


def test_a_part_keeps_or_drops_by_a_match_and_takes_a_setting(beans) -> None:
    beans.edit("covenant.yaml", lambda d: d.update(settings={"dear_from": {"type": "DOUBLE"}}))
    kept, _, bean = questions()
    kept["matching"][0]["rows"] = "keep"
    bean["values"]["price"] = "$dear_from"
    bean["values"]["said"] = {"expression": "case when grams > $dear_from then maker end"}
    table(beans, "int_made", KINDS, source=[kept, bean])
    sql = beans.generate()["models/intermediate/int_made.sql"]
    call = '{{ covenant_setting(var("dear_from"), "dear_from", "DOUBLE") }}'
    assert sql.count(call) == 2
    given = {**ROWS, "int_beans": BEANS, "int_shut": SHUT}
    assert sorted(run(sql.replace(call, "cast('100' as double)"), given), key=str) == [
        ("bean", 7, None, 100),
        ("bean", 8, None, 100),
        ("bean", 9, "x", 100),
        ("dear", 4, "b asks 5.00", 5),
    ]


@pytest.mark.parametrize(
    ("more", "said"),
    [
        ({"values": {"kind": "x", "said": {"expression": "grade"}}}, "put it in columns: {said: g"),
        ({"values": {"kind": "x", "said": {"expression": "'x'"}}}, "is a fixed value; give it wit"),
        ({"values": {"kind": "x", "said": {"sql": "grade"}}}, "a value is fixed, null, or {expr"),
        ({"values": {"kind": "x", "said": {"expression": 1}}}, "a value is fixed, null, or {expr"),
        ({"values": ["kind"]}, "each source of a list is {model"),
        ({"latest": {}}, "each source of a list is {model"),
        ({"matching": [{"model": "int_shut", "on": {"shop": "shop"}, "rows": "some"}]},
         "source 1, int_cups: matching: rows is keep"),
        ({"matching": [{"model": "int_shut", "on": {"kind": "shop"}, "rows": "drop"}]},
         "source 1, int_cups: int_cups has no column kind"),
    ],
)  # fmt: skip
def test_a_part_that_says_it_another_way_is_refused(beans, more, said) -> None:
    first, second, _ = questions()
    with pytest.raises(ContractError, match=said):
        made(beans, [first | more, second])


@pytest.mark.parametrize(
    ("more", "said"),
    [
        # Of this part's model, and no column of the table or of another part.
        ({"filter": "maker = 'x'"}, "int_made.source 1, int_cups: filter: .*maker"),
        ({"filter": "kind = 'x'"}, "int_made.source 1, int_cups: filter: .*kind"),
        ({"filter": "random() > 0.5"}, "random is not on the list of allowed functions"),
        ({"filter": "sum(price) > 1"}, "filter: .*asks for a figure, or for other rows"),
        ({"filter": "row_number() over (order by cup) = 1"}, "asks for a figure, or for other r"),
        ({"values": {"kind": "x", "said": {"expression": "max(grade)"}}},
         "said: .*it is a figure of several rows"),
    ],
)  # fmt: skip
def test_the_sql_of_a_part_reads_its_own_model_row_by_row(beans, more, said) -> None:
    first, second, _ = questions()
    with pytest.raises(ContractSqlRefused, match=said) as refused:
        made(beans, [first | more, second])
    assert "contracts/models/int_made.odcs.yaml" in str(refused.value)


def test_the_sql_of_a_part_leaves_no_ties_among_the_rows_of_its_model(beans) -> None:
    """As that of a table: each part holds the rows of one model, whose contract says the key."""
    first, second, third = questions()

    def part(order: str) -> dict:
        said = f"cast(row_number() over (partition by shop order by {order}) as varchar)"
        return second | {"values": {"kind": "hot", "said": {"expression": said}}}

    with pytest.raises(
        ContractSqlRefused, match="source 2, int_cups: said: .*row_number: its order leaves ties"
    ):
        made(beans, [first, part("day"), third])
    assert len(made(beans, [first, part("day, cup"), third])) > 0


def test_the_gate_reads_the_sql_of_each_part(beans) -> None:
    """A rule in a part is one like any other, and each part is counted by itself."""
    made(beans, questions())
    fields = {"cup": "INTEGER!", "is_dear": ("BOOLEAN", {"expression": "price > 2"})}
    table(beans, "int_dear", fields, source="int_cups")
    (found,) = [f for f in Judge(beans.project).findings() if f.kind == "repeated_rule"]
    assert "`price > 2` stands in int_dear" in str(found) and "int_made" in str(found)
    first, second, _ = questions()
    long = " || ".join(["upper(grade)"] * 7)
    second["values"]["said"] = {"expression": long}
    made(beans, [first, second])
    said = [str(f) for f in Judge(beans.project).findings() if f.kind == "by_hand"]
    assert any("int_made.source 2, int_cups: said holds 13 calls" in one for one in said)


def test_the_layers_hold_the_models_that_a_part_matches(beans) -> None:
    first, second, _ = questions()
    first["matching"] = [{"model": "fct_daily_sales", "on": {"day": "ordered_on"}, "rows": "keep"}]
    with pytest.raises(ContractError, match=r"int_made \(intermediate\) reads fct_daily_sales"):
        made(beans, [first, second])
