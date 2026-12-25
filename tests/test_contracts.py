"""What a contract may say, and that a mistake in one is an error that names it."""

import re

import pytest

from covenant.column_types import canonical, duckdb_type
from covenant.contracts import ContractError


def raw(change):
    return lambda d: change(d["schema"][0], d)


def columns(d):
    return {c["name"]: c for c in d["schema"][0]["properties"]}


def custom(holder, key, value):
    holder.setdefault("customProperties", []).append({"property": key, "value": value})


BROKEN_RAW = [
    (lambda d: columns(d)["amount"].update(physicalType="MONEY"), "'MONEY' is not a DuckDB type"),
    (lambda d: columns(d)["status"].update(logicalType="date"), "does not match physicalType"),
    (lambda d: columns(d)["amount"].pop("description"), "amount: no description"),
    (lambda d: columns(d)["updated_at"].update(primaryKeyPosition=3), "must run 1, 2"),
    (lambda d: d["customProperties"].pop(), "names its catalogSource and member"),
    (lambda d: custom(d, "catalogSorce", "x"), "unknown customProperties catalogSorce"),
    (lambda d: custom(columns(d)["status"], "from", "a.b"), "raw columns are not derived"),
    (lambda d: custom(columns(d)["status"], "dateFormat", "%Y"), "dateFormat applies to DATE"),
    (lambda d: custom(columns(d)["status"], "mayBeAbsent", True), "column that is not required"),
    (lambda d: custom(d, "latestBy", "nope"), "no column nope"),
    (lambda d: custom(d, "grain", ["status"]), "grain belongs to a model contract"),
    (lambda d: d.pop("version"), "does not conform to odcs-json-schema"),
    (
        lambda d: d["schema"][0].update(quality=[{"metric": "rowCount", "mustBe": 0}]),
        "give a snake_case name or id",
    ),
]  # fmt: skip


@pytest.mark.parametrize(("change", "said"), BROKEN_RAW, ids=[s for _, s in BROKEN_RAW])
def test_a_mistake_in_a_raw_contract_is_refused_by_name(shop, change, said) -> None:
    shop.edit("contracts/orders.odcs.yaml", change)
    with pytest.raises(ContractError, match=re.escape(said)) as refused:
        _ = shop.tables
    assert "orders.odcs.yaml" in str(refused.value)


BROKEN_MODEL = [
    (lambda d: d["customProperties"].pop(1), "only a contract with a source is generated"),
    (lambda d: d["customProperties"][0].update(value="gold"), "covenant.yaml has no layer gold"),
    (lambda d: d["customProperties"][3].update(value=["nope"]), "grain names unknown columns"),
    (lambda d: custom(d, "latest", {"key": ["a"]}), "latest gives a key and an order"),
    (lambda d: custom(d, "derivedOutput", {"reason": "x"}), "derivedOutput gives a reason"),
]


@pytest.mark.parametrize(("change", "said"), BROKEN_MODEL, ids=[s for _, s in BROKEN_MODEL])
def test_a_mistake_in_a_model_contract_is_refused(shop, change, said) -> None:
    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", change)
    with pytest.raises(ContractError, match=re.escape(said)):
        _ = shop.tables


def test_every_fault_is_named_at_once(shop) -> None:
    shop.edit("contracts/orders.odcs.yaml", BROKEN_RAW[2][0])
    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", BROKEN_MODEL[1][0])
    with pytest.raises(ContractError) as refused:
        _ = shop.tables
    assert len(str(refused.value).splitlines()) == 2


def test_a_projects_own_properties_are_declared(shop) -> None:
    shop.edit("contracts/orders.odcs.yaml", lambda d: custom(d, "steward", "sales"))
    shop.edit("covenant.yaml", lambda d: d.update(custom_properties=["steward"]))
    assert shop.tables["orders"].custom("steward") == "sales"


def test_one_contract_may_hold_several_tables_with_their_own_properties(shop) -> None:
    def second(d):
        table = {**d["schema"][0], "name": "returns"}
        table["customProperties"] = [{"property": "member", "value": "returns.csv"}]
        d["schema"].append(table)

    shop.edit("contracts/orders.odcs.yaml", second)
    assert shop.tables["returns"].custom("member") == "returns.csv"
    assert shop.tables["orders"].custom("member") == "file"
    assert shop.tables["returns"].custom("catalogSource") == "shop-orders"


def test_config_typos_are_refused(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(layerz={}))
    with pytest.raises(ValueError, match="layerz"):
        _ = shop.project


@pytest.mark.parametrize(
    ("prop", "kind"),
    [
        ({"physicalType": "string"}, "VARCHAR"),
        ({"physicalType": "timestamp[s, tz=UTC]"}, "TIMESTAMP WITH TIME ZONE"),
        ({"physicalType": "list<item: string>", "items": {"physicalType": "string"}}, "VARCHAR[]"),
        (
            {
                "physicalType": "struct<a: int32>",
                "properties": [{"name": "a", "physicalType": "int32"}],
            },
            "STRUCT(a INTEGER)",
        ),
        ({"physicalType": "FLOAT[8]", "logicalType": "array"}, "FLOAT[8]"),
        ({"physicalType": "JSON", "logicalType": "object"}, "JSON"),
        ({"physicalType": "int", "logicalType": "integer"}, "INTEGER"),
    ],
)
def test_duckdb_and_arrow_spellings_are_read(prop, kind) -> None:
    assert duckdb_type(prop) == kind


@pytest.mark.parametrize("text", ["", "VARCHAR); drop table x", "read_csv('/x')", "nope"])
def test_a_type_is_never_more_than_a_type(text) -> None:
    with pytest.raises(ValueError):
        canonical(text)
