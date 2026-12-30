"""Models that are never stored (ephemeral.py). Each build runs with real dbt, and what it leaves is
searched for an address that no table may hold."""

import json
import shutil
from pathlib import Path

import duckdb
import pytest
import yaml
from conftest import Shop, columns
from models import table

from covenant.build import part, release, run
from covenant.build.run import BuildFailed, build
from covenant.build.staged import Staged
from covenant.cli import main
from covenant.contracts import ContractError

ADDRESS = "zq7-unlisted-lane"
CALLS = [(1, "2026-01-01", f"{ADDRESS} 1", "4"), (2, "2026-01-02", f"{ADDRESS} 2", "5")]
STEP = "contracts/models/stg_calls.odcs.yaml"
MART = "contracts/models/calls.odcs.yaml"
LAYERS = {
    "passing": {
        "dir": "passing", "schema": "passing", "materialized": "ephemeral", "reads_lake": True,
    },
    "intermediate": {"dir": "intermediate", "schema": "intermediate", "materialized": "table"},
    "marts": {"dir": "marts", "schema": "marts", "materialized": "table"},
}  # fmt: skip


@pytest.fixture
def calls(shop: Shop) -> Shop:
    """Calls with the address each came from, of which only the length may be kept."""

    def config(d):
        d["raw"] = {"dir": None, "prefix": "raw_", "read": "typed"}
        d["layers"] = LAYERS
        del d["catalog"], d["products"]

    def profile(d):
        ((_, given),) = d.items()
        del given["outputs"]["local"]["plugins"]

    for old in ("contracts/orders.odcs.yaml", "contracts/models"):
        path = shop.root / old
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    for old in (shop.root / "transform/models").rglob("*.*"):
        old.unlink()
    shop.edit("covenant.yaml", config).edit("transform/profiles.yml", profile)
    shop.edit("transform/dbt_project.yml", lambda d: d.pop("on-run-start"))
    raw = {"call": "INTEGER!", "day": "DATE*", "address": "VARCHAR*", "minutes": "VARCHAR*"}
    table(shop, "raw_calls", raw, layer=None)
    step = {"call": "INTEGER!", "day": "DATE*", "address": "VARCHAR*"}
    step |= {"minutes": ("INTEGER*", {"expression": "cast(minutes as integer)"})}
    table(shop, "stg_calls", step, layer="passing", source="raw_calls")
    kept = {"call": "INTEGER!", "day": "DATE*", "minutes": "INTEGER*"}
    kept |= {"far": ("INTEGER*", {"expression": "length(address)"})}
    table(shop, "calls", kept, layer="marts", source="stg_calls")
    shop.edit(MART, lambda d: None).edit(STEP, lambda d: None).sync()
    return shop


def staged(shop: Shop, rows=CALLS, name: str = "calls") -> Staged:
    """The rows in one typed file, outside of the project and of its lake."""
    path = shop.root.parent / "given" / f"{name}.parquet"
    path.parent.mkdir(exist_ok=True)
    with duckdb.connect() as con:
        con.execute("create table t (call integer, day date, address varchar, minutes varchar)")
        con.executemany("insert into t values (?, ?, ?, ?)", rows)
        con.execute(f"copy t to '{path}' (format parquet)")
    return Staged({"raw_calls": {path.name: path}})


def left_behind(folder: Path) -> list[str]:
    """Each place below the folder that holds the address: a file, or a column of a database, which
    packs its text."""
    found = []
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        if ADDRESS.encode() in path.read_bytes():
            found.append(path.name)
        if path.suffix == ".duckdb":
            with duckdb.connect(str(path), read_only=True) as con:
                asked = "select table_schema, table_name from information_schema.tables"
                for schema, name in con.execute(asked).fetchall():
                    rows = con.execute(f'select t::varchar from "{schema}"."{name}" t').fetchall()
                    if any(ADDRESS in row for (row,) in rows):
                        found.append(f"{schema}.{name}")
    return found


def test_a_model_that_is_never_stored_feeds_the_others_and_leaves_nothing(calls) -> None:
    made = build(calls.project, staged=staged(calls))
    assert {*made.outputs["tables"]} == {"marts.calls"}
    _, warehouse = run.latest_build(calls.project.lake())
    with duckdb.connect(str(warehouse), read_only=True) as con:
        assert con.execute("select call, minutes, far from marts.calls order by 1").fetchall() == [
            (1, 4, len(ADDRESS) + 2),
            (2, 5, len(ADDRESS) + 2),
        ]
    assert left_behind(calls.root) == []
    # Its rules were asked of its SQL, and are in the record like any other's.
    ran = json.loads((warehouse.parent / "dbt/run_results.json").read_text())["results"]
    held = {r["unique_id"].split(".")[2] for r in ran if r["status"] == "pass"}
    assert {"not_null_stg_calls_address", "unique_key_stg_calls_call"} <= held


@pytest.mark.parametrize("way", ["given", "project", "view"])
@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_no_test_of_one_stores_the_rows_that_break_it(calls, monkeypatch, way, tests_per) -> None:
    calls.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per, build={"tests": "after"}))

    def rule(d) -> None:
        d["schema"][0]["quality"] = [
            {"name": "short", "description": "No call is long.", "type": "sql", "mustBe": 0,
             "dimension": "conformity", "severity": "error",
             "query": "SELECT count(*) FROM {object} WHERE minutes > 4"}
        ]  # fmt: skip

    calls.edit(STEP, rule)
    # And one of the project's own, which would write every column of the row that it finds.
    own = "select * from {{ ref('stg_calls') }} where minutes > 4"
    calls.write("transform/tests/none_is_long.sql", own)
    other = "select * from {{ ref('calls') }} where minutes > 4"
    calls.write("transform/tests/none_kept_is_long.sql", other)
    if way == "given":
        monkeypatch.setenv("DBT_STORE_FAILURES", "true")
    else:
        asked = {"+store_failures": True} if way == "project" else {"+store_failures_as": "view"}
        calls.edit("transform/dbt_project.yml", lambda d: d.update(data_tests=asked))
    calls.sync()
    with pytest.raises(BuildFailed) as failed:
        build(calls.project, staged=staged(calls))
    assert "stg_calls.short" in str(failed.value) and ADDRESS not in str(failed.value)
    assert "none_is_long" in str(failed.value)
    (warehouse,) = (calls.project.lake() / "builds").glob("*/warehouse.duckdb")
    assert left_behind(calls.root) == []
    # A test that reads tables alone does as it is told.
    with duckdb.connect(str(warehouse), read_only=True) as con:
        names = con.execute("select table_name from information_schema.tables").fetchall()
    assert ("none_kept_is_long",) in names and ("none_is_long",) not in names
    record = json.loads((warehouse.parent / "failure.json").read_text())
    said = {(r["contract"], r["rule"]): r["status"] for r in record["quality"]}
    assert said["stg_calls", "short"] == "fail"
    assert {s for (c, r), s in said.items() if r != "short"} <= {"pass"}


def test_what_duckdb_says_of_a_value_is_written_nowhere(calls, capfd) -> None:
    """It quotes the text that is no number. The error is one of the model that reads it."""
    rows = [*CALLS, (3, "2026-01-03", f"{ADDRESS} 3", f"{ADDRESS} 4")]
    with pytest.raises(BuildFailed) as failed:
        build(calls.project, staged=staged(calls, rows))
    said = str(failed.value) + "".join(capfd.readouterr())
    assert ADDRESS not in said and "Conversion Error" in said
    assert left_behind(calls.root) == []
    (log,) = calls.root.rglob("dbt.log")
    assert "Conversion Error" in log.read_text()  # what is left of the words is there to read
    # So it is where a project runs a few models for a check of its own.
    folder = calls.root / "part"
    ran = part.run(calls.project, staged(calls, rows), ["calls"], folder)
    assert not ran.passed and left_behind(calls.root) == []


def test_the_search_finds_what_an_ordinary_layer_leaves(calls) -> None:
    """Else the tests above would pass whatever is left behind."""

    def stored(d):
        d["layers"]["passing"]["materialized"] = "table"

    calls.edit("covenant.yaml", stored).sync()
    build(calls.project, staged=staged(calls))
    assert "passing.stg_calls" in left_behind(calls.root)
    rows = [*CALLS, (3, "2026-01-03", f"{ADDRESS} 3", f"{ADDRESS} 4")]
    with pytest.raises(BuildFailed):
        build(calls.project, staged=staged(calls, rows, "more"))
    assert {"dbt.log", "run_results.json"} <= {*left_behind(calls.root)}


def test_its_columns_have_the_types_of_the_contract(calls) -> None:
    """dbt compares none for it, so the SQL has to say each of them."""
    kinds = {"a": "DECIMAL(9, 2)", "b": "VARCHAR[]", "c": "TIMESTAMP", "d": "DOUBLE", "e": "DATE"}
    given = {"a": "1", "b": "[]", "c": "null", "d": "length(minutes)", "e": "null"}
    fields = {"call": "INTEGER!"} | {n: (k, {"expression": given[n]}) for n, k in kinds.items()}
    table(calls, "stg_kinds", fields, layer="passing", source="raw_calls")
    made = calls.generate()
    settings = yaml.safe_load(made["models/passing/stg_kinds.yml"])["models"][0]["config"]
    assert settings == {"schema": "passing", "materialized": "ephemeral"}
    sql = made["models/passing/stg_kinds.sql"].lower()
    for name, kind in kinds.items():
        assert f'as {kind.lower()}) as "{name}"' in " ".join(sql.split())


def test_a_figure_per_group_stays_unstored(calls) -> None:
    """An ordinary layer makes a table of a grain, so that it is grouped once."""
    fields = {"day": "DATE!", "n": ("BIGINT*", {"measure": {"count": "rows"}})}
    table(calls, "stg_days", fields, layer="passing", source="raw_calls", grain=["day"])
    made = yaml.safe_load(calls.generate()["models/passing/stg_days.yml"])
    assert made["models"][0]["config"]["materialized"] == "ephemeral"


def test_what_would_store_it_or_leave_it_unjudged_is_refused(calls) -> None:
    def refused(said: str) -> None:
        with pytest.raises(ContractError, match=said):
            calls.generate()

    keep = {"call": "INTEGER!", "day": "DATE*"}
    # By hand nothing says that a column has its type.
    table(calls, "stg_own", keep, layer="passing")
    calls.write("transform/models/passing/stg_own.sql", "select 1 as call, current_date as day")
    refused("stg_own.*passing is `materialized: ephemeral`.*Give the contract a `source`")
    (calls.root / "contracts/models/stg_own.odcs.yaml").unlink()
    (calls.root / "transform/models/passing/stg_own.sql").unlink()
    # A fingerprint is the hash of an address.
    fields = keep | {"made_from": "VARCHAR*"}
    steps = {"key": ["call"], "fingerprint": "made_from"}
    table(calls, "int_steps", fields, source="stg_calls", incremental=steps)
    refused("int_steps.*incremental keeps rows, and a hash.*stg_calls is not to be stored")
    (calls.root / "contracts/models/int_steps.odcs.yaml").unlink()
    # A model in Python is given tables.
    table(calls, "int_coded", keep, incremental=None)
    code = 'def model(dbt, session):\n    return dbt.ref("stg_calls")\n'
    calls.write("transform/models/intermediate/int_coded.py", code)
    refused("int_coded.*a model in Python is given tables")
    (calls.root / "contracts/models/int_coded.odcs.yaml").unlink()
    # People read a served table.
    calls.edit("covenant.yaml", lambda d: d["build"].update(served_layers=["passing", "marts"]))
    refused("stg_calls.*people read the tables of that layer")


@pytest.mark.parametrize(
    ("layer", "said"),
    [
        ({"constraints": True}, "a model that is never stored holds no constraints"),
        ({"materialized": "incremental"}, "'view', 'table' or 'ephemeral'"),
    ],
)
def test_a_layer_says_what_it_can(calls, layer, said, capsys) -> None:
    calls.edit("covenant.yaml", lambda d: d["layers"]["passing"].update(layer))
    assert main(["--root", str(calls.root), "check"]) == 1
    assert said in "".join(capsys.readouterr())


def test_a_dbt_project_that_stores_it_after_all_is_held(calls) -> None:
    """A generated file wins over dbt_project.yml, and a macro of dbt's name over both."""
    build(calls.project, staged=staged(calls))
    (target,) = (calls.project.lake() / "builds").glob("*/dbt")
    parsed = json.loads((target / "manifest.json").read_text())
    parsed["nodes"]["model.shop.stg_calls"]["config"]["materialized"] = "table"
    folder = calls.root / "judged"
    folder.mkdir()
    shutil.copy(target / "run_results.json", folder)
    (folder / "manifest.json").write_text(json.dumps(parsed))
    models = ["calls", "stg_calls"]
    verdict = release.judge(folder, {}, models=models, never_stored=["stg_calls"])
    assert "stg_calls: covenant.yaml says that it is never stored" in verdict.reason()
    assert release.judge(target, {}, models=models, never_stored=["stg_calls"]).passed


def test_a_question_goes_by_no_model_that_is_never_stored(calls) -> None:
    asked = {"q": {"model": "calls", "inputs": {"raw_raw_calls": "given"}}}
    calls.edit("covenant.yaml", lambda d: d.update(queries=asked))
    with pytest.raises(ContractError, match="stg_calls .* is never stored"):
        calls.generate()
    assert columns(calls.full(STEP))  # the contract itself is whole


def test_there_is_no_file_that_is_a_copy_of_such_a_model(calls) -> None:
    fields = {"call": "INTEGER!", "day": "DATE*", "address": "VARCHAR*", "minutes": "INTEGER*"}
    table(calls, "sent", fields, layer=None, exportOf="stg_calls")
    with pytest.raises(ContractError, match="stg_calls is never stored, so there is no file"):
        calls.generate()


def test_a_function_neither_gives_such_a_model_its_rows_nor_reads_one(calls) -> None:
    calls.edit("covenant.yaml", lambda d: d.update(transforms={"far": "shop.rules:far"}))
    given = {"call": "INTEGER!", "far": "INTEGER*"}
    beside = {"calls": {"model": "stg_calls", "columns": ["call"]}}
    ways = {
        "far_calls.*dbt can write only SQL": ("passing", "raw_calls", {}),
        "a model in Python.*none for stg_calls": ("intermediate", "stg_calls", {}),
        "Python.*none for stg_calls": ("marts", "calls", {"beside": beside}),
    }
    for said, (layer, source, more) in ways.items():
        table(
            calls,
            "far_calls",
            given,
            layer=layer,
            source=source,
            transform={"callable": "far", **more},
        )
        with pytest.raises(ContractError, match=said):
            calls.generate()
