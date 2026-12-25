"""Builds with real dbt: what is served, what is held, and that the same inputs give the same
build. test_release.py has the gate's own cases, on run records made by hand."""

import json
import re
import shutil
import sys
from datetime import UTC, datetime

import duckdb
import pytest
from conftest import Shop, columns, custom

from covenant.build import release, run
from covenant.build.run import BuildFailed, BuildHeld
from covenant.lake import ingest, store
from covenant.lake.sources import context, load_catalog


def land(shop: Shop, content: bytes, period: str = "2026-01"):
    path = shop.root / "by-hand.csv"
    path.write_bytes(content)
    project = shop.project
    ctx = context(project, load_catalog(project)["shop-orders"], shop.tables)
    entry = ingest.load_file(ctx, period, path)
    path.unlink()
    return entry


def served(shop: Shop) -> str | None:
    return release.latest_id(shop.project.lake() / "builds")


def ask(shop: Shop, sql: str):
    _, warehouse = run.latest_build(shop.project.lake())
    with duckdb.connect(str(warehouse), read_only=True) as con:
        return con.execute(sql).fetchall()


@pytest.fixture(scope="module")
def built_once(template, tmp_path_factory):
    root = tmp_path_factory.mktemp("built") / "shop"
    shutil.copytree(template, root)
    shop = Shop(root)
    land(shop, shop.sample)
    run.build(shop.project, now=datetime(2026, 2, 2, tzinfo=UTC))
    return root


@pytest.fixture
def built(built_once, tmp_path, monkeypatch):
    for name in ("COVENANT_LAKE", "COVENANT_BUILD_PIN", "COVENANT_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    shutil.copytree(built_once, tmp_path / "shop")
    return Shop(tmp_path / "shop")


def test_each_layer_lands_in_its_schema_with_the_right_numbers(built) -> None:
    found = ask(built, "select table_schema, table_name from information_schema.tables")
    layers = {"staging": "stg_orders", "intermediate": "int_orders", "marts": "fct_daily_sales"}
    assert set(layers.items()) <= set(found)
    latest, standing = {}, {}
    for line in built.sample.decode().splitlines()[1:]:
        order, day, status, amount, at = line.split(",")
        if at >= latest.get(order, ("",))[0]:
            latest[order] = (at, day, status, amount)
    for _, day, status, amount in latest.values():
        if status != "cancelled":
            count, total = standing.get(day, (0, 0))
            standing[day] = (count + 1, total + round(float(amount) * 100))
    sql = "select ordered_on::text, orders, (sales * 100)::int from marts.fct_daily_sales"
    rows = ask(built, sql)
    assert {day: (n, cents) for day, n, cents in rows} == standing
    # Every row still says which file it came from.
    (entry,) = store.newest_per_period(built.project.lake(), "shop-orders")
    found = ask(built, "select distinct _snapshot_id, _raw_sha256, _period from staging.stg_orders")
    assert found == [(entry.dataset_version, entry.raw_sha256, "2026-01")]


def test_a_source_in_parquet_is_built(shop) -> None:
    def parquet(entry) -> None:
        entry["source"]["format"] = "parquet"

    shop.edit("catalog/shop-orders.yaml", parquet)
    sample, sent = shop.root / "sample/2026-01.csv", shop.root / "sent.parquet"
    duckdb.sql(f"COPY (FROM read_csv('{sample}')) TO '{sent}' (FORMAT parquet)")
    land(shop, sent.read_bytes())
    run.build(shop.project)
    (rows,) = ask(shop, "select count(*), count(amount) from staging.stg_orders")
    assert rows == (73, 73)


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_a_reserved_name_builds_and_a_limit_holds_whichever_way_it_is_asked(
    shop, tests_per
) -> None:
    def renamed(d):
        amount = columns(d)["amount"]
        amount.update(name="order", logicalTypeOptions={"minimum": 0, "exclusiveMaximum": 400})
        custom(amount, "sourceField", "amount")

    for name in ("models/int_orders", "models/fct_daily_sales"):
        (shop.root / f"contracts/{name}.odcs.yaml").unlink()
    (shop.root / "products/sales.odps.yaml").unlink()
    shop.edit("contracts/orders.odcs.yaml", renamed)
    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per)).sync()
    land(shop, shop.sample)
    run.build(shop.project)
    assert ask(shop, 'select count("order") from staging.stg_orders') == [(73,)]
    land(shop, HEADER + row("Z1", amount="400.00"), "2026-02")
    with pytest.raises(BuildFailed, match="Every order is below 400. 1 breaks this."):
        run.build(shop.project)


def test_two_rows_equally_late_that_differ_hold_the_build(built) -> None:
    built.edit("contracts/models/int_orders.odcs.yaml", lambda d: d["customProperties"].pop())
    by_day = {"key": ["order_id"], "order": ["ordered_on desc"]}
    built.edit("contracts/models/int_orders.odcs.yaml", lambda d: custom(d, "latest", by_day))
    built.sync()
    with pytest.raises(BuildFailed, match="No two rows of one order_id are equally late.*33 break"):
        run.build(built.project)


def test_every_rule_ran_and_the_manifest_holds_its_result(built) -> None:
    manifest, _ = run.latest_build(built.project.lake())
    assert {r.status for r in manifest.quality} == {"pass"}
    assert "sales_match_orders" in {r.rule for r in manifest.quality}
    assert set(manifest.contracts) == {"orders", "int_orders", "fct_daily_sales"}
    assert {"staging.stg_orders", "marts.fct_daily_sales"} <= set(manifest.outputs["tables"])


def test_the_same_inputs_are_the_same_build_and_rebuild_to_the_same_tables(built) -> None:
    before = served(built)
    assert run.build(built.project).build_id == before
    assert run.build(built.project, rebuild=True).build_id == before
    log = release.serving_log(built.project.lake() / "builds")
    assert [e["action"] for e in log] == ["serve"]


def row(order, day="2026-02-03", status="placed", amount="5.00"):
    return f"{order},{day},{status},{amount},{day} 10:00:00\n".encode()


HEADER = b"order_id,order_date,status,amount,updated_at\n"


@pytest.mark.parametrize(
    ("bad", "said"),
    [
        (row("B1", amount="-5.00"), "amount"),
        (row("B1", amount="n/a"), "amount"),
        (row("B1", day="03/02/2026"), "ordered_on"),
        (row("B1") + row("B1"), "order_id"),
        (row(""), "order_id"),
    ],
    ids=["negative", "not a number", "bad date", "repeated key", "no key"],
)
def test_bad_data_is_never_served(built, bad, said) -> None:
    before = served(built)
    land(built, HEADER + row("B0") + bad, "2026-02")
    with pytest.raises(BuildFailed, match=f"{before} is still served") as failed:
        run.build(built.project)
    assert served(built) == before and said in str(failed.value)
    # The contract's words come first, dbt's after, then what to do about the file.
    lines = str(failed.value).splitlines()
    assert lines[1].startswith("  orders.") and lines[-2].startswith("  New: shop-orders 2026-02.")
    (version,) = re.findall(r"--reject (\S+) --reason", lines[-2])
    assert (built.project.lake() / f"manifests/shop-orders/{version}.json").is_file()
    (record,) = (built.project.lake() / "builds").glob("*/failure.json")
    assert said in json.dumps(json.loads(record.read_text())["verdict"])


@pytest.mark.parametrize("severity", ["warning", "error"])
def test_a_value_the_enum_does_not_list_warns_or_holds_as_the_project_says(built, severity) -> None:
    before = served(built)
    built.edit("covenant.yaml", lambda d: d.update(enum_severity=severity))
    built.sync()
    land(built, HEADER + row("B1", status="lost"), "2026-02")
    if severity == "error":
        with pytest.raises(BuildFailed, match="status"):
            run.build(built.project)
        assert served(built) == before
        return
    manifest = run.build(built.project)
    assert served(built) == manifest.build_id != before
    assert [(r.status, r.value) for r in manifest.quality_for({"orders"})] == [("warn", 1)]


def test_one_dbt_test_for_a_table_still_names_each_broken_rule(built) -> None:
    before = served(built)
    built.edit("covenant.yaml", lambda d: d.update(tests_per="table"))
    built.sync()
    land(built, HEADER + row("B1", status="lost"), "2026-02")
    manifest = run.build(built.project)
    found = {(r.contract, r.rule): (r.status, r.value) for r in manifest.quality}
    assert found["orders", "enum_status"] == ("warn", 1)
    assert {status for status, _ in found.values()} == {"pass", "warn"}
    # The same promises as the generic tests, and dbt ran one test for the lot.
    assert found["orders", "unique_key"] == found["orders", "not_null_amount"] == ("pass", 0)
    ran = json.loads(
        (run.latest_build(built.project.lake())[1].parent / "dbt/run_results.json").read_text()
    )
    assert sum(r["unique_id"].startswith("test.") for r in ran["results"]) == 4

    bad = row("B1", amount="-5.00") * 2 + row("") + row("B2", day="03/02/2026")
    land(built, HEADER + bad, "2026-03")
    with pytest.raises(BuildFailed) as failed:
        run.build(built.project)
    said = str(failed.value)
    for rule in ("unique_key", "not_null_order_id", "between_amount", "values_are_read"):
        assert f"orders.{rule}: " in said
    assert "orders.unique_updated_at" not in said and "orders.not_null_amount" not in said
    assert served(built) == manifest.build_id != before


def test_a_new_file_is_served_and_a_rollback_takes_it_back(built) -> None:
    lake, first = built.project.lake(), served(built)
    land(built, HEADER + row("B1"), "2026-02")
    second = run.build(built.project).build_id
    assert served(built) == second != first
    changes = run.build_diff(built.project, built.tables, lake)
    assert changes["inputs"]["shop-orders"]["added"] == 1
    assert changes["tables"]["marts.fct_daily_sales"]["past"]["gone"] == 0
    assert any("marts.fct_daily_sales: rows" in line for line in release.describe(changes))
    run.rollback(lake, first, "February looks wrong")
    assert served(built) == first
    # The same inputs would give the bad build again, so it is held.
    with pytest.raises(BuildHeld, match="rolled back: February looks wrong"):
        run.build(built.project)
    actions = [e["action"] for e in release.serving_log(lake / "builds")]
    assert actions == ["serve", "serve", "rollback", "hold"]


OLD = "20260101T000000Z-0123456789ab"


def test_a_build_from_before_ids_were_hashes_is_still_read_compared_and_served(built) -> None:
    lake, now = built.project.lake(), served(built)
    builds = lake / "builds"
    shutil.copytree(builds / now, builds / OLD)
    path = builds / OLD / "manifest.json"
    doc = json.loads(path.read_text()) | {"build_id": OLD}
    for name in ("pinned", "outputs", "quality"):
        doc.pop(name)
    path.chmod(0o644)
    path.write_text(json.dumps(doc))
    changes = run.build_diff(built.project, built.tables, lake, OLD, now)
    assert changes["inputs"] == {} and not changes["contracts"]["changed"]
    assert changes["tables"] and all(table["same"] for table in changes["tables"].values())
    run.rollback(lake, OLD, "compare with the old way")
    assert run.latest_build(lake)[0].build_id == served(built) == OLD
    # Its name proves nothing, so a build named by a hash still has to match it.
    path = builds / now / "manifest.json"
    path.chmod(0o644)
    path.write_text(json.dumps(json.loads(path.read_text()) | {"pinned": None}))
    with pytest.raises(ValueError, match="is not the hash"):
        run.read_manifest(lake, now)


def test_a_projects_own_adapter_code_is_part_of_what_a_build_ran(tmp_path, monkeypatch) -> None:
    from covenant.build.manifest import code_state

    def state():
        monkeypatch.delitem(sys.modules, "shop_adapters", raising=False)
        found = code_state(None, git=None, adapters=["shop_adapters.vendor"])
        return found["adapters_sha256"]["shop_adapters"]

    monkeypatch.syspath_prepend(tmp_path)
    package = tmp_path / "shop_adapters"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "vendor.py").write_text("LIMIT = 1")
    first = state()
    assert state() == first
    (package / "vendor.py").write_text("LIMIT = 2")
    assert state() != first


def test_a_mart_that_lost_days_is_held_until_the_owner_says_why(built) -> None:
    first = served(built)
    lines = built.sample.splitlines(keepends=True)
    land(built, b"".join(lines[:55]))
    with pytest.raises(BuildHeld, match="marts.fct_daily_sales lost"):
        run.build(built.project)
    assert served(built) == first
    second = run.build(built.project, accept_shrink="the shop withdrew those days").build_id
    assert served(built) == second != first


def test_a_warehouse_changed_after_its_build_is_not_served(built) -> None:
    _, warehouse = run.latest_build(built.project.lake())
    warehouse.chmod(0o644)
    with duckdb.connect(str(warehouse)) as con:
        con.execute("delete from marts.fct_daily_sales")
    with pytest.raises(BuildFailed, match="changed after it was built"):
        run.build(built.project)


def test_a_stored_file_that_changed_stops_the_build(built) -> None:
    lake = built.project.lake()
    entry = land(built, HEADER + row("B1"), "2026-02")
    path = lake / "raw" / entry.raw_sha256
    path.chmod(0o644)
    path.write_bytes(HEADER + row("B2"))
    before = served(built)
    with pytest.raises((BuildFailed, ValueError)):
        run.build(built.project)
    assert served(built) == before


def test_models_that_differ_from_their_contracts_are_not_built(built) -> None:
    path = built.root / "transform/models/marts/fct_daily_sales.sql"
    path.write_text(path.read_text().replace("count(*)", "1"))
    with pytest.raises(BuildFailed, match="run covenant generate"):
        run.build(built.project)


def test_a_failed_rule_at_warning_is_served_and_recorded(built) -> None:
    warn = {"name": "few_cancelled", "type": "sql", "severity": "warning", "mustBe": 0,
            "query": "select count(*) from {object} where status = 'cancelled'"}  # fmt: skip

    built.edit(
        "contracts/orders.odcs.yaml",
        lambda d: (d["schema"][0].update(quality=[warn]), d.update(version="1.1.0")),
    )
    built.edit("products/sales.odps.yaml", lambda d: d["inputPorts"][0].update(version="1.1.0"))
    built.sync()
    manifest = run.build(built.project)
    assert served(built) == manifest.build_id
    (warned,) = manifest.quality_for({"orders"})
    assert (warned.rule, warned.status) == ("few_cancelled", "warn") and warned.value > 0
