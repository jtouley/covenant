"""What a column takes over as it is, and a type that would make another value of it."""

import pytest
from conftest import columns
from models import ROWS, built, run, table

from covenant.column_types import carries
from covenant.contracts import ContractError
from covenant.guard import ContractSqlRefused

BEANS = {"cup": "INTEGER!", "n": "INTEGER", "seen": "TIMESTAMP", "weight": "DOUBLE"}


@pytest.fixture
def with_beans(cups):
    table(cups, "int_beans", BEANS)
    cups.write("transform/models/intermediate/int_beans.sql", "select 1")
    return cups


@pytest.mark.parametrize(
    ("given", "asked"),
    [
        ("INTEGER", "BIGINT"),
        ("BIGINT", "INTEGER"),  # one that is too large stops the build
        ("INTEGER", "DECIMAL(18,2)"),
        ("DECIMAL(9,2)", "DECIMAL(18,4)"),
        ("DECIMAL(9,2)", "DOUBLE"),
        ("FLOAT", "DOUBLE"),
        ("DATE", "TIMESTAMP"),
        ("INTEGER[]", "BIGINT[]"),
        ("FLOAT[3]", "FLOAT[]"),
        ("JSON", "VARCHAR"),
        ("UBIGINT", "HUGEINT"),
    ],
)
def test_a_wider_type_holds_the_same_value(given, asked) -> None:
    assert carries(given, asked)


@pytest.mark.parametrize(
    ("given", "asked"),
    [
        ("INTEGER", "VARCHAR"),
        ("VARCHAR", "INTEGER"),
        ("VARCHAR", "DATE"),
        ("BOOLEAN", "INTEGER"),
        ("DATE", "VARCHAR"),
        ("DOUBLE", "INTEGER"),
        ("DOUBLE", "DECIMAL(18,2)"),
        ("DOUBLE", "FLOAT"),
        ("DECIMAL(9,2)", "INTEGER"),
        ("DECIMAL(9,2)", "DECIMAL(18,1)"),
        ("TIMESTAMP", "DATE"),
        ("TIMESTAMP", "TIMESTAMP WITH TIME ZONE"),
        ("INTEGER[]", "VARCHAR[]"),
        ("VARCHAR[]", "VARCHAR"),
        ("VARCHAR", "VARCHAR[]"),
        ("TIME", "TIMESTAMP"),
    ],
)
def test_another_kind_and_one_that_loses_something_does_not(given, asked) -> None:
    assert not carries(given, asked)


def test_a_number_that_becomes_a_text_is_said_or_refused(with_beans) -> None:
    rows = {"int_beans": "(1, 10, null, null), (2, 2, null, null)) t(cup, n, seen, weight)"}
    for given in ({}, {"expression": "n"}, {"expression": "src.n"}):
        table(
            with_beans, "int_made", {"cup": "INTEGER!", "n": ("VARCHAR", given)}, source="int_beans"
        )
        with pytest.raises(ContractError) as refused:
            with_beans.generate()
        assert str(refused.value).endswith(
            "int_made: n is VARCHAR, and int_beans.n, which it takes over as it is, is INTEGER: "
            "a change of the values that nobody would see. Make it INTEGER here, or put "
            "expression: cast(n as varchar)"
        )
    said = {"expression": "cast(n as varchar)"}
    table(with_beans, "int_made", {"cup": "INTEGER!", "n": ("VARCHAR", said)}, source="int_beans")
    sql = with_beans.generate()["models/intermediate/int_made.sql"]
    assert sorted(run(sql, rows)) == [(1, "10"), (2, "2")]


TO_THE_CUP = {"beans": {"model": "int_beans", "on": {"cup": "cup"}}}
NEXT_TO = {"column": "price", "by": ["cup"]}


@pytest.mark.parametrize(
    ("field", "customs", "said"),
    [
        (("DATE", {"from": "beans.seen"}), {"joins": TO_THE_CUP},
         r"v is DATE, and int_beans.seen, which it takes over as it is by from, is TIMESTAMP"),
        (("VARCHAR", {"sourceField": "grade", "default": {"column": "cup"}}), {},
         "int_cups.cup, which it takes over as it is by default, is INTEGER.*in the model before"),
        (("INTEGER", {"previous": NEXT_TO}), {}, r"by previous, is DECIMAL\(9,2\)"),
        (("INTEGER", {"measure": {"max": "price"}}), {"grain": ["shop"]},
         r"int_cups.price, which it takes over as it is by measure, is DECIMAL\(9,2\)"),
    ],
)  # fmt: skip
def test_each_word_that_takes_a_value_over(with_beans, field, customs, said) -> None:
    own = {"shop": "VARCHAR!"} if "grain" in customs else {"cup": "INTEGER!"}
    table(with_beans, "int_made", {**own, "v": field}, **({"source": "int_cups"} | customs))
    with pytest.raises(ContractError, match=said):
        with_beans.generate()


def test_a_part_of_several_sources(with_beans) -> None:
    parts = [{"model": "int_cups", "columns": {"v": "price"}},
             {"model": "int_beans", "columns": {"v": "n"}}]  # fmt: skip
    table(with_beans, "int_made", {"cup": "INTEGER!", "v": "INTEGER"}, source=parts)
    said = r"int_cups.price.*put values: \{v: \{expression: cast\(price as integer\)\}\} in that"
    with pytest.raises(ContractError, match=said) as refused:
        with_beans.generate()
    assert "int_beans" not in str(refused.value).partition("int_made: ")[2]


def test_a_sum_and_a_count_are_figures_of_their_own(cups) -> None:
    fields = {
        "shop": "VARCHAR*",
        "cups": ("INTEGER", {"measure": {"count": "rows"}}),
        "spent": ("DOUBLE", {"measure": {"sum": "price"}}),
    }
    table(cups, "int_made", fields, source="int_cups", grain=["shop"])
    assert sorted(run(built(cups, "int_made"), ROWS)) == [("a", 3, 5.0), ("b", 1, 5.0)]


def test_so_is_one_right_above_staging(shop) -> None:
    def as_text(d):
        columns(d)["amount"].update(
            physicalType="VARCHAR", logicalType="string", description="The amount as it is shown."
        )

    shop.edit("contracts/models/int_orders.odcs.yaml", as_text)
    with pytest.raises(
        (ContractError, ContractSqlRefused),
        match="is DECIMAL.*: a change of the values that nobody",
    ):
        shop.generate()
