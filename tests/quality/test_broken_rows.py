"""Which rows break a rule: the keys in broken_rows.json, and who gets none."""

import json
from pathlib import Path

import duckdb
import pytest
from conftest import columns
from models import table

from covenant import broken_rows
from covenant.build import release, run
from covenant.contracts import ContractError
from covenant.guard import ContractSqlRefused
from covenant.quality import Check, checks, measure, results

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


def made(tmp_path: Path, rows: str = ROWS) -> Path:
    warehouse = tmp_path / "warehouse.duckdb"
    with duckdb.connect(str(warehouse)) as con:
        con.execute("create schema intermediate")
        con.execute(
            f"create table intermediate.int_cups as from (values {rows}) t(cup, shop, grade, price)"
        )
        con.execute("create table intermediate.int_shops as select 'a' as shop")
    return warehouse


def written(shop, tmp_path: Path, rows: str = ROWS) -> dict:
    tables, warehouse = shop.tables, made(tmp_path, rows)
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


def test_rows_alike_in_several_columns_are_listed_without_a_value_too(bad_cups, tmp_path) -> None:
    both = {"metric": "duplicateValues", "arguments": {"properties": ["shop", "price"]}}
    ruled(bad_cups, {"name": "apart", "type": "library", "mustBe": 0} | both)
    rows = "(1, 'a', 'good', null), (2, 'a', 'good', null), (3, 'a', 'good', 2)"
    listed = written(bad_cups, tmp_path, rows)["int_cups.apart"]["first"]
    assert listed == [{"cup": 1}, {"cup": 2}]


def test_only_the_first_rows_are_listed_and_all_are_counted(bad_cups, tmp_path) -> None:
    rows = ", ".join(f"({cup}, 'a', 'good', 0)" for cup in range(50, 0, -1))
    held = written(bad_cups, tmp_path, rows)["int_cups.price_above_zero"]
    assert held["rows"] == 50
    assert [row["cup"] for row in held["first"]] == list(range(1, 21))


def test_a_rule_of_a_column_names_it_in_what_it_lists_too(bad_cups, tmp_path) -> None:
    query = "select cup from {object} where {property} <= 0"
    ruled(bad_cups)
    bad_cups.edit(CUPS, lambda d: columns(d)["price"].update(quality=[OWN | {"query": query}]))
    bad_cups.generate()
    assert written(bad_cups, tmp_path)["int_cups.price_above_zero"]["first"] == [{"cup": 2}]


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


ENUM, PRICE = "odcs__int_cups__enum_grade", "odcs__int_cups__price_above_zero"


@pytest.fixture
def asked(monkeypatch) -> list[str]:
    """The checks that the warehouse is asked."""
    found, sql = [], Check.sql
    monkeypatch.setattr(
        Check, "sql", lambda self, known: found.append(self.name) or sql(self, known)
    )
    return found


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_a_rule_that_only_warns_is_not_worked_out_again_once_dbt_passed_it(
    bad_cups, tmp_path, asked, tests_per
) -> None:
    bad_cups.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per))
    enum = ENUM if tests_per == "rule" else "odcs__int_cups__warnings"
    price = PRICE if tests_per == "rule" else "odcs__int_cups"
    tables, warehouse = bad_cups.tables, made(tmp_path)

    def judged(said: str) -> dict[str, tuple]:
        asked.clear()
        statuses = {enum: said, price: "pass"}
        found = results(tables, statuses, measure(warehouse, tables, statuses))
        return {r.rule: (r.status, r.value) for r in found}

    # An error rule is asked of the warehouse all the same, and what it breaks has failed.
    held = judged("pass")
    assert held["enum_grade"] == ("pass", 0) and held["price_above_zero"] == ("fail", 1)
    assert "enum_grade" not in asked and "price_above_zero" in asked
    held = judged("warn")
    assert held["enum_grade"] == ("warn", 2) and asked.count("enum_grade") == 1


def test_promises_are_measured_for_a_refusal_and_not_for_a_build_that_passed(
    bad_cups, tmp_path, asked
) -> None:
    tables, warehouse = bad_cups.tables, made(tmp_path)
    statuses = {ENUM: "warn", PRICE: "pass"}
    quality = results(tables, statuses, measure(warehouse, tables, statuses))
    asked.clear()
    item = {"node": ENUM, "status": "warn", "message": ""}
    run._broken(tmp_path, tables, quality, release.Verdict(warnings=[item]))
    listed = json.loads((tmp_path / broken_rows.FILE).read_text())
    assert asked == [] and "int_cups.enum_grade" in listed
    refused = release.Verdict(rule_failures=[{**item, "node": PRICE, "status": "fail"}])
    said = "\n".join(run._broken(tmp_path, tables, quality, refused))
    assert "int_cups.not_null_shop: Every row has a shop. 1 breaks this." in said
    assert "not_null_shop" in asked and "enum_grade" not in asked  # which `quality` has
