"""A name that is a column of the source and another value of the table: it means one thing."""

import pytest
from models import ROWS, built, run, table

from covenant.contracts import ContractError

DEARER = ("DECIMAL(9, 2)", {"expression": "cast(src.price + 100 as decimal(9, 2))"})
SPENT = ("DECIMAL(9, 2)", {"measure": {"sum": "price"}})
OPEN = r"n reads price, which is a column of int_cups and another value in this table. Write src\."


@pytest.mark.parametrize(
    ("fields", "customs"),
    [
        ({"cup": "INTEGER!", "price": DEARER, "n": ("BOOLEAN", {"expression": "price > 50"})}, {}),
        ({"cup": "INTEGER!", "n": ("BOOLEAN", {"expression": "PRICE > 50"}), "price": DEARER}, {}),
        ({"cup": "INTEGER!", "price": ("DECIMAL(9, 2)", {"default": 1}),
          "n": ("BOOLEAN", {"expression": "price is null"})}, {}),
        ({"shop": "VARCHAR!", "price": SPENT, "n": ("DOUBLE", {"expression": "price / 2"})},
         {"grain": ["shop"]}),
        ({"shop": "VARCHAR!", "day": "DATE*", "price": DEARER,
          "n": ("BOOLEAN", {"expression": "price > 50"})},
         {"latest": {"key": ["shop"], "order": ["day desc", "cup"]}}),
        ({"cup": "INTEGER!", "price": DEARER, "n": ("BOOLEAN", {"expression": "price > 50"})},
         {"keep": ["n"]}),
    ],
)  # fmt: skip
def test_an_expression_that_could_read_either_is_refused(cups, fields, customs) -> None:
    table(cups, "int_made", fields, **({"source": "int_cups"} | customs))
    with pytest.raises(ContractError, match=OPEN):
        cups.generate()


def made(shop, fields: dict, **customs) -> list[tuple]:
    """As models.made, but the SQL is not judged first: one case calls a refused function."""
    table(shop, "int_made", fields, **({"source": "int_cups"} | customs))
    return sorted(run(built(shop, "int_made"), ROWS), key=str)


def test_each_is_read_where_it_is_said_which(cups) -> None:
    fields = {
        "cup": "INTEGER!",
        "price": DEARER,
        "was": ("DECIMAL(9, 2)", {"expression": "src.price * 1"}),
        "dearer": ("DECIMAL(9, 2)", {"expression": "src.price + 100"}),
        "is_dear": ("BOOLEAN", {"expression": "dearer > 102"}),
    }
    assert made(cups, fields, keep=["is_dear"]) == [
        (2, 103, 3, 103, True),
        (4, 105, 5, 105, True),
    ]


def test_an_aggregate_reads_the_source_for_no_other_column_can_stand_there(cups) -> None:
    fields = {
        "shop": "VARCHAR!",
        "price": SPENT,
        "most": ("DECIMAL(9, 2)", {"expression": "max(price) + 0"}),
        "notes": ("BIGINT", {"expression": "len(list(cup order by price) filter (price > 2))"}),
    }
    assert made(cups, fields, grain=["shop"]) == [("a", 5, 3, 1), ("b", 5, 5, 1)]


def test_a_value_of_a_lambda_is_its_own(cups) -> None:
    said = {"expression": "list_transform(notes, lambda price: upper(price))"}
    assert made(cups, {"cup": "INTEGER!", "price": DEARER, "loud": ("VARCHAR[]", said)})[0][2] == [
        "SOUR",
        "SWEET",
    ]


def test_filter_latest_measures_and_neighbours_are_of_the_source(cups) -> None:
    grade = ("VARCHAR", {"expression": "upper(grade)"})
    fields = {"cup": "INTEGER!", "grade": grade}
    assert made(cups, fields, filter="grade = 'good'") == [(1, "GOOD")]
    assert made(cups, fields, filter="grade = 'GOOD'") == []
    shown = {"shop": "VARCHAR!", "day": ("DATE", {"expression": "date '2030-01-01' - cup"})}
    fields = shown | {"cup": "INTEGER"}
    latest = {"key": ["shop"], "order": ["day desc", "cup"]}
    assert [row[2] for row in made(cups, fields, latest=latest)] == [3, 4]
    fields = {
        "shop": "VARCHAR!",
        "is_hot": ("BOOLEAN", {"expression": "bool_and(not src.is_hot)"}),
        "hot": ("BIGINT", {"measure": {"count": "rows", "where": ["is_hot"]}}),
    }
    assert made(cups, fields, grain=["shop"]) == [("a", False, 2), ("b", None, 0)]
    before = {"previous": {"column": "grade", "by": ["cup"]}}
    fields = {"cup": "INTEGER!", "grade": grade, "before": ("VARCHAR", before)}
    assert [row[2] for row in made(cups, fields)] == [None, "good", "bad", None]


def test_keep_is_of_the_table_itself(cups) -> None:
    turned = ("BOOLEAN", {"expression": "not coalesce(is_big, false)"})
    assert made(cups, {"cup": "INTEGER!", "is_big": turned}, keep=["is_big"]) == [
        (2, True),
        (3, True),
    ]
    none = ("BOOLEAN", {"measure": {"every": "is_big"}})
    fields = {"shop": "VARCHAR!", "is_big": none}
    assert made(cups, fields, grain=["shop"], keep=["is_big"]) == [("b", True)]
