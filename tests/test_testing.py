"""The in-process dbt runner that tests may opt into."""

import subprocess
from pathlib import Path

import duckdb
import pytest
from builds import land
from conftest import Shop

from covenant.build import steps
from covenant.testing import Runner, invoke

_WITHOUT_UNITS = ("--exclude", "resource_type:unit_test")


def _env(shop: Shop, warehouse: Path) -> dict[str, str]:
    return steps.dbt_environment(shop.project, shop.project.lake()) | {
        "COVENANT_WAREHOUSE": str(warehouse)
    }


def _subprocess(shop: Shop, warehouse: Path, directory: Path, *args: str):
    command = [
        *steps.dbt_command(shop.project, *args),
        "--target-path",
        str(directory / "target"),
        "--log-path",
        str(directory / "logs"),
        "--no-use-colors",
    ]
    return subprocess.run(
        command, env=_env(shop, warehouse), cwd=shop.root, capture_output=True, text=True
    )


def _rows(warehouse: Path, sql: str):
    with duckdb.connect(str(warehouse), read_only=True) as con:
        return con.execute(sql).fetchall()


def _build(
    shop: Shop,
    warehouse: Path,
    directory: Path,
    *args: str,
    runner: Runner | None = None,
    reuse: bool = True,
):
    where = {
        "env": _env(shop, warehouse),
        "cwd": shop.root,
        "warehouse": warehouse,
        "target_path": directory / "target",
        "log_path": directory / "logs",
    }
    if runner is None:
        return invoke("build", *args, project_dir=shop.project.dbt_dir, **where)
    return runner.invoke("build", *args, reuse=reuse, **where)


def test_an_in_process_build_matches_a_subprocess(landed: Shop, tmp_path: Path) -> None:
    sub_dir, in_dir = tmp_path / "sub", tmp_path / "in"
    sub_dir.mkdir()
    in_dir.mkdir()
    sub_wh, in_wh = sub_dir / "warehouse.duckdb", in_dir / "warehouse.duckdb"
    held = _subprocess(landed, sub_wh, sub_dir, "build", *_WITHOUT_UNITS)
    assert held.returncode == 0, held.stdout + held.stderr
    done = _build(landed, in_wh, in_dir, *_WITHOUT_UNITS)
    assert done.returncode == 0, done.stdout + done.stderr
    sql = "select ordered_on, orders, sales from marts.fct_daily_sales order by 1"
    assert _rows(in_wh, sql) == _rows(sub_wh, sql)


def test_a_failing_rule_is_told_once(landed: Shop, tmp_path: Path) -> None:
    land(landed, landed.sample.replace(b"171.27", b"-171.27"))
    done = _build(landed, tmp_path / "warehouse.duckdb", tmp_path)
    assert done.returncode != 0
    said = done.stdout + done.stderr
    line = "[ERROR]: in test value_between_stg_orders_amount__None__0_0"
    assert said.count(line) == 1, said[-2000:]


def test_a_reader_left_open_stops_the_next_build(landed: Shop, tmp_path: Path) -> None:
    warehouse = tmp_path / "warehouse.duckdb"
    runner = Runner(landed.project.dbt_dir)
    first = _build(landed, warehouse, tmp_path, *_WITHOUT_UNITS, runner=runner)
    assert first.returncode == 0, first.stdout + first.stderr
    held = duckdb.connect(str(warehouse), read_only=True)
    try:
        blocked = _build(landed, warehouse, tmp_path, *_WITHOUT_UNITS, runner=runner)
    finally:
        held.close()
    assert blocked.returncode != 0
    assert "different configuration" in (blocked.stdout + blocked.stderr)
    again = _build(landed, warehouse, tmp_path, *_WITHOUT_UNITS, runner=runner)
    assert again.returncode == 0, again.stdout + again.stderr


def _built(shop: Shop, folder: Path) -> tuple[Runner, Path]:
    warehouse = folder / "warehouse.duckdb"
    runner = Runner(shop.project.dbt_dir)
    first = _build(shop, warehouse, folder / "one", *_WITHOUT_UNITS, runner=runner)
    assert first.returncode == 0, first.stdout + first.stderr
    return runner, warehouse


def test_successive_builds_read_the_files_of_each(landed: Shop, tmp_path: Path) -> None:
    runner, warehouse = _built(landed, tmp_path)
    before = _rows(warehouse, "select round(sum(amount), 2) from staging.stg_orders")
    land(landed, landed.sample.replace(b"171.27", b"171.28"))
    second = _build(landed, warehouse, tmp_path / "two", *_WITHOUT_UNITS, runner=runner)
    assert second.returncode == 0, second.stdout + second.stderr
    after = _rows(warehouse, "select round(sum(amount), 2) from staging.stg_orders")
    assert after != before


def test_a_changed_model_is_not_built_from_the_last_parse(landed: Shop, tmp_path: Path) -> None:
    runner, warehouse = _built(landed, tmp_path)
    model = landed.project.dbt_dir / "models" / "staging" / "stg_orders.sql"
    model.write_text("this is not sql\n")
    broken = _build(landed, warehouse, tmp_path / "two", *_WITHOUT_UNITS, runner=runner)
    assert broken.returncode != 0


def test_a_failed_build_does_not_spoil_the_next(landed: Shop, tmp_path: Path) -> None:
    warehouse = tmp_path / "warehouse.duckdb"
    runner = Runner(landed.project.dbt_dir)
    land(landed, landed.sample.replace(b"171.27", b"-171.27"))
    failed = _build(landed, warehouse, tmp_path / "bad", runner=runner)
    assert failed.returncode != 0
    land(landed, landed.sample)
    good = _build(landed, warehouse, tmp_path / "good", runner=runner)
    assert good.returncode == 0, good.stdout + good.stderr


def test_another_warehouse_name_is_parsed_again(landed: Shop, tmp_path: Path) -> None:
    runner = Runner(landed.project.dbt_dir)
    first = tmp_path / "alpha.duckdb"
    done = _build(landed, first, tmp_path / "alpha", *_WITHOUT_UNITS, runner=runner)
    assert done.returncode == 0, done.stdout + done.stderr
    second = tmp_path / "warehouse.duckdb"
    again = _build(landed, second, tmp_path / "warehouse", *_WITHOUT_UNITS, runner=runner)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _rows(second, "select count(*) from marts.fct_daily_sales")[0][0] > 0


@pytest.mark.parametrize("reuse", [True, False])
def test_a_scoped_build_runs_the_named_model(landed: Shop, tmp_path: Path, reuse: bool) -> None:
    warehouse = tmp_path / "warehouse.duckdb"
    done = _build(
        landed,
        warehouse,
        tmp_path,
        "--select",
        "+stg_orders",
        *_WITHOUT_UNITS,
        runner=Runner(landed.project.dbt_dir),
        reuse=reuse,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert _rows(warehouse, "select count(*) from staging.stg_orders")[0][0] == 73
