"""`leavesOut`: each column of the source is taken, or named as one that is not."""

import pytest
from models import table

from covenant.contracts import ContractError

SOURCE = {
    "order_id": "VARCHAR!",
    "status": "VARCHAR",
    "amount": "INTEGER",
    "note": "VARCHAR",
    "seen": "TIMESTAMP",
}
TAKEN = {
    "id": ("VARCHAR!", {"sourceField": "order_id"}),
    "is_open": ("BOOLEAN", {"expression": "src.status = 'open'"}),
    "is_big_and_open": ("BOOLEAN", {"expression": "is_open and Amount > 5"}),
}


def made(shop, left, fields=TAKEN, **customs):
    table(shop, "int_source", SOURCE)
    table(shop, "int_made", fields, source="int_source", leavesOut=left, **customs)
    return shop.generate()


def test_a_column_counts_as_taken_wherever_a_column_reads_it(shop) -> None:
    said = made(shop, ["note", "seen"], filter="note is null")["models/intermediate/int_made.sql"]
    table(shop, "int_made", TAKEN, source="int_source", filter="note is null")
    assert shop.generate()["models/intermediate/int_made.sql"] == said


def test_none_left_out_is_said_too(shop) -> None:
    all_ = TAKEN | {"note": "VARCHAR", "seen": "TIMESTAMP"}
    assert made(shop, [], all_)


def test_a_figure_takes_what_it_is_made_from(shop) -> None:
    fields = {
        "status": "VARCHAR!",
        "paid": ("HUGEINT", {"measure": {"sum": "amount"}}),
        "last_note": ("VARCHAR", {"measure": {"last": "note", "by": ["seen", "order_id"]}}),
    }
    table(shop, "int_source", SOURCE | {"status": "VARCHAR*", "seen": "TIMESTAMP!"})
    table(shop, "int_made", fields, source="int_source", leavesOut=[], grain=["status"])
    assert shop.generate()


@pytest.mark.parametrize(
    ("left", "said"),
    [
        (["note"], "no column here is made from seen of int_source. Take it, or name it"),
        ([], "no column here is made from note, seen"),
        (["note", "seen", "amount"], "leavesOut names amount, which a column here is made from"),
        (["note", "seen", "colour"], "leavesOut: int_source has no column colour"),
        ("note", "leavesOut lists the columns"),
        ([1], "leavesOut lists the columns"),
    ],
)
def test_a_column_that_nobody_decided_on_is_refused(shop, left, said) -> None:
    with pytest.raises(ContractError, match=said):
        made(shop, left)


def test_a_star_takes_no_column_by_its_name(shop) -> None:
    """A table that was accepted with `columns(...)` stays accepted."""
    fields = {"id": TAKEN["id"]}
    fields["most"] = ("INTEGER", {"expression": "greatest(*columns('^amount$'), 0)"})
    assert made(shop, ["status", "amount", "note", "seen"], fields)
