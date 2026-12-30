"""The contracts against the project's own Arrow schemas."""

import sys

import pyarrow as pa
import pytest
from conftest import columns

from covenant import arrow
from covenant.cli import main

RAW = "contracts/orders.odcs.yaml"
FIELDS = {
    "order_id": pa.field("order_id", pa.string(), nullable=False),
    "updated_at": pa.field("updated_at", pa.timestamp("us"), nullable=False),
    "ordered_on": pa.field("ordered_on", pa.date32(), nullable=False),
    "status": pa.field("status", pa.string(), nullable=False),
    "amount": pa.field("amount", pa.decimal128(18, 2), nullable=False),
}


@pytest.fixture
def written(shop, monkeypatch):
    """The shop with a module of its own that holds an Arrow schema."""
    module = type(sys)("shop_schemas")
    monkeypatch.setitem(sys.modules, "shop_schemas", module)

    def hold(nullable="compare", **changed):
        fields = {**FIELDS, **changed}
        module.HELD = {"orders": pa.schema([f for f in reversed(fields.values()) if f])}
        setting = {"schemas": "shop_schemas:HELD", "nullable": nullable}
        shop.edit("covenant.yaml", lambda d: d.update(arrow=setting))
        return arrow.compared(shop.project)[0]

    hold.module, hold.shop = module, shop
    return hold


def test_the_order_of_columns_says_nothing(written) -> None:
    assert written() == []


@pytest.mark.parametrize(
    ("changed", "said"),
    [
        ({"status": None}, "the code has no status"),
        ({"more": pa.field("more", pa.string())}, "the contract has no more"),
        (
            {"amount": pa.field("amount", pa.float64(), nullable=False)},
            "amount is DECIMAL(18, 2) in the contract and double in the code",
        ),
        (
            {"status": pa.field("status", pa.string())},
            "status is required in the contract and nullable in the code",
        ),
    ],
)
def test_each_difference_is_named(written, capsys, changed, said) -> None:
    (found,) = written(**changed)
    assert said in found
    assert "contracts/orders.odcs.yaml, orders" in found
    assert main(["--root", str(written.shop.root), "check"]) == 1
    assert said in capsys.readouterr().err


def test_nullable_fields_can_be_left_out_of_it(written) -> None:
    assert written("ignore", status=pa.field("status", pa.string())) == []


def test_a_type_is_compared_inside_a_list_and_an_object(written) -> None:
    def nested(d):
        leaf = {"name": "at", "physicalType": "timestamp[s, tz=UTC]", "logicalType": "timestamp"}
        items = {"physicalType": "struct<at: timestamp[s, tz=UTC]>", "logicalType": "object"}
        items["properties"] = [leaf]
        kind = "list<item: struct<at: timestamp[s, tz=UTC]>>"
        columns(d)["status"].update(physicalType=kind, logicalType="array", items=items)
        columns(d)["status"].pop("enum")

    written.shop.edit(RAW, nested)
    as_unit = lambda unit: pa.list_(pa.struct([("at", pa.timestamp(unit, tz="UTC"))]))  # noqa: E731
    assert written("ignore", status=pa.field("status", as_unit("s"))) == []
    (found,) = written("ignore", status=pa.field("status", as_unit("us")))
    assert "status[].at is timestamp[s, tz=UTC] in the contract and timestamp[us" in found


def test_whether_an_item_may_be_empty_is_compared_where_the_contract_says_it(written) -> None:
    def listed(kind, **items):
        def change(d):
            status = columns(d)["status"]
            status.pop("enum", None)
            status.update(physicalType=kind, logicalType="array")
            status["items"] = {"logicalType": "string", "physicalType": "VARCHAR", **items}

        written.shop.edit(RAW, change)
        never = pa.list_(pa.field("item", pa.string(), nullable=False))
        return written(status=pa.field("status", never, nullable=False))

    assert listed("VARCHAR[]") == []
    assert listed("VARCHAR[]", required=True) == []
    (found,) = listed("VARCHAR[]", required=False)
    assert "status[] is not required in the contract and not nullable in the code" in found


def test_what_is_judged_by_nothing_is_said(written) -> None:
    written()
    written.module.HELD["spare"] = pa.schema([])
    assert arrow.compared(written.shop.project)[1] == ["no contract for the schema of spare"]


def test_a_setting_that_compares_nothing_is_refused(written, monkeypatch) -> None:
    written()
    written.module.HELD = {"spare": pa.schema([])}
    with pytest.raises(ValueError, match="names no contract's table"):
        arrow.compared(written.shop.project)
    written.module.HELD = {"orders": "a string"}
    with pytest.raises(ValueError, match="is no mapping of table names to pyarrow.Schema"):
        arrow.compared(written.shop.project)
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    with pytest.raises(ValueError, match="add pyarrow to this environment"):
        arrow.compared(written.shop.project)


def test_covenant_starts_without_pyarrow(shop, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    assert arrow.compared(shop.project) == ([], [])
