"""A project that loads its own files and has covenant build them: the same id, gate and log as for
files covenant brought in. With real dbt."""

import json
import subprocess
from pathlib import Path

import duckdb
import pytest
from conftest import Shop, columns, custom

from covenant.build import release, run
from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.build.staged import Staged

MACRO = """
{% macro lake(table) %}
read_parquet('{{ env_var("COVENANT_STAGED") }}/' || '{{ table }}' || '/**/*.parquet')
{% endmacro %}
"""
RATES = """
select ordered_on, {{ covenant_round(var('rate') ~ '.005::double', 2) }} as rate
from {{ ref('int_orders') }}
"""


@pytest.fixture
def typed(shop: Shop) -> Shop:
    """The shop, whose own job writes typed Parquet, one file a day."""

    def config(d):
        d["raw"] = {"dir": "base", "schema": "base", "prefix": "base_", "read": "typed",
                    "macro": "lake", "materialized": "table"}  # fmt: skip
        d["handwritten"] = "allow"
        del d["catalog"], d["products"]

    def orders(d):
        d["customProperties"] = []
        custom(d, "latestBy", "updated_at")
        for column in columns(d).values():
            column.pop("customProperties", None)

    def profile(d):
        ((_, given),) = d.items()
        del given["outputs"]["local"]["plugins"]

    shop.edit("covenant.yaml", config).edit("contracts/orders.odcs.yaml", orders)
    shop.edit("transform/dbt_project.yml", lambda d: d.pop("on-run-start"))
    shop.edit("transform/profiles.yml", profile)
    shop.edit(
        "contracts/models/int_orders.odcs.yaml",
        lambda d: d["customProperties"][1].update(value="base_orders"),
    )
    shop.write("transform/macros/lake.sql", MACRO)
    for old in (shop.root / "transform/models").rglob("*.*"):
        old.unlink()
    shop.sync()
    return shop


def files(shop: Shop, *without: str) -> dict[str, dict[str, Path]]:
    """What the job wrote, less these days."""
    folder = shop.root / "own-lake"
    if not folder.is_dir():
        typed_as = (
            "order_id::VARCHAR AS order_id, order_date AS ordered_on, status, "
            "amount::DECIMAL(18, 2) AS amount, updated_at"
        )
        duckdb.sql(
            f"COPY (SELECT {typed_as}, order_date::VARCHAR AS day "
            f"FROM read_csv('{shop.root / 'sample/2026-01.csv'}')) TO '{folder}' "
            "(FORMAT parquet, PARTITION_BY day)"
        )
    found = {p.relative_to(folder).as_posix(): p for p in sorted(folder.rglob("*.parquet"))}
    return {"orders": {n: p for n, p in found.items() if n.split("/")[0] not in without}}


def test_files_a_project_staged_are_built_judged_and_served_as_any_other(typed, tmp_path) -> None:
    given = files(typed)
    first = build(typed.project, staged=Staged(given))
    lake = typed.project.lake()
    assert release.latest_id(lake / "builds") == first.build_id
    assert {f.name for f in first.staged["orders"]} == given["orders"].keys()
    assert any(r.contract == "orders" and r.status == "pass" for r in first.quality)
    # The same files elsewhere are the same build, which is not made again.
    moved = tmp_path / "moved"
    (typed.root / "own-lake").rename(moved)
    there = {name: moved / name for name in given["orders"]}
    assert build(typed.project, staged=Staged({"orders": there})).built_at == first.built_at
    assert not (lake / "builds" / first.build_id / "staged").exists()
    # A day less is a build that lost rows, named by the file's own name.
    (day,) = (name for name in there if name.startswith("day=2026-01-03/"))
    with pytest.raises(BuildHeld, match="marts.fct_daily_sales lost 1 of 18 rows"):
        build(
            typed.project, staged=Staged({"orders": {n: p for n, p in there.items() if n != day}})
        )
    assert release.latest_id(lake / "builds") == first.build_id


def test_what_dbt_is_told_beside_its_project_is_part_of_the_build(typed, tmp_path) -> None:
    typed.write("transform/models/intermediate/rates.sql", RATES)
    terms = tmp_path / "terms.json"
    terms.write_text("{}")

    def made(rate: int, text: str = "{}", folder: str = "a") -> str:
        place = tmp_path / folder / "terms.json"
        place.parent.mkdir(exist_ok=True)
        place.write_text(text)
        given = Staged(files(typed), vars={"rate": rate}, paths={"terms": place})
        return build(typed.project, staged=given).build_id

    first = made(1)
    assert made(1, folder="b") == first  # another folder, the same content
    assert len({first, made(2), made(1, "[]")}) == 3
    with duckdb.connect(str(run.latest_build(typed.project.lake())[1]), read_only=True) as con:
        assert con.execute("select distinct rate from rates").fetchall() == [(1.01,)]


def test_a_model_is_left_out_by_name_and_never_one_a_contract_promises(typed) -> None:
    typed.write("transform/models/intermediate/rates.sql", "select no_such_column from nowhere")
    typed.write("transform/tests/rates_hold.sql", "select * from {{ ref('rates') }}")
    given = files(typed)
    with pytest.raises(BuildFailed, match="1 model.s. not built .rates."):
        build(typed.project, staged=Staged(given))
    made = build(typed.project, staged=Staged(given, leave_out=["rates"]))
    assert made.pinned["staged"]["leave_out"] == ["rates"]
    with pytest.raises(BuildFailed, match="fct_daily_sales can't be left out"):
        build(typed.project, staged=Staged(given, leave_out=["fct_daily_sales"]))
    with pytest.raises(BuildFailed, match="no model is named rate, to be left out"):
        build(typed.project, staged=Staged(given, leave_out=["rate", "rates"]))


def test_a_file_that_changes_while_dbt_runs_holds_the_build(typed, monkeypatch) -> None:
    given, dbt = files(typed), run._run_dbt
    (name, path), *_ = given["orders"].items()

    def meanwhile(*args):
        status = dbt(*args)
        path.write_bytes(path.read_bytes())
        return status

    monkeypatch.setattr(run, "_run_dbt", meanwhile)
    with pytest.raises(BuildFailed, match="changed while the build ran") as failed:
        build(typed.project, staged=Staged(given))
    assert name in str(failed.value)


def test_a_build_that_takes_too_long_is_stopped_and_serves_nothing(typed) -> None:
    typed.edit("covenant.yaml", lambda d: d["build"].update(time_limit_s=0.2))
    with pytest.raises(BuildFailed, match="stopped after 0.2 seconds"):
        build(typed.project, staged=Staged(files(typed)))
    assert release.latest_id(typed.project.lake() / "builds") is None


def test_dbt_keeps_the_lock_when_the_build_that_started_it_is_gone(typed, monkeypatch) -> None:
    """The next build waits for it, and does not write where it writes."""
    left = []

    def goes_on(command, *, pass_fds, **more):
        left.append(subprocess.Popen(["sleep", "30"], pass_fds=pass_fds))  # noqa: S603, S607
        raise KeyboardInterrupt

    monkeypatch.setattr(run.subprocess, "run", goes_on)
    given = Staged(files(typed))
    monkeypatch.setattr(run, "git", lambda root, *args: b"")
    try:
        with pytest.raises(KeyboardInterrupt):
            build(typed.project, staged=given)
        with pytest.raises(BuildFailed, match="another build of this lake is running"):
            build(typed.project, staged=given)
    finally:
        for process in left:
            process.kill()
            process.wait()


def test_a_table_without_files_is_said_and_never_guessed(typed) -> None:
    with pytest.raises(BuildFailed, match="no files were named for orders"):
        build(typed.project, staged=Staged({}))
    with pytest.raises(BuildFailed, match="no raw contract is named order"):
        build(typed.project, staged=Staged({"orders": {}, "order": {}}))
    with pytest.raises(BuildFailed, match="gone.parquet can't be read"):
        build(typed.project, staged=Staged({"orders": {"a.parquet": typed.root / "gone.parquet"}}))
    with pytest.raises(BuildFailed, match="is not the name of a file inside its table"):
        build(typed.project, staged=Staged({"orders": {"../a.parquet": typed.root / "x"}}))
    with pytest.raises(BuildFailed, match="given under vars and under paths"):
        build(typed.project, staged=Staged({"orders": {}}, {"x": 1}, {"x": typed.root}))
    with pytest.raises(BuildFailed, match="names them to covenant.build.run.build"):
        build(typed.project)


def test_a_project_covenant_loads_for_names_no_files(shop) -> None:
    with pytest.raises(BuildFailed, match="staged files are for raw.read: typed"):
        build(shop.project, staged=Staged({"orders": {}}))


def test_status_and_the_diff_read_a_build_of_staged_files(typed, capsys) -> None:
    from covenant.cli import main

    day = next(iter(files(typed)["orders"])).split("/")[0]
    typed.edit("covenant.yaml", lambda d: d["build"].update(shrink_limit=0.5))
    build(typed.project, staged=Staged(files(typed)))
    build(typed.project, staged=Staged(files(typed, day)))
    assert main(["--root", str(typed.root), "diff"]) == 0
    assert "orders: " in capsys.readouterr().out
    assert main(["--root", str(typed.root), "status"]) == 0
    assert "PROBLEM" not in capsys.readouterr().out
    log = release.serving_log(typed.project.lake() / "builds")
    assert [entry["action"] for entry in log] == ["serve", "serve"], json.dumps(log)
