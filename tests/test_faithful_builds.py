"""The faults of test_faithful.py that only a whole build shows: what dbt and the gate make of a
rule, and what a table, a history and a copy hold in the end."""

import pytest
from builds import HEADER, land, row, served
from conftest import columns, custom
from models import rule, table

from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.contracts import ContractError
from covenant.guard import ContractSqlRefused
from covenant.transform import _handed

INT = "contracts/models/int_orders.odcs.yaml"
ORDERS = "contracts/orders.odcs.yaml"
MART = "contracts/models/fct_daily_sales.odcs.yaml"


def days(many: int, **more: str) -> bytes:
    """One order for each of so many days."""
    return b"".join(
        row(f"A{n}", f"2026-{1 + n // 28:02}-{1 + n % 28:02}", **more) for n in range(many)
    )


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_a_rule_is_asked_as_it_is_written(shop, tests_per) -> None:
    """A text that names a table was looked for as another one, which no row holds."""
    moved = "select count(*) from {object} where status = 'moved from orders'"
    shop.edit(ORDERS, lambda d: columns(d)["status"].pop("enum"))
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[rule("no_moved", moved)]))
    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per))
    shop.sync()
    land(shop, HEADER + row("A") + row("B", status="moved"))
    build(shop.project)
    first = served(shop)
    land(shop, HEADER + row("A") + row("B", status="moved from orders"))
    with pytest.raises(BuildFailed, match="no_moved"):
        build(shop.project)
    assert served(shop) == first


def test_a_part_of_a_query_with_the_name_of_a_table_is_refused(shop) -> None:
    named = "with int_orders as (select * from {object}) select count(*) from int_orders"
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[rule("none", named)]))
    with pytest.raises(ContractSqlRefused, match="takes the name of the table int_orders"):
        shop.generate()


def test_an_order_without_its_number_keeps_a_build_out(shop) -> None:
    """Where a part of a key is not required either, the key was unique with it."""
    shop.edit(ORDERS, lambda d: columns(d)["order_id"].pop("required"))
    shop.edit(INT, lambda d: custom(d, "filter", "order_id is not null"))
    table(shop, "int_changes", {"order_id": "VARCHAR!", "updated_at": "TIMESTAMP!"},
          source="stg_orders")  # fmt: skip
    shop.edit("contracts/models/int_changes.odcs.yaml",
              lambda d: columns(d)["order_id"].pop("required"))  # fmt: skip
    shop.sync()
    land(shop, HEADER + row("A"))
    build(shop.project)
    first = served(shop)
    land(shop, HEADER + row("A") + row(""))
    with pytest.raises(BuildFailed, match="unique_key"):
        build(shop.project)
    assert served(shop) == first


def test_the_gate_lets_through_what_its_limit_says_and_no_row_more(shop) -> None:
    """29% of 100 days is 29 of them."""
    shop.edit(MART, lambda d: custom(d, "mayLose", {"limit": "29%", "reason": "taken back"}))
    shop.sync()
    land(shop, HEADER + days(100))
    build(shop.project)
    given = days(100).splitlines(keepends=True)

    def without(many: int) -> bytes:
        gone = [line.replace(b"placed", b"cancelled") for line in given[:many]]
        return HEADER + b"".join([*gone, *given[many:]])

    first = served(shop)
    land(shop, without(30))
    with pytest.raises(BuildHeld):
        build(shop.project)
    assert served(shop) == first
    land(shop, without(29))
    build(shop.project)
    assert served(shop) != first


def test_the_gate_counts_a_list_that_becomes_no_value(shop) -> None:
    """DuckDB hashes [] as it does NULL, so a column could empty without a word."""
    seen = "case when max(status) = 'shipped' then cast([] as varchar[]) end"

    def with_seen(d) -> None:
        d["schema"][0]["properties"].append(
            {"name": "seen", "physicalType": "VARCHAR[]", "logicalType": "array",
             "items": {"logicalType": "string", "physicalType": "VARCHAR"}, "description": "d",
             "customProperties": [{"property": "expression", "value": seen}]}
        )  # fmt: skip

    shop.edit(MART, with_seen)
    shop.sync()
    land(shop, HEADER + days(20, status="shipped"))
    build(shop.project)
    first = served(shop)
    land(shop, HEADER + days(12) + b"".join(days(20, status="shipped").splitlines(True)[12:]))
    with pytest.raises(BuildHeld):
        build(shop.project)
    assert served(shop) == first


def test_a_share_a_little_below_its_limit_does_not_reach_it(shop) -> None:
    """99.9999% of the orders was 100 once it was written with a few digits."""
    most = (
        "select 100.0 * count(*) filter (where status <> 'x') / count(*) + 0.0000001 from {object}"
    )
    asked = rule("full", most, mustBe=100)
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[asked]))
    with pytest.raises(ContractSqlRefused):  # it says nothing of a table without rows
        shop.generate()
    asked["query"] = most.replace("/ count(*)", "/ greatest(count(*), 1)")
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[asked]))
    shop.sync()
    land(shop, HEADER + row("A"))
    with pytest.raises(BuildFailed, match=r"100\.0000001"):
        build(shop.project)


def test_the_filter_of_a_band_is_held_to_what_a_rule_is(shop) -> None:
    band = {"of": "rows", "over": "ordered_on", "share": "50%", "atLeast": 2, "last": 3}
    asked = {"name": "steady", "type": "custom", "engine": "covenant", "severity": "error"}

    def filtered(by: str) -> None:
        given = asked | {"implementation": {"band": band | {"filter": by}}}
        shop.edit(MART, lambda d: d["schema"][0].update(quality=[given]))

    filtered("orders > 0 or orders = 0")
    shop.generate()
    for by in (
        "nothing_there > 0",
        "(select count(*) from int_orders) = 1",
        "orders > 0; select 1",
    ):
        filtered(by)
        with pytest.raises((ContractSqlRefused, ContractError)):
            shop.generate()


def test_a_function_is_not_handed_a_value_that_arrow_changes(shop) -> None:
    table(shop, "int_long", {"order_id": "VARCHAR!", "n": "INTEGER"}, source="int_orders")
    model = shop.tables["int_long"]
    _handed(model, "n")
    whole = {"physicalType": "HUGEINT", "logicalType": "integer"}
    shop.edit("contracts/models/int_long.odcs.yaml", lambda d: columns(d)["n"].update(whole))
    with pytest.raises(ContractError, match="int_long.n is HUGEINT, which Arrow hands on as"):
        _handed(shop.tables["int_long"], "n")
