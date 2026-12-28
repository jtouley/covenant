"""Which rows break a rule: the keys in broken_rows.json, and who gets none."""

import json
from pathlib import Path

import duckdb
import pytest
from conftest import columns
from models import table

from covenant import broken_rows
from covenant.contracts import ContractError
from covenant.guard import ContractSqlRefused
from covenant.quality import checks

CUPS = "contracts/models/int_cups.odcs.yaml"
ROWS = """
    (1, 'a', 'good', 2.00), (2, 'a', 'burnt', -1.00), (3, null, 'good', 3.00),
    (3, 'c', 'good', 4.00), (null, 'c', 'burnt', 5.00)
"""
OWN = {
    "name": "price_above_zero",
    "type": "sql",
    "description": "Every price is above zero.",
    "dimension": "accuracy",
    "query": "select cup from {object} where price <= 0",
    "mustBe": 0,
    "customProperties": [{"property": "listsBroken", "value": True}],
}


@pytest.fixture
def bad_cups(shop):
    """A table whose rows break a rule of each kind."""
    fields = {
        "cup": "INTEGER!",
        "shop": ("VARCHAR*", {"to": "int_shops.shop"}),
        "grade": ("VARCHAR", {"enum": ["good", "bad"]}),
        "price": "DECIMAL(9, 2)",
    }
    table(shop, "int_shops", {"shop": "VARCHAR!"})
    table(shop, "int_cups", fields)
    ruled(shop, OWN)
    return shop


def ruled(shop, *rules: dict) -> None:
    shop.edit(CUPS, lambda d: d["schema"][0].update(quality=list(rules)))


def written(shop, tmp_path: Path, rows: str = ROWS) -> dict:
    tables = shop.tables
    warehouse = tmp_path / "warehouse.duckdb"
    with duckdb.connect(str(warehouse)) as con:
        con.execute("create schema intermediate")
        con.execute(
            f"create table intermediate.int_cups as from (values {rows}) t(cup, shop, grade, price)"
        )
        con.execute("create table intermediate.int_shops as select 'a' as shop")
    held = tables["int_cups"]
    asked = [(held, check) for check in checks(held, tables, promises=True)]
    path = broken_rows.write(tmp_path, tables, asked, warehouse)
    return json.loads(path.read_text()) if path else {}


def test_each_check_names_the_keys_of_the_rows_that_break_it(bad_cups, tmp_path) -> None:
    found = written(bad_cups, tmp_path)
    keys = {
        name.removeprefix("int_cups."): [row["cup"] for row in held["first"]]
        for name, held in found.items()
    }
    assert keys == {
        "unique_key": [3],
        "not_null_cup": [None],
        "not_null_shop": [3],
        "enum_grade": [2, None],
        "shop_in_int_shops": [3, None],
        "price_above_zero": [2],
    }
    assert found["int_cups.price_above_zero"] == {
        "rule": "Every price is above zero.",
        "rows": 1,
        "first": [{"cup": 2}],
    }


def test_a_limit_and_a_column_that_is_unique_name_theirs(bad_cups, tmp_path) -> None:
    def limited(d) -> None:
        columns(d)["price"].update(logicalTypeOptions={"minimum": 0}, unique=True)

    bad_cups.edit(CUPS, limited)
    rows = "(1, 'a', 'good', 2), (2, 'a', 'good', 2), (3, 'a', 'good', -1), (4, 'a', 'good', null)"
    found = written(bad_cups, tmp_path, rows)
    assert [row["cup"] for row in found["int_cups.unique_price"]["first"]] == [1, 2]
    (limit,) = (held for name, held in found.items() if "minimum" in name or "between" in name)
    assert limit["first"] == [{"cup": 3}]


def test_only_the_first_rows_are_listed_and_all_are_counted(bad_cups, tmp_path) -> None:
    rows = ", ".join(f"({cup}, 'a', 'good', 0)" for cup in range(50, 0, -1))
    held = written(bad_cups, tmp_path, rows)["int_cups.price_above_zero"]
    assert held["rows"] == 50
    assert [row["cup"] for row in held["first"]] == list(range(1, 21))


@pytest.mark.parametrize("hidden", ["private", "derivedOutput"])
def test_a_private_project_and_derived_output_list_nothing(bad_cups, tmp_path, hidden) -> None:
    if hidden == "private":
        bad_cups.edit("covenant.yaml", lambda d: d.setdefault("build", {}).update(private=True))
    else:
        pooled = {"reason": "r", "reviewed": "2026-01-01", "minimumRows": 5}
        said = {"property": hidden, "value": pooled}
        bad_cups.edit(CUPS, lambda d: d["customProperties"].append(said))
    assert written(bad_cups, tmp_path) == {}
    assert not (tmp_path / broken_rows.FILE).exists()


def test_rows_that_hold_every_rule_leave_no_file(bad_cups, tmp_path) -> None:
    assert written(bad_cups, tmp_path, "(1, 'a', 'good', 2.00)") == {}


@pytest.mark.parametrize(
    ("query", "said"),
    [
        ("select count(*) as cup from {object} where price <= 0", "with no rows"),
        ("select cup, price from {object} where price <= 0", "selects the primary key of int_cups"),
        ("select shop from {object} where price <= 0", "selects the primary key of int_cups"),
    ],
)
def test_a_query_that_selects_no_keys_is_refused(bad_cups, query, said) -> None:
    ruled(bad_cups, OWN | {"query": query})
    with pytest.raises(ContractSqlRefused, match=said):
        bad_cups.generate()


@pytest.mark.parametrize(
    ("customs", "said"),
    [
        ({"listBroken": True}, "listBroken"),
        ({"listsBroken": False}, "listsBroken is true"),
        ({"listsBroken": "yes"}, "listsBroken is true"),
    ],
)
def test_a_property_that_says_nothing_is_refused(bad_cups, customs, said) -> None:
    listed = [{"property": name, "value": value} for name, value in customs.items()]
    ruled(bad_cups, OWN | {"customProperties": listed})
    with pytest.raises(ContractError, match=said):
        bad_cups.generate()
