"""The in-process dbt runner that tests may opt into."""

import json
import os
import subprocess
from pathlib import Path

import duckdb
import pytest
from builds import land
from conftest import Shop
from plain_dbt import Plain

from covenant.build import steps
from covenant.testing import Runner, check_results, invoke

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


def _statuses(target: Path) -> dict[str, str]:
    data = json.loads((target / "run_results.json").read_text(encoding="utf-8"))
    return {entry["unique_id"]: entry["status"] for entry in data["results"]}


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
    assert _statuses(in_dir / "target") == _statuses(sub_dir / "target")


def test_a_failing_rule_is_told_once(landed: Shop, tmp_path: Path) -> None:
    land(landed, landed.sample.replace(b"171.27", b"-171.27"))
    done = _build(landed, tmp_path / "warehouse.duckdb", tmp_path)
    assert done.returncode != 0
    said = done.stdout + done.stderr
    gate = "value_between_stg_orders_amount__None__0_0"
    assert said.count(f"[ERROR]: in test {gate}") == 1, said[-2000:]
    assert check_results(tmp_path / "target", {gate: "fail"}) == {gate: "fail"}
    with pytest.raises(AssertionError, match=f"{gate} was fail, expected pass"):
        check_results(tmp_path / "target", [gate])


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


_TWO_TARGETS = """\
small:
  target: here
  outputs:
    here: {type: duckdb, path: "{{ env_var('SMALL_DB') }}", schema: main, threads: 1}
    other: {type: duckdb, path: "{{ env_var('SMALL_DB') }}", schema: other, threads: 1}
"""


def _plain(root: Path, files: dict[str, str], profiles: str | None = None) -> Plain:
    project = Plain(root, files)
    if profiles is not None:
        project.write("profiles.yml", profiles)
    return project


def _tables(warehouse: Path) -> list[str]:
    return [
        f"{schema}.{name}"
        for schema, name in _rows(
            warehouse,
            "select table_schema, table_name from information_schema.tables "
            "where table_schema not in ('information_schema', 'pg_catalog') order by 1, 2",
        )
    ]


def _invoke(project: Plain, runner: Runner, *args: str, **env: str):
    return runner.invoke(
        "build",
        *args,
        env={"SMALL_DB": str(project.warehouse), **env},
        cwd=project.root,
        warehouse=project.warehouse,
        target_path=project.target,
        log_path=project.root / "logs",
    )


def test_vars_enable_a_model_on_a_reused_parse(tmp_path: Path) -> None:
    project = _plain(
        tmp_path,
        {
            "models/n.sql": "select 1 as n\n",
            "models/m.sql": "{{ config(enabled=var('on', false)) }}\nselect 1 as m\n",
        },
    )
    done = _invoke(project, Runner(project.dbt), "--vars", '{"on": true}')
    assert done.returncode == 0, done.stdout + done.stderr
    assert _tables(project.warehouse) == ["main.m", "main.n"]


@pytest.mark.parametrize("flag", ["--target", "-t"])
def test_another_target_is_parsed_again(tmp_path: Path, flag: str) -> None:
    project = _plain(tmp_path, {"models/n.sql": "select 1 as n\n"}, profiles=_TWO_TARGETS)
    runner = Runner(project.dbt)
    first = _invoke(project, runner)
    assert first.returncode == 0, first.stdout + first.stderr
    second = _invoke(project, runner, flag, "other")
    assert second.returncode == 0, second.stdout + second.stderr
    assert _tables(project.warehouse) == ["main.n", "other.n"]


def test_an_environment_change_is_parsed_again(tmp_path: Path) -> None:
    project = _plain(
        tmp_path,
        {
            "models/n.sql": "select 1 as n\n",
            "models/m.sql": (
                "{{ config(enabled=(env_var('ON', 'false') == 'true')) }}\nselect 1 as m\n"
            ),
        },
    )
    runner = Runner(project.dbt)
    first = _invoke(project, runner, ON="true")
    assert first.returncode == 0, first.stdout + first.stderr
    assert _tables(project.warehouse) == ["main.m", "main.n"]
    other = tmp_path / "again"
    other.mkdir()
    project.warehouse = other / "small.duckdb"
    second = _invoke(project, runner, ON="false")
    assert second.returncode == 0, second.stdout + second.stderr
    assert _tables(project.warehouse) == ["main.n"]


def test_a_macro_outside_the_project_is_parsed_again(tmp_path: Path) -> None:
    macros = tmp_path / "macros"
    macros.mkdir()
    (macros / "n.sql").write_text("{% macro val() %}1{% endmacro %}\n")
    project = _plain(tmp_path, {"models/n.sql": "select {{ val() }} as n\n"})
    said = (project.dbt / "dbt_project.yml").read_text()
    project.write(
        "dbt_project.yml", said.replace("macro-paths: [macros]", "macro-paths: [../macros]")
    )
    runner = Runner(project.dbt)
    first = _invoke(project, runner)
    assert first.returncode == 0, first.stdout + first.stderr
    assert project.asked("select n from main.n") == [(1,)]
    (macros / "n.sql").write_text("{% macro val() %}10{% endmacro %}\n")
    second = _invoke(project, runner)
    assert second.returncode == 0, second.stdout + second.stderr
    assert project.asked("select n from main.n") == [(10,)]


def test_a_broken_project_returns_a_failed_run(tmp_path: Path) -> None:
    project = _plain(
        tmp_path,
        {"models/n.sql": "select 1 as n\n", "models/schema.yml": "models: [\n"},
    )
    done = _invoke(project, Runner(project.dbt))
    assert done.returncode == 1
    assert "schema.yml" in (done.stdout + done.stderr)


def test_a_missing_cwd_restores_the_environment(tmp_path: Path) -> None:
    before = os.environ.get("SMALL_DB")
    with pytest.raises(FileNotFoundError):
        invoke(
            "build",
            project_dir=tmp_path,
            cwd=tmp_path / "missing",
            env={"SMALL_DB": "mutated"},
        )
    assert os.environ.get("SMALL_DB") == before


def test_invoke_defaults_to_one_thread_unless_given(tmp_path: Path) -> None:
    project = _plain(tmp_path, {"models/n.sql": "select 1 as n\n"})
    runner = Runner(project.dbt)
    default = _invoke(project, runner)
    assert default.returncode == 0, default.stdout + default.stderr
    assert "--threads" in default.args
    assert default.args[default.args.index("--threads") + 1] == "1"

    explicit = _invoke(project, runner, "--threads", "2")
    assert explicit.returncode == 0, explicit.stdout + explicit.stderr
    assert explicit.args.count("--threads") == 1
    assert explicit.args[explicit.args.index("--threads") + 1] == "2"

    joined = _invoke(project, runner, "--threads=2")
    assert joined.returncode == 0, joined.stdout + joined.stderr
    assert "--threads" not in joined.args
    assert "--threads=2" in joined.args


def test_check_results_verifies_gates_and_catches_empty_selection(
    landed: Shop, tmp_path: Path
) -> None:
    runner = Runner(landed.project.dbt_dir)
    warehouse = tmp_path / "warehouse.duckdb"
    full = tmp_path / "full"
    done = _build(
        landed, warehouse, full, "--select", "+stg_orders", *_WITHOUT_UNITS, runner=runner
    )
    assert done.returncode == 0, done.stdout + done.stderr
    ran = check_results(
        full / "target",
        [
            "stg_orders",
            "not_null_stg_orders_order_id",
            "value_between_stg_orders_amount__None__0_0",
        ],
    )
    assert ran == {
        "stg_orders": "success",
        "not_null_stg_orders_order_id": "pass",
        "value_between_stg_orders_amount__None__0_0": "pass",
    }

    empty = tmp_path / "empty"
    no_tests = _build(
        landed,
        warehouse,
        empty,
        "--select",
        "+stg_orders",
        "--indirect-selection",
        "empty",
        *_WITHOUT_UNITS,
        runner=runner,
    )
    assert no_tests.returncode == 0, no_tests.stdout + no_tests.stderr
    with pytest.raises(AssertionError, match="missing not_null_stg_orders_order_id"):
        check_results(empty / "target", ["stg_orders", "not_null_stg_orders_order_id"])


def test_failed_parse_clears_stale_run_results(tmp_path: Path) -> None:
    project = _plain(tmp_path, {"models/n.sql": "select 1 as n\n"})
    runner = Runner(project.dbt)
    first = _invoke(project, runner)
    assert first.returncode == 0, first.stdout + first.stderr
    assert check_results(project.target, ["n"]) == {"n": "success"}

    project.write("models/schema.yml", "models: [\n")
    broken = _invoke(project, runner)
    assert broken.returncode == 1
    with pytest.raises(AssertionError, match="No run_results.json"):
        check_results(project.target, ["n"])


def _write_results(target: Path, entries: list[dict[str, str]]) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    path = target / "run_results.json"
    path.write_text(json.dumps({"results": entries}), encoding="utf-8")
    return path


def test_check_results_refuses_missing_skipped_duplicate_or_empty(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="not a string"):
        check_results(tmp_path, "unique_stg_orders_order_id")
    with pytest.raises(AssertionError, match="at least one"):
        check_results(tmp_path, [])
    with pytest.raises(AssertionError, match="No run_results.json"):
        check_results(tmp_path / "absent", ["n"])

    skipped = _write_results(
        tmp_path / "skipped",
        [{"unique_id": "test.p.unique_a.1234", "status": "skipped"}],
    )
    with pytest.raises(AssertionError, match="unique_a was skipped, expected pass"):
        check_results(skipped, ["unique_a"])

    dupe_uid = _write_results(
        tmp_path / "dupe_uid",
        [
            {"unique_id": "test.p.unique_a.1234", "status": "pass"},
            {"unique_id": "test.p.unique_a.1234", "status": "pass"},
        ],
    )
    with pytest.raises(AssertionError, match="duplicate results: test.p.unique_a.1234"):
        check_results(dupe_uid, ["unique_a"])

    dupe_name = _write_results(
        tmp_path / "dupe_name",
        [
            {"unique_id": "test.p.unique_a.1111", "status": "pass"},
            {"unique_id": "test.p.unique_a.2222", "status": "pass"},
        ],
    )
    with pytest.raises(AssertionError, match="duplicate unique_a"):
        check_results(dupe_name, ["unique_a"])


def test_custom_metadata_env_is_refreshed_between_invokes(tmp_path: Path) -> None:
    project = _plain(tmp_path, {"models/n.sql": "select 1 as n\n"})
    runner = Runner(project.dbt)
    for tag in ("first", "second"):
        done = _invoke(project, runner, DBT_ENV_CUSTOM_ENV_TAG=tag)
        assert done.returncode == 0, done.stdout + done.stderr
        meta = json.loads((project.target / "run_results.json").read_text(encoding="utf-8"))
        assert meta["metadata"]["env"]["TAG"] == tag


def test_failed_model_closes_duckdb_handles(tmp_path: Path) -> None:
    project = _plain(tmp_path, {"models/n.sql": "select * from missing_table_xyz\n"})
    done = _invoke(project, Runner(project.dbt))
    assert done.returncode == 1
    assert _rows(project.warehouse, "select 1") == [(1,)]
