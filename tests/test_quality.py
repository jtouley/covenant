"""The checks a contract asks for, on small tables made by hand."""

import duckdb
import pytest
import yaml
from conftest import Shop, columns

from covenant.quality import TABLE, checks, dbt_tests, relation, relations


@pytest.fixture
def linked(shop: Shop) -> Shop:
    """int_orders points at orders, and gives each status to one order only."""

    def link(contract) -> None:
        found = columns(contract)
        found["order_id"]["relationships"] = [{"to": "orders.order_id"}]
        found["status"]["unique"] = True

    shop.edit("contracts/models/int_orders.odcs.yaml", link)
    return shop.edit("covenant.yaml", lambda d: d.update(tests_per="table"))


def test_a_tables_promises_are_checked_as_dbts_own_tests_would(linked) -> None:
    tables = linked.tables
    known = relations(tables)
    asked = {c.name: c for c in checks(tables["int_orders"], tables)}
    assert {"unique_key", "not_null_order_id", "unique_status", "order_id_in_orders"} <= set(asked)
    con = duckdb.connect()
    con.execute("create schema staging; create schema intermediate")
    con.execute("create table staging.stg_orders as select unnest(['A1', 'A2', null]) as order_id")
    con.execute(
        "create table intermediate.int_orders as from (values ('A1', 'placed'), ('A2', 'placed'), "
        "('A3', 'shipped'), ('A3', null), (null, null)) t(order_id, status)"
    )

    def value(name: str) -> float | None:
        sql = asked[name].sql({**known, TABLE: relation(tables["int_orders"])})
        (found,) = con.execute(sql).fetchone()
        return found

    assert value("unique_key") == 1  # A3 is there twice
    assert value("not_null_order_id") == 1
    assert value("unique_status") == 1  # two placed; a null is no repeat
    assert value("order_id_in_orders") == 2  # both A3 rows; a null points nowhere
    assert [asked["unique_key"].judged(v) for v in (0, 1, None)] == ["pass", "fail", "error"]


def test_one_test_per_table_holds_the_same_rules_as_one_per_rule(linked) -> None:
    def written() -> list[str]:
        linked.sync()
        found = []
        for path in linked.project.models_dir.rglob("*.yml"):
            for model in yaml.safe_load(path.read_text()).get("models", []):
                found += model.get("data_tests", [])
                found += [t for c in model["columns"] for t in c.get("data_tests", [])]
        return found

    tables = linked.tables
    bundled = [c for t in tables.values() for b in dbt_tests(t, tables).values() for c in b]
    together = written()
    assert sum(t["odcs_checks"]["arguments"]["sql"].count("as rule") for t in together) == len(
        bundled
    )
    linked.edit("covenant.yaml", lambda d: d.update(tests_per="rule"))
    assert len(written()) == len(bundled) > len(together)
