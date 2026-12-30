"""What a contract promises and no check would hold is told by `covenant check`."""

import datetime as dt

import pytest
from conftest import columns
from models import table

from covenant import untested
from covenant.cli import main
from covenant.contracts import ContractError

RAW, MART = "contracts/orders.odcs.yaml", "contracts/models/fct_daily_sales.odcs.yaml"
WHY = "the till sends a sale again after a timeout"


def keyless(document: dict) -> None:
    for column in columns(document).values():
        column.pop("primaryKey", None)
        column.pop("primaryKeyPosition", None)


def check(shop) -> int:
    return main(["--root", str(shop.root), "check"])


def test_a_table_that_says_nothing_of_its_rows_is_refused(shop, capsys) -> None:
    assert untested.found(shop.tables) == []
    shop.edit(RAW, keyless)
    (said,) = untested.found(shop.tables)
    assert said.startswith(f"{RAW}, orders: nothing says what one of its rows is")
    shop.sync()
    assert check(shop) == 1
    assert "FAIL " + said in capsys.readouterr().err
    until = {"untested": {"warn_until": str(dt.date.today())}}
    shop.edit("covenant.yaml", lambda d: d.setdefault("sql", {}).update(levels=until))
    assert check(shop) == 0
    told = capsys.readouterr()
    assert "WARN " + said in told.out + told.err


def test_the_reason_for_no_key_is_written_down(shop) -> None:
    shop.edit(RAW, keyless)
    said = {"property": "noKey", "value": WHY}
    shop.edit(RAW, lambda d: d["customProperties"].append(said))
    assert untested.found(shop.tables) == []


@pytest.mark.parametrize(("value", "path"), [("", RAW), (WHY, MART)])
def test_a_reason_that_says_nothing_or_goes_with_a_key_is_refused(shop, value, path) -> None:
    if path == RAW:
        shop.edit(RAW, keyless)
    said = {"property": "noKey", "value": value}
    shop.edit(path, lambda d: d["customProperties"].append(said))
    with pytest.raises(ContractError, match="noKey gives a written reason"):
        _ = shop.tables


def test_what_else_says_which_row_is_which(cups) -> None:
    count = ("BIGINT", {"measure": {"count": "rows"}})
    table(cups, "int_shops", {"shop": "VARCHAR", "cups": count}, source="int_cups", grain=["shop"])
    table(cups, "int_all", {"cups": count}, source="int_cups", grain=[])
    table(cups, "int_lines", {"shop": "VARCHAR", "day": "DATE"}, source="int_cups")
    assert [said.split(":")[0] for said in untested.found(cups.tables)] == [
        "contracts/models/int_lines.odcs.yaml, int_lines"
    ]
    rule = {"name": "a_day_is_once", "metric": "duplicateValues", "mustBe": 0}
    rule |= {
        "arguments": {"properties": ["shop", "day"]},
        "dimension": "uniqueness",
        "description": "Once.",
    }
    cups.edit("contracts/models/int_lines.odcs.yaml",
              lambda d: d["schema"][0].update(quality=[rule]))  # fmt: skip
    assert untested.found(cups.tables) == []


@pytest.mark.parametrize(
    "weaker",
    [{"mustBe": 1}, {"mustBe": None, "mustBeLessThan": 1000},
     {"mustBe": None, "mustBeGreaterThan": 0}, {"severity": "warning"}],
)  # fmt: skip
def test_a_rule_that_lets_a_row_be_there_twice_is_no_key(cups, weaker) -> None:
    table(cups, "int_lines", {"shop": "VARCHAR", "day": "DATE"}, source="int_cups")
    rule = {"name": "a_day_is_once", "metric": "duplicateValues", "mustBe": 0, **weaker}
    rule |= {"arguments": {"properties": ["shop", "day"]}, "description": "Once."}
    rule = {word: value for word, value in rule.items() if value is not None}
    cups.edit("contracts/models/int_lines.odcs.yaml",
              lambda d: d["schema"][0].update(quality=[rule]))  # fmt: skip
    assert len(untested.found(cups.tables)) == 1
