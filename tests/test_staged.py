"""A project that loads its own files and has covenant build them: the same id, gate and log as for
files covenant brought in. With real dbt."""

import json
import subprocess
from pathlib import Path

import duckdb
import pyarrow
import pyarrow.parquet
import pytest
import yaml
from conftest import Edit, Shop, columns, custom
from incremental_shop import KEY, MARK, contract, keep_latest

from covenant.build import part, release, run, steps
from covenant.build.manifest import BuildManifestError
from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.build.staged import Prepared, Staged, prepare
from covenant.cli import main

MACRO = """
{% macro lake(table) %}
read_parquet('{{ env_var("COVENANT_STAGED") }}/' || '{{ table }}' || '/**/*.parquet')
{% endmacro %}
"""
RATES = """
select ordered_on, {{ covenant_round(var('rate') ~ '.005::double', 2) }} as rate
from {{ ref('int_orders') }}
"""


RAW = ("macro", "schema", "prefix", "materialized")


def raw(*without: str, **given: object) -> Edit:
    """A change of the settings of the raw layer."""

    def change(d):
        d["raw"] = {name: v for name, v in (d["raw"] | given).items() if name not in without}

    return change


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


def test_a_model_reads_the_files_itself_and_no_table_holds_them(typed) -> None:
    """What a raw table holds and no model after it may, such as an address, is in none then."""

    def reads_lake(d):
        d["layers"]["intermediate"] |= {"reads_lake": True, "materialized": "table"}

    typed.edit("covenant.yaml", raw(*RAW, dir=None)).edit("covenant.yaml", reads_lake)
    typed.edit("contracts/orders.odcs.yaml", lambda d: d["customProperties"].clear())
    typed.edit(
        "contracts/models/int_orders.odcs.yaml",
        lambda d: d["customProperties"][1].update(value="orders"),
    )
    for old in (typed.root / "transform/models/base").glob("*"):
        old.unlink()
    typed.sync()
    assert main(["--root", str(typed.root), "lint", "sql"]) == 0
    given = files(typed)
    made = build(typed.project, staged=Staged(given))
    assert {*made.outputs["tables"]} == {"intermediate.int_orders", "marts.fct_daily_sales"}
    _, warehouse = run.latest_build(typed.project.lake())
    with duckdb.connect(str(warehouse), read_only=True) as con:
        ((rows, orders),) = con.sql(
            "select count(*), count(distinct order_id) from intermediate.int_orders"
        ).fetchall()
        assert rows == orders > 0
    # A value that its type would change stops the build, as in a table of its own.
    odd = typed.root / "odd.parquet"
    duckdb.sql(
        f"""copy (select 'Z' as order_id, timestamp '2026-01-01 12:00' as ordered_on, 'x' as status,
        1::decimal(18, 2) as amount, timestamp '2026-01-01' as updated_at) to '{odd}'"""
    )
    with pytest.raises(BuildFailed, match=r"not built \(int_orders\)"):
        build(typed.project, staged=Staged({"orders": given["orders"] | {"odd.parquet": odd}}))
    logs = "".join(p.read_text() for p in typed.root.rglob("*.log"))
    assert "ordered_on: the file holds a value that is no DATE" in logs


def written(shop: Shop, name: str, sql: str) -> Path:
    path = shop.root / "more" / name
    path.parent.mkdir(exist_ok=True)
    duckdb.sql(f"copy ({sql}) to '{path}' (format parquet)")
    return path


def held(shop: Shop, sql: str) -> list[tuple]:
    _, warehouse = run.latest_build(shop.project.lake())
    with duckdb.connect(str(warehouse), read_only=True) as con:
        return con.sql(sql).fetchall()


def test_covenant_reads_the_files_where_the_project_names_no_macro(typed) -> None:
    """One file more has a column that the others lack and its columns in another order, in a
    folder that is named as if it said what the column holds."""
    channel = {"name": "channel", "physicalType": "VARCHAR", "description": "Where it was sold."}
    channel["customProperties"] = [{"property": "mayBeAbsent", "value": True}]
    typed.edit("covenant.yaml", raw("macro"))
    typed.edit("contracts/orders.odcs.yaml", lambda d: d["schema"][0]["properties"].append(channel))
    (typed.root / "transform/macros/lake.sql").unlink()
    typed.sync()
    given = files(typed)
    build(typed.project, staged=Staged(given))
    assert held(typed, "select distinct channel from base.base_orders") == [(None,)]
    figures = "select count(*), sum(amount)::double from base.base_orders"
    ((count, amount),) = held(typed, figures)
    given["orders"]["channel=shop/more.parquet"] = written(
        typed,
        "more.parquet",
        """select 1.5::decimal(18, 2) as amount, 'web' as channel, timestamp '2026-01-09' as
        updated_at, 'paid' as status, date '2026-01-09' as ordered_on, 'Z' as order_id""",
    )
    found = part.run(typed.project, Staged(given), ["base_orders"], typed.root / "part")
    with duckdb.connect(str(found.warehouse), read_only=True) as con:
        assert con.sql(figures).fetchall() == [(count + 1, pytest.approx(amount + 1.5))]
        said = con.sql("select channel, count(*) from base.base_orders group by 1 order by 1")
        said = said.fetchall()
    assert said == [("web", 1), (None, count)]


def test_a_table_without_files_has_its_columns_and_a_missing_one_stops_the_build(typed) -> None:
    typed.edit("covenant.yaml", raw("macro")).sync()
    text = (typed.root / "transform/models/base/base_orders.sql").read_text()
    assert "covenant_files('orders', {" in text
    none = part.run(typed.project, Staged({"orders": {}}), ["base_orders"], typed.root / "part")
    with duckdb.connect(str(none.warehouse), read_only=True) as con:
        made = con.sql("select column_name, column_type from (describe base.base_orders)")
        assert dict(made.fetchall())["amount"] == "DECIMAL(18,2)"
        assert con.sql("select count(*) from base.base_orders").fetchall() == [(0,)]
    short = written(typed, "short.parquet", "select 'A' as order_id")
    with pytest.raises(BuildFailed, match="base_orders"):
        build(typed.project, staged=Staged({"orders": {"short.parquet": short}}))
    with pytest.raises(BuildFailed, match=r"orders/a\.csv: covenant reads Parquet"):
        build(typed.project, staged=Staged({"orders": {"a.csv": short}}))


def read_as(shop: Shop, kinds: dict[str, str], *given: str) -> part.Part:
    """The raw orders with these columns more, from a file for each query."""
    more = [{"name": n, "physicalType": kind, "description": "x"} for n, kind in kinds.items()]
    shop.edit("covenant.yaml", raw("macro"))
    shop.edit("contracts/orders.odcs.yaml", lambda d: d["schema"][0]["properties"].extend(more))
    shop.sync()
    base = """'{n}' as order_id, date '2026-01-09' as ordered_on, 'paid' as status,
        1::decimal(18, 2) as amount, timestamp '2026-01-09' as updated_at"""
    made = {
        f"{n}.parquet": written(
            shop, f"{n}.parquet", f"select {base.format(n=n)}{', ' * bool(q)}{q}"
        )
        for n, q in enumerate(given)
    }
    return part.run(shop.project, Staged({"orders": made}), ["base_orders"], shop.root / "part")


@pytest.mark.parametrize(
    ("kind", "exact", "floating", "said"),
    [
        ("BIGINT", "9007199254740993", "1::double", "as BIGINT and as DOUBLE"),
        ("INTEGER", "16777217", "1::float", "as INTEGER and as FLOAT"),
        ("DECIMAL(18, 2)", "99999999999999.99", "1::float", "as DECIMAL(16,2) and as FLOAT"),
        ("BIGINT[]", "[9007199254740993]", "[1::double]", "as BIGINT[] and as DOUBLE[]"),
        ("STRUCT(n BIGINT)", "{'n': 9007199254740993}", "{'n': 1::double}", "STRUCT(n BIGINT)"),
    ],
    ids=["double", "float", "decimal", "list", "struct"],
)
def test_files_that_mix_exact_numbers_and_others_stop_the_build(
    typed, capfd, kind, exact, floating, said
) -> None:
    """DuckDB reads them as the widest type, so the number is another one before any cast."""
    done = read_as(typed, {"price": kind}, f"{exact} as price", f"{floating} as price")
    told = capfd.readouterr().out
    assert not done.passed
    assert "orders.price: its files hold it as" in told and said in told
    assert "9007199254740" not in told and "16777217" not in told and "999999.99" not in told


def test_files_of_several_types_are_read_where_no_value_changes(typed) -> None:
    kinds = {"id": "BIGINT", "whole": "BIGINT", "price": "DECIMAL(18, 2)", "rate": "DOUBLE",
             "many": "BIGINT[]", "late": "DOUBLE", "never": "DECIMAL(9, 2)"}  # fmt: skip
    done = read_as(
        typed,
        kinds,
        """9007199254740993 as id, 1::integer as whole, 99999999999999.99 as price,
        0.5::float as rate, [9007199254740993] as many, null::double as never""",
        """null::double as id, 9007199254740993 as whole, null::float as price,
        0.1::double as rate, null::double[] as many, null::double as never, 2.5 as late""",
        # What a job writes for a day without any value.
        """null as id, null::float as whole, 2::integer as price, null as rate, null as many,
        null as never""",
    )
    assert done.passed
    with duckdb.connect(str(done.warehouse), read_only=True) as con:
        rows = con.sql(f"select {', '.join(kinds)} from base.base_orders order by order_id")
        assert [tuple(map(str, row)) for row in rows.fetchall()] == [
            (
                "9007199254740993",
                "1",
                "99999999999999.99",
                "0.5",
                "[9007199254740993]",
                *["None"] * 2,
            ),
            ("None", "9007199254740993", "None", "0.1", "None", "2.5", "None"),
            ("None", "None", "2.00", *["None"] * 4),
        ]


@pytest.mark.parametrize(
    ("kind", "one", "other", "refused"),
    [
        ("DECIMAL(38, 2)", f"{'1' * 38}::decimal(38, 0)", "0.05::decimal(18, 2)",
         "its files hold it as"),
        ("DECIMAL(38, 2)", f"{'1' * 36}::decimal(36, 0)", "0.05::decimal(18, 2)", None),
        ("DECIMAL(18, 2)", "5::bigint", "1.23::decimal(9, 2)", None),
        ("TIMESTAMP", "timestamp_ns '2026-01-01 10:00:00.123456789'",
         "timestamp '2026-01-01 10:00:00'", "a value that is no TIMESTAMP"),
        ("TIMESTAMP", "date '2026-01-01'", "timestamp '2026-01-01 10:00:00'", None),
    ],
)  # fmt: skip
def test_two_files_whose_types_become_one_keep_their_values(
    typed,
    capfd,
    kind,
    one,
    other,
    refused,
) -> None:
    """DuckDB takes the type of both before any cast of ours: of two decimals the one with more
    digits before the point, and the cents of the other are gone."""
    done = read_as(typed, {"v": kind}, f"{one} as v", f"{other} as v")
    said = capfd.readouterr().out
    assert done.passed is (refused is None), said
    assert refused is None or refused in said


@pytest.mark.parametrize(
    ("kind", "held"),
    [
        ("VARCHAR", "'abc'::blob"),
        ("VARCHAR", "null::blob"),
        ("STRUCT(path VARCHAR, bytes BLOB)", "{'path': 'a', 'bytes': '\\xFF'::blob}"),
        ("UUID", "'\\x00\\x01\\x02\\x03\\x04\\x05\\x06\\x07\\x08\\x09abcdef'::blob"),
    ],
)
def test_bytes_that_are_the_value_as_they_stand_are_read(typed, capfd, kind, held) -> None:
    done = read_as(typed, {"v": kind}, f"{held} as v")
    assert done.passed, capfd.readouterr().out


def test_bytes_that_a_file_does_not_call_text_stop_the_build(typed, capfd) -> None:
    done = read_as(typed, {"name": "VARCHAR"}, "'caf\\xC3\\xA9'::blob as name")
    assert not done.passed
    assert "orders.name: a file holds it as bytes that it does not call" in capfd.readouterr().out


@pytest.mark.parametrize("macro", ["lake", None], ids=["its own macro", "covenant's"])
def test_a_file_whose_decimals_duckdb_would_round_stops_the_build(typed, macro) -> None:
    """Whatever it is called, and whichever macro would read it and give its column another name. No
    cast could tell afterwards."""
    if macro is None:
        typed.edit("covenant.yaml", raw("macro")).sync()
    (name, path), *_ = files(typed)["orders"].items()
    held = pyarrow.parquet.read_table(path)
    held = held.append_column("amt", held["amount"].cast(pyarrow.decimal256(39, 2)))
    pyarrow.parquet.write_table(held, typed.root / "wide.data")
    staged = Staged({"orders": {"day/wide.parquet": typed.root / "wide.data"}})
    said = "orders, day/wide.parquet: amt holds a decimal of 39 digits"
    with pytest.raises(BuildManifestError, match=said):
        part.run(typed.project, staged, ["base_orders"], typed.root / "part")
    with pytest.raises(BuildFailed, match=said):
        build(typed.project, staged=staged)


def test_a_file_given_by_its_path_is_asked_too(tmp_path) -> None:
    (tmp_path / "terms/day").mkdir(parents=True)
    file, kind = tmp_path / "terms/day/w.data", pyarrow.decimal256(39, 2)
    pyarrow.parquet.write_table(pyarrow.table({"amt": pyarrow.array([1], kind)}), file)
    for path, called in ((file, "w.data"), (tmp_path / "terms", "day/w.data")):
        with pytest.raises(
            BuildManifestError, match=f"^terms, {called}: amt holds a decimal of 39"
        ):
            prepare(Staged({}, paths={"terms": path}))


@pytest.mark.parametrize(
    "folder", ["shop[1]", "shop*", "shop's [1]"], ids=["brackets", "star", "quote"]
)
def test_a_folder_whose_name_is_a_pattern_is_read_as_it_is_called(typed, folder) -> None:
    """DuckDB finds no file under shop[1], or those of shop1, and the tables were empty."""
    given = files(typed)
    (typed.root.parent / "shop1").mkdir()
    there = Shop(typed.root.rename(typed.root.parent / folder))
    there.edit("covenant.yaml", raw("macro")).sync()
    moved = {n: there.root / p.relative_to(typed.root) for n, p in given["orders"].items()}
    found = part.run(there.project, Staged({"orders": moved}), ["base_orders"], there.root / "part")
    with duckdb.connect(str(found.warehouse), read_only=True) as con:
        ((rows,),) = con.sql("select count(*) from base.base_orders").fetchall()
    assert rows == sum(1 for _ in there.sample.splitlines()) - 1


def test_a_view_of_files_is_refused_in_such_a_folder_too(typed) -> None:
    given = files(typed)
    there = Shop(typed.root.rename(typed.root.parent / "shop[1]"))
    there.edit("covenant.yaml", raw("macro", materialized="view")).sync()
    moved = {n: there.root / p.relative_to(typed.root) for n, p in given["orders"].items()}
    with pytest.raises(BuildFailed, match="base.base_orders is a view of files"):
        build(there.project, staged=Staged({"orders": moved}))


def test_a_table_whose_files_are_not_all_found_stops_the_build(typed, monkeypatch, capfd) -> None:
    def one_more(self, folder):
        return {"COVENANT_STAGED": str(folder), "COVENANT_STAGED_FILES": '{"orders": 2}'}

    monkeypatch.setattr(Prepared, "environment", one_more)
    assert not read_as(typed, {}, "").passed
    assert "orders: 1 of its 2 files are found under" in capfd.readouterr().out


def dbt(shop: Shop, *command: str) -> subprocess.CompletedProcess[str]:
    env = steps.dbt_environment(shop.project, shop.project.lake())
    env = {name: v for name, v in env.items() if not name.startswith("COVENANT_STAGED")}
    env["COVENANT_WAREHOUSE"] = str(shop.root / "by-hand.duckdb")
    asked = steps.dbt_command(shop.project, *command)
    return subprocess.run(asked, env=env, capture_output=True, text=True, check=False)


def test_dbt_reads_the_project_without_files_and_builds_no_table_of_them(typed) -> None:
    typed.edit("covenant.yaml", raw("macro")).sync()
    for command in (["parse"], ["ls"], ["docs", "generate"]):
        read = dbt(typed, *command)
        assert read.returncode == 0, read.stdout
    ran = dbt(typed, "run", "--select", "base_orders")
    assert ran.returncode and "orders: no files were named for it" in ran.stdout


@pytest.mark.parametrize("call", ["read_parquet('/x')", "read_text('x')", "glob('*')", "'/x.csv'"])
def test_no_expression_of_a_contract_reads_a_file(typed, call) -> None:
    typed.edit("covenant.yaml", raw("macro"))
    column = {"name": "secret", "physicalType": "VARCHAR", "description": "x"}
    text = f"(select max(content) from {call})"
    column["customProperties"] = [{"property": "expression", "value": text}]
    typed.edit(
        "contracts/models/int_orders.odcs.yaml",
        lambda d: d["schema"][0]["properties"].append(column),
    )
    with pytest.raises(ValueError, match="contract SQL is one read-only expression"):
        typed.generate()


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


def test_an_ephemeral_model_may_read_the_staged_files_and_leaves_nothing_behind(typed) -> None:
    """What only feeds the build and must not be kept, such as an address that is looked up once."""
    ephemeral = "{{ config(materialized='ephemeral') }}\n"
    typed.write(
        "transform/models/staging/passing.sql", f"{ephemeral}select * from {{{{ lake('orders') }}}}"
    )
    counted = "{{ config(materialized='table') }}\nselect count(*) as n from {{ ref('passing') }}"
    typed.write("transform/models/intermediate/n.sql", counted)
    checks = {"name": "passing", "columns": [{"name": "order_id", "data_tests": ["not_null"]}]}
    typed.write("transform/models/staging/p.yml", yaml.safe_dump({"models": [checks]}))
    first = {"staging": {"dir": "staging", "schema": "staging", "reads_lake": True}}

    def config(d):
        d["layers"] = {**first, **d["layers"]}
        d["build"] = {"tests": "after"}

    typed.edit("covenant.yaml", config)
    made = build(typed.project, staged=Staged(files(typed)))
    with duckdb.connect(str(run.latest_build(typed.project.lake())[1]), read_only=True) as con:
        assert con.execute("select n > 0 from n").fetchall() == [(True,)]
        found = con.execute("select table_name from information_schema.tables").fetchall()
    assert ("n",) in found and ("passing",) not in found
    # Its tests count as any other.
    checks["columns"][0]["data_tests"] = [{"accepted_values": {"arguments": {"values": ["none"]}}}]
    typed.write("transform/models/staging/p.yml", yaml.safe_dump({"models": [checks]}))
    with pytest.raises(BuildFailed, match="accepted_values_passing_order_id__none"):
        build(typed.project, staged=Staged(files(typed)))
    assert release.latest_id(typed.project.lake() / "builds") == made.build_id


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

    monkeypatch.setattr(steps.subprocess, "run", goes_on)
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


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_no_build_does_without_a_model_that_a_contracts_rule_reads(typed, tests_per) -> None:
    def calendar(d) -> None:
        d["tests_per"] = tests_per
        given = {"model": "calendar", "schema": "intermediate", "columns": {"day": "DATE"}}
        d["references"] = {"calendar": given}

    def rule(d) -> None:
        query = "select count(*) from {object} where ordered_on not in (select day from {calendar})"
        d["schema"][0]["quality"].append(
            {"name": "days_known", "type": "sql", "dimension": "consistency", "severity": "error",
             "description": "Every day is in the calendar.", "query": query, "mustBe": 0}
        )  # fmt: skip

    typed.edit("covenant.yaml", calendar)
    typed.write("transform/models/intermediate/calendar.sql", "select date '1999-01-01' as day")
    typed.edit("contracts/models/fct_daily_sales.odcs.yaml", rule).sync()
    for without in ([], ["calendar"]):
        with pytest.raises(BuildFailed, match="days_known|contract's rule and reads a model"):
            build(typed.project, staged=Staged(files(typed), leave_out=without))
    assert release.latest_id(typed.project.lake() / "builds") is None


def test_other_words_in_a_contract_explain_no_restated_amount(typed) -> None:
    given = files(typed)
    first = build(typed.project, staged=Staged(given))
    for path in given["orders"].values():
        new = path.with_suffix(".new")
        duckdb.sql(
            "COPY (SELECT * REPLACE ((amount + 1)::DECIMAL(18, 2) AS amount) "
            f"FROM read_parquet('{path}', hive_partitioning = false)) TO '{new}' (FORMAT parquet)"
        )
        new.replace(path)
    said = {"description": "The same, in other words."}
    typed.edit("contracts/orders.odcs.yaml", lambda d: d["schema"][0].update(said)).sync()
    with pytest.raises(BuildHeld, match="marts.fct_daily_sales changed"):
        build(typed.project, staged=Staged(files(typed)))
    assert release.latest_id(typed.project.lake() / "builds") == first.build_id


def test_a_view_of_files_that_are_gone_after_dbt_ran_is_refused(typed) -> None:
    typed.edit("covenant.yaml", lambda d: d["raw"].update(materialized="view")).sync()
    with pytest.raises(BuildFailed, match="base.base_orders is a view of files.*as a table"):
        build(typed.project, staged=Staged(files(typed)))
    assert release.latest_id(typed.project.lake() / "builds") is None


def test_what_is_in_a_folder_of_paths_is_followed_and_watched(typed, tmp_path) -> None:
    real, folder = tmp_path / "v1", tmp_path / "terms"
    real.mkdir()
    folder.mkdir()
    (real / "a.csv").write_text("1")
    (folder / "current").symlink_to(real)

    def given():
        return prepare(Staged(files(typed), paths={"terms": folder}))

    first = given()
    assert first.pinned["paths"]["terms"].keys() == {"current/a.csv"} and not first.changed()
    (real / "b.csv").write_text("2")  # dbt would read it, and the build's id doesn't say so
    assert first.changed() == [str(folder / "current/b.csv")]
    assert given().pinned != first.pinned


def test_dbt_reads_each_variable_as_it_was_given(typed) -> None:
    typed.write(
        "transform/models/intermediate/said.sql",
        "select typeof({{ var('small') }}) as t, '{{ var('text') }}' as said, "
        "'{{ var('nested')['a'][1] }}' as inner",
    )
    given = {"small": 1e-05, "text": "caf\u00e9 \U0001f600: yes", "nested": {"a": [1, "no"]}}
    build(typed.project, staged=Staged(files(typed), vars=given))
    _, warehouse = run.latest_build(typed.project.lake())
    with duckdb.connect(str(warehouse), read_only=True) as con:
        ((kind, said, inner),) = con.execute("from said").fetchall()
    assert (said, inner) == (given["text"], "no") and kind != "VARCHAR"
    for bad in ({"by_size": {9: "a"}}, {"by_size": [{"a": {None: 1}}]}):
        with pytest.raises(BuildFailed, match="by_size has the key .*use text"):
            build(typed.project, staged=Staged(files(typed), vars=bad))


def test_a_file_that_broke_a_rule_is_left_out_by_the_project_itself(typed) -> None:
    first = build(typed.project, staged=Staged(files(typed, "day=2026-01-03")))
    build(typed.project, staged=Staged(files(typed)))
    lake = typed.project.lake()
    run.rollback(lake, first.build_id, "the third is wrong", typed.tables)
    with pytest.raises(BuildHeld, match="in your own code") as held:
        build(typed.project, staged=Staged(files(typed)))
    assert "covenant ingest" not in str(held.value)


# A part of a project ----------------------------------------------------------------


def test_a_part_is_run_over_files_and_nothing_is_served(typed, tmp_path) -> None:
    given = files(typed)
    found = part.run(typed.project, Staged(given), ["base_orders"], tmp_path / "part")
    assert found.passed and found.statuses["model.shop.base_orders"] == "success"
    assert "model.shop.fct_daily_sales" not in found.statuses
    with duckdb.connect(str(found.warehouse), read_only=True) as con:
        assert con.execute("select count(*) > 0 from base.base_orders").fetchall() == [(True,)]
    assert not (typed.project.lake() / "builds").exists()
    # A test that fails says so, and a second run starts in an empty folder. It is of no build.
    of_none = "'{{ env_var('COVENANT_BUILD_ID') }}' = ''"
    sql = f"select 1 as n from {{{{ ref('base_orders') }}}} where {of_none}"
    typed.write("transform/tests/none_at_all.sql", sql)
    asked = ["base_orders", "none_at_all"]
    found = part.run(typed.project, Staged(given), asked, tmp_path / "part")
    assert not found.passed and found.statuses["test.shop.none_at_all"] == "fail"
    with pytest.raises(ValueError, match="no raw contract is named refunds"):
        part.run(typed.project, Staged({"refunds": {}}), asked, tmp_path / "part")
    with pytest.raises(ValueError, match="name the models and the tests"):
        part.run(typed.project, Staged(given), [], tmp_path / "part")


def test_a_part_of_a_project_carries_no_rows(typed, tmp_path) -> None:
    typed.edit("contracts/models/int_orders.odcs.yaml", keep_latest).sync()
    days = files(typed)["orders"]
    before = build(typed.project, staged=Staged({"orders": dict(list(days.items())[:-1])}))
    found = part.run(
        typed.project, Staged({"orders": days}), ["+fct_daily_sales"], tmp_path / "part"
    )
    assert found.passed
    with duckdb.connect(str(found.warehouse), read_only=True) as con:
        listed = {
            name for (name,) in con.execute("select table_name from duckdb_tables()").fetchall()
        }
        rows = con.execute("select count(*) from intermediate.int_orders").fetchall()
    assert "int_orders__before" not in listed
    whole = build(typed.project, staged=Staged({"orders": days}))
    said = whole.carried["int_orders"]
    assert said["from"] == before.build_id
    assert rows == [(said["kept"] + said["worked_out"],)]


def test_only_what_an_incremental_table_can_reach_counts(typed) -> None:
    """The dbt variable names the day of the run, so it is another in each build."""
    macros, model = "transform/macros", "transform/models/intermediate/int_scored.sql"
    scored = (
        "select order_id, amount * {} as score, input_hash "
        "from {{{{ ref('int_scored__pending') }}}}"
    )
    made = contract(
        "int_scored",
        [KEY, "score DECIMAL(18, 2)", MARK],
        ("incremental", {"from": "int_orders", "fingerprint": "input_hash"}),
    )
    typed.write("contracts/models/int_scored.odcs.yaml", made).write(model, scored.format(2)).sync()
    typed.write(f"{macros}/days.sql", "{% macro day() %}'{{ var('day') }}'{% endmacro %}")
    typed.write("transform/models/intermediate/int_day.sql", "select {{ day() }} as day")
    given = Staged(files(typed)).files

    def why(day: str) -> str | None:
        manifest = build(typed.project, staged=Staged(given, vars={"day": day}))
        return manifest.carried["int_scored"].get("why")

    assert why("1") == "no build is in use yet"
    assert why("2") is None
    # The model reaches it through another macro.
    twice = "{{% macro twice() %}}({} + 0 * {{{{ day() }}}}){{% endmacro %}}"
    typed.write(f"{macros}/twice.sql", twice.format(2)).write(model, scored.format("{{ twice() }}"))
    assert why("2") == f"{model} changed"
    assert why("3") == "the dbt variable day is another"
    typed.write(f"{macros}/twice.sql", twice.format(4))
    assert why("3") == f"the macro twice in {macros}/twice.sql changed"
    # dbt calls this one, whoever names it.
    typed.write(f"{macros}/own.sql", "{% macro shop__get_show_grant_sql(relation) %}{% endmacro %}")
    assert why("3") == f"the macro shop__get_show_grant_sql in {macros}/own.sql is new"


def test_replay_staged_pin(typed, tmp_path, capsys):
    import shutil
    import sys

    folder = tmp_path / "inputs"
    paths = folder / "paths"
    paths.mkdir(parents=True)
    note = paths / "note"
    note.write_text("pinned")
    staged = Staged(files(typed), vars={"rate": 2}, paths={"note": note}, attached={"version": 1})
    made = build(typed.project, staged=staged)
    shutil.copytree(typed.root / "own-lake", folder / "files/orders")
    other = tmp_path / "other"
    shutil.copytree(typed.root, other, ignore=shutil.ignore_patterns("lake", "own-lake", ".venv"))
    (other / ".venv").symlink_to(Path(sys.prefix), target_is_directory=True)
    args = ["--root", str(typed.root), "diff", "--against", str(other)]
    assert main(args) == 1
    capsys.readouterr()
    args.extend(["--staged-from", str(folder)])
    assert main(args) == 0, capsys.readouterr()
    report = json.loads(capsys.readouterr().out)
    assert report["same"] and report["pin"] == made.build_id
    note.write_text("changed")
    assert main(args) == 1
    assert "pinned hash" in capsys.readouterr().err
    assert release.latest_id(typed.project.lake() / "builds") == made.build_id
