"""Builds with real dbt: what is served, what is held, and that the same inputs give the same
build. test_release.py has the gate's own cases, on run records made by hand."""

import json
import re
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import duckdb
import msgpack
import pytest
import yaml
from builds import HEADER, KEPT, SERVED, ask, copy_there, land, pushed, row, served
from conftest import Api, Shop, columns, custom, keyed
from models import table

from covenant.build import kept, old_sources, release, run, steps
from covenant.build.run import BuildFailed, BuildHeld
from covenant.cli import main
from covenant.contracts import ContractError
from covenant.lake import remote, store
from covenant.lake.huggingface import HuggingFace
from covenant.lake.remote import AnotherLedger
from covenant.project import Dataset, Project
from covenant.status import build_problems, lines


@pytest.fixture
def again(built, monkeypatch, tmp_path):
    """The kept build's inputs as if they had never been built. What dbt left of them stands in for
    dbt, once `change` has been at it, and ends with `status`."""
    kept = built.project.lake() / "builds" / served(built)
    left = tmp_path / "left"
    shutil.copytree(kept, left)
    (left / "warehouse.duckdb").chmod(0o644)
    shutil.rmtree(kept)

    def build(change=lambda left: None, status=0):
        def dbt(given, directory, build_id):
            shutil.copytree(left, directory, dirs_exist_ok=True)
            (directory / "manifest.json").unlink()
            return status

        change(left)
        monkeypatch.setattr(run, "_run_dbt", dbt)
        return run.build(built.project)

    return build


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


def test_a_project_in_a_folder_named_as_a_pattern_reads_its_own_files(shop) -> None:
    """DuckDB takes shop[1] for a pattern, and found no pin there."""
    there = Shop(shop.root.rename(shop.root.with_name("shop[1]")))
    land(there, there.sample)
    run.build(there.project)
    assert ask(there, "select source, files from raw.pinned_files") == [("shop-orders", 1)]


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


def test_the_rules_of_a_source_without_a_file_are_no_pass(shop, capsys) -> None:
    source = yaml.safe_load((shop.root / "catalog/shop-orders.yaml").read_text())
    contract = yaml.safe_load((shop.root / "contracts/orders.odcs.yaml").read_text())
    given = {p["property"]: p for p in contract["customProperties"]}
    given["catalogSource"]["value"] = "members"
    contract["id"] = contract["schema"][0]["name"] = "members"
    contract["schema"][0].pop("physicalName", None)
    contract["slaProperties"] = [
        {"property": "latency", "element": "members.ordered_on", "value": 3, "unit": "d"}
    ]
    shop.write("catalog/members.yaml", yaml.safe_dump(source | {"id": "members"}))
    shop.write("contracts/members.odcs.yaml", yaml.safe_dump(contract))
    shop.sync()
    land(shop, shop.sample)
    assert main(["--root", str(shop.root), "build"]) == 0
    manifest, _ = run.latest_build(shop.project.lake())
    said = {
        t: {r.status for r in manifest.quality if r.contract == t} for t in ("orders", "members")
    }
    assert said == {"orders": {"pass"}, "members": {"no_data"}}
    assert manifest.quality_for({"members"}) == []
    rules = sum(r.contract == "members" for r in manifest.quality)
    err = capsys.readouterr().err
    assert f"members: {rules} rules judged nothing, for want of rows" in err
    (told,) = [line for line in lines(shop.project, date.today()) if "members" in line]
    assert told.startswith("members: not loaded")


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


@pytest.mark.parametrize("tests_per", ["rule", "table"])
@pytest.mark.parametrize(
    ("asked_by", "limit"),
    [
        # The float next to 2**53 + 3 is one more. As a limit it let itself through, and as a
        # rule's measure, below a limit of one more, it was refused.
        ("limit", 2**53 + 3),
        ("maximum", 2**53 + 4),
        ("rule", 2**53 + 4),
        # A float holds these, but not in the fewest digits that say it.
        ("maximum", 10**16 + 1),
        ("rule", 1000000000000000128),
    ],
)
def test_a_limit_past_what_a_float_holds_is_exact_in_a_build(
    shop, tests_per, asked_by, limit
) -> None:
    said = {"limit": f"below {limit}", "maximum": f"{limit - 1}", "rule": "Most"}[asked_by]

    def limited(d):
        amount = columns(d)["amount"]
        amount["physicalType"] = "DECIMAL(38, 2)"
        if asked_by == "limit":
            amount["logicalTypeOptions"] = {"exclusiveMaximum": limit}
            return
        if asked_by == "maximum":  # the last that is let in
            amount["logicalTypeOptions"] = {"maximum": limit - 1}
            return
        rule = {
            "name": "most",
            "type": "sql",
            "query": "select coalesce(max({property}), 0) from {object}",
        }
        rule |= {"description": "Most.", "dimension": "accuracy", "severity": "error"}
        amount["quality"] = [rule | {"mustBeLessThan": limit}]

    for name in ("models/int_orders", "models/fct_daily_sales"):
        (shop.root / f"contracts/{name}.odcs.yaml").unlink()
    (shop.root / "products/sales.odps.yaml").unlink()
    shop.edit("contracts/orders.odcs.yaml", limited)
    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per)).sync()
    land(shop, HEADER + row("Z1", amount=f"{limit - 1}.00"), "2026-02")
    good = run.build(shop.project)
    assert {r.status for r in good.quality} == {"pass"}
    land(shop, HEADER + row("Z1", amount=f"{limit}.00"), "2026-02")
    with pytest.raises(BuildFailed, match=said):
        run.build(shop.project)
    assert run.latest_build(shop.project.lake())[0].build_id == good.build_id


def test_two_rows_equally_late_that_differ_hold_the_build(built) -> None:
    built.edit("contracts/orders.odcs.yaml", keyed("order_id"))
    built.edit("contracts/orders.odcs.yaml", lambda d: custom(d, "latestBy", "ordered_on"))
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


def test_a_first_build_that_does_not_repeat_is_held_until_the_owner_serves_it(shop) -> None:
    def noisy(contract) -> None:
        contract["schema"][0].pop("quality")
        said = [{"property": "expression", "value": "sum(amount * random())"}]
        columns(contract)["sales"]["customProperties"] = said

    shop.edit("contracts/models/fct_daily_sales.odcs.yaml", noisy)
    shop.edit("covenant.yaml", lambda d: d["layers"]["marts"].update(materialized="view"))
    shop.edit("covenant.yaml", lambda d: d.update(sql_functions=["random"]))
    shop.sync()
    land(shop, shop.sample)
    lake = shop.project.lake()
    with pytest.raises(BuildFailed, match="gave another result.* covenant rollback build-"):
        run.build(shop.project, rebuild=True)
    with pytest.raises(BuildHeld, match="another result: marts.fct_daily_sales. It is held") as no:
        run.build(shop.project)
    assert served(shop) is None
    (said,) = [p for p in build_problems(shop.tables, lake) if " is held: " in p]
    assert said.startswith(f"{no.value.build_id} is held: the same inputs gave another result")
    run.rollback(lake, no.value.build_id, "a sample is meant to vary")
    assert run.build(shop.project).build_id == served(shop) == no.value.build_id


def test_models_that_read_one_source_are_built_together(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d["layers"]["intermediate"].update(reads_lake=True))
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    for name in ("one", "two", "three"):
        count = "select count(*) as n from {{ source('raw', 'orders') }}"
        shop.write(f"transform/models/intermediate/int_{name}.sql", count)
    land(shop, shop.sample)
    run.build(shop.project)
    assert ask(shop, "select n from int_two") == [(73,)]


def test_what_dbt_reads_otherwise_than_the_id_says_holds_the_build(built, monkeypatch) -> None:
    dbt, models = run._run_dbt, built.root / "transform/models/intermediate"
    model, late = models / "int_extra.sql", models / "int_late.sql"
    built.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    text = "select 1 as n, '{{ env_var('SHOP_' ~ 'RATE', '1') }}' as rate"
    model.write_text(text)

    def edited(*args):
        """The files change once they have been hashed, and are back when dbt has read them."""
        model.write_text(text.replace("1 as n", "2 as n"))
        late.write_text("select 1 as n")
        status = dbt(*args)
        model.write_text(text)
        late.unlink()
        return status

    monkeypatch.setattr(run, "_run_dbt", edited)
    before = served(built)
    with pytest.raises(BuildFailed) as failed:
        run.build(built.project)
    said = str(failed.value)
    both = "transform/models/intermediate/int_extra.sql, transform/models/intermediate/int_late.sql"
    assert f"{both} changed while the build ran" in said
    assert "dbt read the environment variable SHOP_RATE" in said
    assert served(built) == before and "--reject" not in said


def test_a_build_says_that_it_read_an_old_file_where_a_newer_one_was_refused(built, capsys) -> None:
    lake = built.project.lake()
    warned = ["--root", str(built.root), "build"]

    def said() -> list[str]:
        capsys.readouterr()
        assert main(warned) == 0
        return [x for x in capsys.readouterr().err.splitlines() if x.startswith("WARN shop-orders")]

    def refused(content: bytes) -> None:
        with pytest.raises(ValueError, match="."):
            land(built, content, "2026-02")

    kept_row = row("C1", day="2026-02-01")
    land(built, HEADER + kept_row, "2026-02")
    taken = sorted((lake / "landing/shop-orders").glob("*.json"))[-1]
    taken.rename(taken.with_name(f"20260101T000000.000000Z-{taken.name.partition('Z-')[2]}"))
    assert said() == []
    refused(HEADER)  # no rows
    first = sorted((lake / "landing/shop-orders").glob("*.json"))[-1]
    first.rename(first.with_name(f"20260105T000000.000000Z-{first.name.partition('Z-')[2]}"))
    (line,) = said()
    assert "shop-orders 2026-02: old since 2026-01-05" in line
    assert "read the load " in line and " of 2026-02, fetched " in line and "days ago" in line
    assert "marts.fct_daily_sales" in line and "holds no rows" in line
    kept = lake / "builds" / str(served(built)) / "old_sources.json"
    assert json.loads(kept.read_text()) == [line.removeprefix("WARN ")]
    refused(b"order_id,status\nA1,placed\n")  # a contracted column is missing
    (line,) = said()
    assert "old since 2026-01-05" in line and "holds no rows" not in line
    land(built, HEADER + kept_row + row("C2", day="2026-02-02"), "2026-02")
    assert said() == []
    assert not (lake / "builds" / str(served(built)) / "old_sources.json").exists()


FEB = {"period": "2026-02"}
NOON = datetime(2026, 2, 2, tzinfo=UTC)


@pytest.mark.parametrize(
    ("asked", "private", "says", "never"),
    [
        (
            [(FEB, True, "2026-02 holds 1 rows", None),
             (FEB | {"accept_drop": "it closed"}, True, None, "v2")],
            False,
            [],
            [],
        ),
        (
            [({"period": "2026-03"}, True, "holds no rows", None)],
            False,
            ["2026-03: refused since ", "has no file of it", "holds no rows"],
            ["old since", "of 2026-01"],
        ),
        ([(FEB, False, "example.com answered 404 for /x.csv", None)], False, [], []),
        ([(FEB, False, "interrupted: TimeUp", None)], False, [], []),
        (
            [
                (FEB, True, "holds no rows", None),
                (FEB, False, "example.com answered 404 for /x.csv", None),
            ],
            False,
            ["refused since", "holds no rows"],
            ["answered"],
        ),
        *(
            ([(FEB, False, why, None)], False, ["refused since", why], [])
            for why in (
                "Response exceeded the size limit",
                "Response exceeded the download deadline",
                "example.com sent an unexpected content encoding",
                "the page is not JSON",
                "more than max_pages (2) pages",
            )
        ),
        ([(FEB, False, None, None)], False, [], []),
        ([(FEB, True, None, None)], False, [], []),
        (
            [(FEB, True, "row of Ann Example is wrong", None)],
            True,
            ["refused by a check of the load", "landing/shop-orders/"],
            ["Ann Example"],
        ),
    ],
    ids=[
        "taken after all with --accept-drop",
        "a period without an accepted load",
        "a file that is not there yet",
        "a fetch that was cut off",
        "refused, and then not there",
        "over max_bytes",
        "too slow to come",
        "in an encoding that is not read",
        "a page that is not JSON",
        "more pages than are read",
        "never finished",
        "being checked",
        "a source that is not public",
    ],
)  # fmt: skip
def test_what_a_build_says_of_a_load_without_a_manifest(
    tmp_path, asked, private, says, never
) -> None:
    for at, (scope, fetched_all, problem, manifest) in enumerate(asked):
        doc = {"scope": scope, "fetched_all": fetched_all, "problem": problem, "manifest": manifest}
        file = tmp_path / f"landing/shop-orders/20260{at + 1}01T000000.000000Z-1.json"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(doc))
    read = SimpleNamespace(period="2026-01", dataset_version="v1", retrieved_at=NOON)
    found = old_sources.lines(
        tmp_path,
        tmp_path,
        {"shop-orders": [read]},
        set(),
        NOON,
        {"shop-orders"} if private else set(),
    )
    assert len(found) == bool(says)
    assert all(word in found[0] for word in says)
    assert not any(word in line for word in never for line in found)


def lay_out_otherwise(left) -> None:
    """As a later dbt might: the same content under another name."""
    path = left / "dbt/partial_parse.msgpack"
    record = msgpack.unpackb(path.read_bytes(), strict_map_key=False)
    record["file_index"] = record.pop("files")
    path.write_bytes(msgpack.packb(record))


def drop_the_mart(left) -> None:
    with duckdb.connect(str(left / "warehouse.duckdb")) as con:
        con.execute("drop table marts.fct_daily_sales")


@pytest.mark.parametrize(
    ("change", "status", "said"),
    [
        (lambda left: None, 1, "dbt exited with status 1"),
        (drop_the_mart, 0, "the warehouse holds no marts.fct_daily_sales, which a contract says"),
        (lambda left: (left / "dbt/partial_parse.msgpack").unlink(), 0, "could not be read"),
        (lay_out_otherwise, 0, "is not laid out as this covenant knows it .KeyError: 'files'"),
    ],
    ids=["dbt failed", "no served table", "no record of what dbt read", "another layout"],
)
def test_a_clean_record_alone_is_no_pass(again, change, status, said) -> None:
    with pytest.raises(BuildFailed, match=said) as failed:
        again(change, status)
    # No rule failed, so no file is to blame.
    assert "--reject" not in str(failed.value)


def test_a_manifest_cut_short_is_a_run_that_never_finished_unless_it_is_served(
    built, again
) -> None:
    builds = built.project.lake() / "builds"
    path = builds / served(built) / "manifest.json"
    path.parent.mkdir()
    path.write_text('{"build_id": "build-')
    with pytest.raises(ValueError, match=f"Move {path.parent} elsewhere and build again"):
        again()
    (builds / release.LATEST).unlink()
    (builds / release.SERVING_LOG).unlink()
    assert again().build_id == path.parent.name == served(built)


def test_the_folder_of_the_build_in_use_is_never_removed(built, monkeypatch) -> None:
    folder = built.project.lake() / "builds" / served(built)
    (folder / "manifest.json").unlink()
    with monkeypatch.context() as patched:
        patched.setattr(run, "_run_dbt", lambda *given: pytest.fail("nothing is to be built"))
        with pytest.raises(BuildFailed, match=f"Move {folder} elsewhere and build again"):
            run.build(built.project)
    assert (folder / "warehouse.duckdb").is_file() and served(built) == folder.name
    # What the message says to do works.
    folder.rename(built.root / "aside")
    assert run.build(built.project).build_id == served(built) == folder.name
    assert run.latest_build(built.project.lake())


def test_a_run_that_fails_never_stands_where_latest_points(built, again) -> None:
    """Once the folder in use is moved away, as a message advises, its inputs are built anew."""
    named = built.project.lake() / "builds" / served(built)

    def rule(status):
        def change(left):
            path = left / "dbt/run_results.json"
            record = json.loads(path.read_text())
            next(r for r in record["results"] if "unique_key" in r["unique_id"])["status"] = status
            path.write_text(json.dumps(record))

        return change

    with pytest.raises(BuildFailed, match=r"unique_key(.|\n)*Which files are new cannot be told"):
        again(rule("fail"))
    assert served(built) == named.name and not named.exists()
    assert again(rule("pass")).build_id == named.name
    assert [path.name for path in named.parent.glob("build-*")] == [named.name]


def test_a_lost_latest_is_put_back_before_anything_is_served(built) -> None:
    lake, first = built.project.lake(), served(built)
    (lake / "builds" / release.LATEST).unlink()
    assert build_problems(built.tables, lake)[0].endswith("--reason 'LATEST was lost'")
    with pytest.raises(BuildFailed, match=f"covenant rollback {first} --reason"):
        run.build(built.project)
    run.rollback(lake, first, "LATEST was lost")
    assert run.build(built.project).build_id == served(built) == first
    # A log on another machine names a build that was never there. A new one has nothing to be
    # compared with, unless the project keeps no build elsewhere, only the log.
    shutil.copy(lake / "builds" / release.SERVING_LOG, built.root)
    assert "whose tables are not here" in str(release.lost(built.root))
    assert release.lost(built.root, alone=True) is None


def test_dbt_starts_where_a_module_of_the_projects_has_a_name_of_pythons(shop) -> None:
    shop.write("calendar.py", "raise SystemExit('this is not the calendar dbt needs')")
    command = steps.dbt_command(shop.project, "build", "--help")
    done = subprocess.run(command, cwd=shop.root, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr


def test_dbt_reads_by_the_config_the_build_was_given(shop, monkeypatch) -> None:
    from covenant.dbt_plugin import Plugin

    shutil.copytree(shop.root / "catalog", shop.root / "nightly")
    shutil.copy(shop.root / "covenant.yaml", shop.root / "nightly.yaml")
    shop.edit("nightly.yaml", lambda d: d.update(catalog="nightly"))
    project = Project.load(shop.root, shop.root / "nightly.yaml")
    monkeypatch.setenv(
        "COVENANT_CONFIG", steps.dbt_environment(project, shop.root)["COVENANT_CONFIG"]
    )
    plugin = Plugin("covenant_raw", {"project": str(shop.root)})
    assert plugin.project.config.catalog == "nightly"


def test_the_gate_judges_a_run_of_the_files_and_contracts_as_they_are(built, capsys) -> None:
    target = built.project.lake() / "builds" / served(built) / "dbt"

    def gate() -> tuple[int, str]:
        code = main(["--root", str(built.root), "gate", "--target", str(target)])
        said = capsys.readouterr()
        return code, said.out + said.err

    assert gate()[0] == 0
    more = {"logicalTypeOptions": {"minimum": 5}}
    built.edit("contracts/orders.odcs.yaml", lambda d: columns(d)["amount"].update(more))
    code, said = gate()
    assert code == 1 and "run covenant generate, then dbt" in said
    built.sync()
    code, said = gate()
    assert code == 1 and "dbt ran on other files than these are now" in said


def test_status_names_what_the_served_build_holds_and_a_new_one_would_not(built) -> None:
    lake = built.project.lake()
    (entry,) = store.newest_per_period(lake, "shop-orders")

    def problems() -> list[str]:
        return build_problems(built.tables, lake)

    assert problems() == []
    store.decide(lake, "shop-orders", entry.dataset_version, "reject", "another shop's")
    aside = "LATEST still holds shop-orders 2026-01, set aside since: another shop's; build again"
    assert problems() == [aside]
    store.decide(lake, "shop-orders", entry.dataset_version, "restore", "it was ours")
    built.write("transform/macros/late.sql", "{# late #}")
    other = "LATEST was built from other files; build again (1: transform/macros/late.sql)"
    assert problems() == [other]
    built.edit("contracts/orders.odcs.yaml", lambda d: d.update(name="Orders, said better"))
    (contracts,) = problems()
    assert contracts.endswith("(1: contracts/orders.odcs.yaml was edited)")
    assert any("PROBLEM" in line for line in lines(built.project, date(2026, 2, 3)))
    assert main(["--root", str(built.root), "status"]) == 0
    assert main(["--root", str(built.root), "status", "--check"]) == 1


def test_a_failed_build_is_reported_while_a_new_one_would_read_the_same(built) -> None:
    lake = built.project.lake()
    manifest, _ = run.latest_build(lake)
    failed = {"build_id": "build-x", "failed_at": "2099-01-01T00:00:00+00:00", "why": ["amount"]}
    path = lake / "builds/build-x/failure.json"
    path.parent.mkdir()
    said = "the last build, build-x, failed: amount"
    inputs = {"shop-orders": [{"period": "2026-01", "dataset_version": "set-aside"}]}
    for pinned, expected in (
        ({}, [said]),  # an older failure, which says nothing of what it read
        ({"pinned": manifest.pinned}, [said]),
        ({"pinned": manifest.pinned | {"inputs": inputs}}, []),
    ):
        path.write_text(json.dumps(failed | pinned))
        assert build_problems(built.tables, lake) == expected


def test_a_private_source_hides_the_number_of_what_it_reaches_alone(built, capsys) -> None:
    """One private raw table hid the number of every rule of the project."""
    source = yaml.safe_load((built.root / "catalog/shop-orders.yaml").read_text())
    source |= {"id": "shop-secrets", "access": "private"}
    built.write("catalog/shop-secrets.yaml", yaml.safe_dump(source))
    contract = yaml.safe_load((built.root / "contracts/orders.odcs.yaml").read_text())
    contract["id"] = contract["schema"][0]["name"] = "secrets"
    contract["customProperties"][0]["value"] = "shop-secrets"
    built.write("contracts/secrets.odcs.yaml", yaml.safe_dump(contract, sort_keys=False))
    asked = {"type": "sql", "description": "Few.", "dimension": "accuracy", "severity": "error"}
    rules = [
        asked | {"name": "own", "mustBe": 0, "query": "select count(*) from {object}"},
        asked
        | {
            "name": "of_both",
            "mustBe": 0,
            "query": "select count(*) from {object} left join secrets using (order_id)",
        },
    ]
    orders = "contracts/models/int_orders.odcs.yaml"
    built.edit(orders, lambda d: d["schema"][0].update(quality=rules))
    built.sync()
    land(built, built.sample, source="shop-secrets")
    capsys.readouterr()
    assert main(["--root", str(built.root), "build"]) == 1
    said = capsys.readouterr().err
    assert re.search(r"int_orders\.own: Few\. \d+ break this", said)
    assert "int_orders.of_both: Few. Measured a number that is not shown" in said
    (record,) = (built.project.lake() / "builds").glob("*/failure.json")
    for found in (
        json.loads(record.read_text())["quality"],
        json.loads(record.with_name("quality.json").read_text()),
    ):
        held = {r["rule"]: r for r in found if r["rule"] in ("own", "of_both")}
        assert held["own"]["value"] > 0 and not held["own"]["value_hidden"]
        assert held["of_both"]["value"] is None and held["of_both"]["value_hidden"]


@pytest.mark.parametrize("hidden", ["the source", "the project"])
def test_a_value_that_is_not_shown_is_named_by_its_column_and_period(built, hidden) -> None:
    """The rule's own words alone sent the owner into the warehouse of the held build."""
    if hidden == "the source":
        built.edit("catalog/shop-orders.yaml", lambda d: d.update(access="private"))
    else:
        built.edit("covenant.yaml", lambda d: d.setdefault("build", {}).update(private=True))
    land(built, HEADER + row("B0") + row("B1", amount="n/a"), "2026-02")
    with pytest.raises(BuildFailed) as failed:
        run.build(built.project)
    assert "values_are_read: amount: 1 value(s), first in 2026-02" in str(failed.value)
    assert "n/a" not in str(failed.value)


@pytest.mark.parametrize("order", [1, -1], ids=["as sent", "turned round"])
@pytest.mark.parametrize("figure", ["last", "first"])
def test_two_columns_never_take_their_values_from_two_rows(built, capfd, figure, order) -> None:
    """Two orders of one day that changed at the same time: every check passed, and the row held
    the status of one and the amount of the other."""
    fields = {"ordered_on": "DATE!"}
    for name, kind in (("status", "VARCHAR"), ("amount", "DECIMAL(18, 2)")):
        measure = {figure: name, "by": ["updated_at"]}
        fields[name] = (kind, {"measure": measure})
    table(built, "int_ends", fields, source="stg_orders", grain=["ordered_on"])
    built.sync()
    before = served(built)
    tied = [row("A1", amount="20.00"), row("B1", status="shipped", amount="10.00")]
    land(built, HEADER + b"".join(tied[::order]), "2026-02")
    capfd.readouterr()
    with pytest.raises(BuildFailed, match=r"1 model\(s\) not built \(int_ends\)"):
        run.build(built.project)
    said = capfd.readouterr().out
    assert f"int_ends: status and amount take the {figure} row by updated_at. Rows of" in said
    assert "differ in status, amount" in said and "such as order_id." in said
    assert served(built) == before
    # Two that agree give one answer.
    land(built, HEADER + row("A1") + row("B1"), "2026-02")
    assert run.build(built.project).build_id == served(built) != before
    assert ("placed", 5) in ask(built, "select status, amount::int from intermediate.int_ends")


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
    keys = record.with_name("broken_rows.json")
    assert (str(keys) in str(failed.value)) is keys.is_file() is (said != "not kept")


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
    listed = (built.project.lake() / "builds" / manifest.build_id / "broken_rows.json").read_text()
    held = json.loads(listed)["orders.enum_status"]
    assert held["rows"] == 1 and [row["order_id"] for row in held["first"]] == ["B1"]
    assert "B1" not in manifest.model_dump_json()


# A view above a table that lists the values of a column ----------------------------


def _seen(shop, **customs) -> None:
    """int_seen: a view that takes the status of stg_orders as it is."""
    status = ("VARCHAR", {"enum": ["placed", "shipped", "cancelled"]})
    fields = {"order_id": "VARCHAR!", "updated_at": "TIMESTAMP!", "status": status}
    table(shop, "int_seen", fields, source="stg_orders", **customs)
    shop.sync()


def _line(manifest, contract: str):
    (found,) = [r for r in manifest.quality if (r.contract, r.rule) == (contract, "enum_status")]
    return found


def test_a_view_of_every_row_takes_the_line_of_the_table_below(built) -> None:
    _seen(built)
    land(built, HEADER + row("B1", status="lost"), "2026-02")
    manifest = run.build(built.project)
    seen = _line(manifest, "int_seen")
    assert (seen.status, seen.value) == ("warn", 1)
    assert seen.condition == "value = 0.0, asked of orders"
    listed = built.project.lake() / "builds" / manifest.build_id / "broken_rows.json"
    assert "int_seen.enum_status" not in json.loads(listed.read_text())


@pytest.mark.parametrize(
    ("view", "customs", "status"),
    [
        ("int_orders", None, "pass"),  # the latest row of each order, as the template has it
        ("int_seen", {"filter": "status <> 'lost'"}, "pass"),
        ("int_seen", {"filter": "order_id = 'nobody'"}, "no_data"),
    ],
)
def test_a_view_is_told_nothing_of_rows_it_does_not_hold(built, view, customs, status) -> None:
    if customs:
        _seen(built, **customs)
    lost = row("B1", day="2026-02-01", status="lost") + row("B1", day="2026-02-05")
    land(built, HEADER + lost, "2026-02")
    manifest = run.build(built.project)
    assert (_line(manifest, "orders").status, _line(manifest, view).status) == ("warn", status)


@pytest.mark.parametrize("setting", ["servable_if", "may_skip"])
def test_a_test_that_a_setting_names_stays(built, setting) -> None:
    name = "odcs__int_seen__warnings"
    asked = [name] if setting == "servable_if" else {name: "a reason that is long enough"}
    built.edit("covenant.yaml", lambda d: d.update(tests_per="table"))
    built.edit("covenant.yaml", lambda d: d["build"].update({setting: asked}))
    _seen(built)
    land(built, HEADER + row("B1"), "2026-02")
    if setting == "may_skip":
        with pytest.raises(BuildFailed, match=f"{name}, which is a contract's rule"):
            run.build(built.project)
        return
    assert run.build(built.project).servable == {name: "pass"}


@pytest.mark.parametrize("tests_per", ["rule", "table"])
@pytest.mark.parametrize(
    "setting",
    [
        {"+severity": "warn"},
        {"+error_if": "> 100", "+warn_if": "> 100"},
        {"+error_if": "> 100"},
        {"shop": {"staging": {"+where": "status <> 'lost'"}}},
        {"+limit": 0},
        {"+fail_calc": "0"},
    ],
    ids=str,
)
def test_the_dbt_project_softens_no_rule_of_a_contract(built, tests_per, setting) -> None:
    before = served(built)
    built.edit("covenant.yaml", lambda d: d.update(enum_severity="error", tests_per=tests_per))
    built.edit("transform/dbt_project.yml", lambda d: d.update(data_tests=setting))
    built.sync()
    # A value no enum lists, an order without its number and one that is there twice.
    land(built, HEADER + row("B1", status="lost") + row("", amount="2") * 2, "2026-02")
    # The severity of a table's one test is in its generated file, which nothing overrides.
    alone = tests_per == "table" and "+severity" in setting
    said = "orders.unique_key: One row per" if alone else "the dbt project changes what"
    with pytest.raises(BuildFailed, match=said):
        run.build(built.project)
    assert served(built) == before


def test_settings_under_which_a_test_judges_the_same_hold_nothing(built) -> None:
    same = {"+limit": 100, "+error_if": ">0", "+warn_if": ">= 1"}
    built.edit("transform/dbt_project.yml", lambda d: d.update(data_tests=same))
    built.sync()
    land(built, HEADER + row("B1"), "2026-02")
    before = served(built)
    assert run.build(built.project).build_id == served(built) != before


def test_a_column_may_be_named_as_its_publisher_names_it(built) -> None:
    said = ["order status", "order_status", "status / now", "état (100%)", "it's", "status.now"]

    def name_them(d):
        listed = d["schema"][0]["properties"]
        status = next(p for p in listed if p["name"] == "status")
        for name in said:
            custom = [{"property": "sourceField", "value": "status"}]
            listed.append({**status, "name": name, "customProperties": custom})

    built.edit("contracts/orders.odcs.yaml", name_them)
    built.sync()
    land(built, HEADER + row("B1", status="lost"), "2026-02")
    manifest = run.build(built.project)
    found = {r.rule: r.status for r in manifest.quality_for({"orders"})}
    assert {found[f"enum_{name}"] for name in said} == {"warn"}


NEVER_FAILS = "select 0 as failures, false as should_warn, false as should_error"


@pytest.mark.parametrize(
    "macro",
    [
        "duckdb__get_test_sql(main_sql, fail_calc, warn_if, error_if, limit)",
        "get_test_sql(main_sql, fail_calc, warn_if, error_if, limit)",
        "default__test_not_null(model, column_name)",
    ],
)
def test_a_project_puts_no_macro_in_place_of_those_dbt_tests_with(built, macro) -> None:
    before = served(built)
    says = NEVER_FAILS if "get_test_sql" in macro else "select 1 as x where false"
    text = f"{{% macro {macro} %}}{says}{{% endmacro %}}"
    built.write("transform/macros/quiet.sql", text)
    land(built, HEADER + row("", amount="2") * 2, "2026-02")
    name = macro.partition("(")[0]
    with pytest.raises(BuildFailed, match=f"macros/quiet.sql puts a macro {name} in place"):
        run.build(built.project)
    assert served(built) == before


def test_a_rule_the_warehouse_breaks_holds_whatever_dbt_said(again) -> None:
    def empty_rule(left):
        with duckdb.connect(str(left / "warehouse.duckdb")) as con:
            con.execute("insert into staging.stg_orders select * from staging.stg_orders limit 1")

    with pytest.raises(BuildFailed, match=r"dbt passed .*rows_raw_to_staging"):
        again(empty_rule)


def test_one_dbt_test_for_a_table_still_names_each_broken_rule(built) -> None:
    before = served(built)
    built.edit("covenant.yaml", lambda d: d.update(tests_per="table"))
    built.sync()
    land(built, HEADER + row("B1", status="lost"), "2026-02")
    manifest = run.build(built.project)
    found = {(r.contract, r.rule): (r.status, r.value) for r in manifest.quality}
    assert found["orders", "enum_status"] == ("warn", 1)
    assert {status for status, _ in found.values()} == {"pass", "warn"}
    # The same promises as the generic tests. dbt ran one test for the lot, and one for what only
    # warns, such as the list of a status that int_orders takes over.
    assert found["orders", "unique_key"] == found["orders", "not_null_amount"] == ("pass", 0)
    ran = json.loads(
        (run.latest_build(built.project.lake())[1].parent / "dbt/run_results.json").read_text()
    )
    assert sum(r["unique_id"].startswith("test.") for r in ran["results"]) == 5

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


def test_tables_that_were_rolled_back_stay_out_where_only_the_log_is_left(built, capsys) -> None:
    """A folder cleaned up, or a job on an empty machine that pulled the log."""
    lake, first = built.project.lake(), served(built)
    land(built, HEADER + row("B1"), "2026-02")
    bad = run.build(built.project).build_id
    run.rollback(lake, first, "February looks wrong")
    for build in (lake / "builds").glob("build-*"):
        shutil.rmtree(build)
    (lake / "builds" / release.LATEST).unlink()
    # As a commit would: the same tables, under another id.
    built.edit("covenant.yaml", lambda config: config.update(build={"shrink_limit": 0.02}))
    with pytest.raises(BuildHeld, match="nothing is served: .*back: February looks wrong") as held:
        run.build(built.project)
    assert held.value.build_id != bad and served(built) is None
    # Without the file it is another matter, and the build says what it could not see.
    february = store.newest_per_period(lake, "shop-orders")[-1].dataset_version
    aside = ["ingest", "shop-orders", "--reject", february, "--reason", "it is wrong"]
    assert main(["--root", str(built.root), *aside]) == 0
    capsys.readouterr()
    assert run.build(built.project).build_id == served(built)
    assert "No earlier build is here to compare with" in capsys.readouterr().err
    last = release.serving_log(lake / "builds")[-1]
    assert last["reason"] == "passed its tests; no earlier build is here to compare with"


MART = "contracts/models/fct_daily_sales.odcs.yaml"


def members_too(shop: Shop) -> None:
    """A second source like the first, with a mart of its own."""

    def copy(path: str, to: str, name: str, **custom: str) -> None:
        contract = yaml.safe_load((shop.root / path).read_text())
        contract["id"] = contract["schema"][0]["name"] = name
        for key in ("physicalName", "quality"):
            contract["schema"][0].pop(key, None)
        for given in contract["customProperties"]:
            given["value"] = custom.get(given["property"], given["value"])
        shop.write(to, yaml.safe_dump(contract))

    source = yaml.safe_load((shop.root / "catalog/shop-orders.yaml").read_text())
    shop.write("catalog/members.yaml", yaml.safe_dump(source | {"id": "members"}))
    models, orders = "contracts/models", "contracts/orders.odcs.yaml"
    copy(orders, "contracts/members.odcs.yaml", "members", catalogSource="members")
    of_orders = f"{models}/int_orders.odcs.yaml"
    copy(of_orders, f"{models}/int_members.odcs.yaml", "int_members", source="stg_members")
    copy(MART, f"{models}/fct_members.odcs.yaml", "fct_members", source="int_members")

    def ports(product) -> None:
        given = {"name": "members", "version": "1.0.0", "contractId": "members"}
        product["inputPorts"].append(given)
        product["outputPorts"].append(given | {"contractId": "fct_members"})

    shop.edit("products/sales.odps.yaml", ports)
    shop.sync()


def test_a_bad_table_stays_out_when_another_source_moves_on(shop) -> None:
    members_too(shop)
    lake = shop.project.lake()
    for source in ("shop-orders", "members"):
        land(shop, shop.sample, source=source)
    first = run.build(shop.project).build_id
    february = land(shop, HEADER + row("B1", amount="999999.00"), "2026-02")
    land(shop, HEADER + row("M1"), "2026-02", source="members")
    run.build(shop.project)
    run.rollback(lake, first, "February's orders are in cents")
    land(shop, HEADER + row("M2", day="2026-03-03"), "2026-03", source="members")
    # Neither build held these two tables together, and one of them is the bad one.
    with pytest.raises(BuildHeld, match="marts.fct_daily_sales holds what was rolled back"):
        run.build(shop.project)
    # The members of February were rolled back as well. Naming the bad file lets them in again.
    store.decide(lake, "shop-orders", february.dataset_version, "reject", "in cents")
    run.build(shop.project)
    assert ask(shop, "select max(sales) < 999999 from marts.fct_daily_sales") == [(True,)]
    assert ask(shop, "select count(*) from marts.fct_members where ordered_on > '2026-02-01'") == [
        (2,)
    ]


def restated(shop: Shop) -> bytes:
    """The sample with another amount in half of its rows."""
    lines = shop.sample.decode().splitlines()
    for n in range(1, len(lines), 2):
        order, day, status, amount, at = lines[n].split(",")
        lines[n] = f"{order},{day},{status},{float(amount) + 1:.2f},{at}"
    return ("\n".join(lines) + "\n").encode()


def test_other_values_need_a_contract_that_changed_how_they_are_made(built) -> None:
    mart, first = "contracts/models/fct_daily_sales.odcs.yaml", served(built)
    land(built, restated(built))

    def reworded(contract) -> None:
        contract["schema"][0]["description"] = "The same, in other words."

    # Even of the contracts the table is built from.
    for contract in (mart, "contracts/orders.odcs.yaml"):
        built.edit(contract, reworded)
    built.sync()
    with pytest.raises(BuildHeld, match=r"fct_daily_sales changed \d+ of 18 rows \(\d+"):
        run.build(built.project)
    assert served(built) == first

    def doubled(contract) -> None:
        contract["schema"][0].pop("quality")
        said = [{"property": "expression", "value": "sum(amount * 2)"}]
        columns(contract)["sales"]["customProperties"] = said

    built.edit(mart, doubled)
    built.sync()
    run.build(built.project)
    assert served(built) != first
    said = "fct_daily_sales changed 18 of 18 rows (100.0%): fct_daily_sales changed how it is made"
    lake = built.project.lake()
    assert said in release.serving_log(lake / "builds")[-1]["reason"]
    told = release.describe(run.build_diff(built.project, built.tables, lake))
    assert "  made otherwise than before: fct_daily_sales changed" in told


HAND = """-- one row a day
select cast(ordered_on as date) as ordered_on, cast(count(*) as bigint) as orders,
  cast(sum(amount) as decimal(38, 2)) as sales
from {{ ref('int_orders') }}
where status <> 'cancelled' and '{{ env_var("AS_OF") }}' <> '' and {{ var("least", 1) }} = 1
group by 1
"""


def mart_by_hand(shop: Shop, sql: str) -> Shop:
    """The mart in SQL of the project's own, still held to its contract."""

    def contract(d) -> None:
        own = ("source", "grain", "filter")
        d["customProperties"] = [p for p in d["customProperties"] if p["property"] not in own]
        for column in columns(d).values():
            column.pop("customProperties", None)

    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    return shop.write("transform/models/marts/fct_daily_sales.sql", sql).edit(MART, contract)


@pytest.mark.parametrize("settings", [False, True, "vars.yml"])
def test_what_moves_by_itself_explains_no_restated_value(shop, monkeypatch, settings) -> None:
    monkeypatch.setenv("AS_OF", "2026-12-24")
    mart_by_hand(shop, HAND).sync()
    land(shop, shop.sample)
    run.build(shop.project)
    first = served(shop)
    # The next day: other words, a comment, a version, the date, and every amount another one.
    land(shop, restated(shop))
    monkeypatch.setenv("AS_OF", "2026-12-25")
    shop.write("transform/models/marts/fct_daily_sales.sql", HAND.replace("a day", "per day"))
    shop.edit(MART, lambda c: c["schema"][0].update(description="Other words.")).sync()
    more = {"vars": {"least": 1}} if settings else {"version": "9.9.9"}
    if settings == "vars.yml":  # where dbt reads them too
        shop.write("transform/vars.yml", "vars: {least: 1}\n")
    else:
        shop.edit("transform/dbt_project.yml", lambda d: d.update(more))
    if settings:  # which a person wrote there, and which the contract's edit answers for
        run.build(shop.project)
        assert served(shop) != first
    else:
        with pytest.raises(BuildHeld, match="marts.fct_daily_sales changed"):
            run.build(shop.project)


def test_taking_the_key_out_of_a_contract_hides_no_other_value(built) -> None:
    first = served(built)
    land(built, restated(built))

    def without(contract) -> None:
        for column in columns(contract).values():
            column.pop("primaryKey", None), column.pop("primaryKeyPosition", None)

    built.edit(MART, without)
    built.sync()
    with pytest.raises(BuildHeld, match=r"fct_daily_sales changed \d+ of 18 rows"):
        run.build(built.project)
    assert served(built) == first


def test_a_rule_only_the_warehouse_breaks_the_second_time_is_not_forgotten(
    built, monkeypatch
) -> None:
    dbt = run._run_dbt

    def twice(given, directory, build_id):
        status = dbt(given, directory, build_id)
        with duckdb.connect(str(directory / "warehouse.duckdb")) as con:
            con.execute("insert into staging.stg_orders from staging.stg_orders limit 1")
        return status

    monkeypatch.setattr(run, "_run_dbt", twice)
    with pytest.raises(BuildFailed, match="then broke orders.rows_raw_to_staging"):
        run.build(built.project, rebuild=True)
    assert release.differed(built.project.lake() / "builds", served(built))


def test_a_rule_broken_only_the_second_time_is_not_forgotten(built, monkeypatch) -> None:
    dbt, runs = run._run_dbt, []

    def fails_once(given, directory, build_id):
        status = dbt(given, directory, build_id)
        path = directory / "dbt/run_results.json"
        record = json.loads(path.read_text())
        rule = next(r for r in record["results"] if "unique_key" in r["unique_id"])
        rule["status"] = "pass" if runs else "fail"
        path.write_text(json.dumps(record))
        runs.append(status)
        return status

    monkeypatch.setattr(run, "_run_dbt", fails_once)
    with pytest.raises(
        BuildFailed, match="passed once and then broke .*unique_key.*in use. To keep"
    ):
        run.build(built.project, rebuild=True)
    lake = built.project.lake()
    (said,) = build_problems(built.tables, lake)
    assert f"{served(built)} is in use, though the same inputs passed once and then broke" in said
    # The same twice settles it.
    run.build(built.project, rebuild=True)
    assert build_problems(built.tables, lake) == []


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


def test_a_mart_that_lost_days_is_held_until_the_owner_accepts_that_build(built, capsys) -> None:
    first = served(built)
    lines = built.sample.splitlines(keepends=True)
    land(built, b"".join(lines[:55]))
    with pytest.raises(BuildHeld, match="marts.fct_daily_sales lost") as held:
        run.build(built.project)
    accept = ["--root", str(built.root), "build", "--reason", "the shop withdrew those days"]
    # Anything that came in since gives another build, which may have lost something else.
    assert main([*accept, "--accept-shrink", first]) == 1
    assert "the reason was given for" in capsys.readouterr().err and served(built) == first
    assert main([*accept, "--accept-shrink", held.value.build_id]) == 0
    assert served(built) == held.value.build_id != first


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        "delete from marts.fct_daily_sales",
        "create or replace view intermediate.int_orders as from staging.stg_orders",
    ],
    ids=["a table", "a view"],
)
def test_a_warehouse_changed_after_its_build_is_not_served(built, change, rebuild) -> None:
    _, warehouse = run.latest_build(built.project.lake())
    warehouse.chmod(0o644)
    with duckdb.connect(str(warehouse)) as con:
        con.execute(change)
    with pytest.raises(BuildFailed, match="changed after it was built"):
        run.build(built.project, rebuild=rebuild)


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


# ------------------------------------- the served tables on a machine without earlier builds


def test_a_job_that_starts_empty_holds_a_build_that_lost_rows(built, elsewhere) -> None:
    lake, first = built.project.lake(), served(built)
    assert sorted(p.name for p in (lake / "builds" / first).iterdir()) == [
        "dbt",
        "manifest.json",
        "served",
        "served.duckdb",
    ]
    land(built, b"".join(built.sample.splitlines(keepends=True)[:55]))
    with pytest.raises(BuildHeld, match="marts.fct_daily_sales lost") as held:
        run.build(built.project)
    assert served(built) == first
    changes = json.loads((lake / "builds" / held.value.build_id / "diff.json").read_text())
    assert changes["tables"].keys() == {"marts.fct_daily_sales"}
    # Accepted, it is the one that the next empty machine compares with.
    run.build(built.project, accept_id=held.value.build_id, accept_shrink="they were withdrawn")
    run.keep_served(built.project, lake)
    remote.push(elsewhere, lake, KEPT, SERVED)
    third = built.root / "third"
    remote.pull(elsewhere, third, KEPT, SERVED)
    assert release.latest_id(third / "builds") == held.value.build_id
    # The first machine never saw that build, so its own does not take its place.
    with pytest.raises(AnotherLedger, match="2 line.s. that this lake lacks"):
        remote.push(elsewhere, built.root / "lake", KEPT, SERVED)


def same_files(shop: Shop) -> Path:
    """The files of the first machine in the lake of another; that lake."""
    lake = shop.project.lake()
    for folder in ("raw", "manifests", "landing"):
        shutil.copytree(shop.root / "lake" / folder, lake / folder)
    return lake


def test_the_build_in_use_is_made_whole_from_the_same_files(built, elsewhere) -> None:
    lake, first = same_files(built), served(built)
    assert main(["--root", str(built.root), "status"]) == 0
    assert run.build(built.project, rebuild=True).build_id == first == served(built)
    assert ask(built, "select count(*) > 0 from marts.fct_daily_sales") == [(True,)]
    assert (lake / "builds" / first / "served.duckdb").is_file()


@pytest.mark.parametrize("away", [True, False])
def test_a_build_made_whole_is_there_or_not_whenever_it_is_stopped(
    built, elsewhere, monkeypatch, away
) -> None:
    lake, first = same_files(built), served(built)
    here, rename, remove = lake / "builds" / first, Path.rename, shutil.rmtree

    def renames(path, target):
        if here == (path if away else target):
            raise KeyboardInterrupt
        return rename(path, target)

    def removes(path, *args, **kw):
        if here == path:
            raise KeyboardInterrupt
        return remove(path, *args, **kw)

    with monkeypatch.context() as stopped:
        stopped.setattr(Path, "rename", renames)
        stopped.setattr(shutil, "rmtree", removes)
        with pytest.raises(KeyboardInterrupt):
            run.build(built.project)
    assert here.exists() == away
    assert run.build(built.project).build_id == first == served(built)
    assert ask(built, "select count(*) > 0 from marts.fct_daily_sales") == [(True,)]


def not_taken(there, lake, said: str) -> None:
    with pytest.raises(ValueError, match=said):
        remote.pull(there, lake, KEPT, SERVED)
    assert release.latest_id(lake / "builds") is None
    assert not list((lake / "builds").glob("build-*"))


def test_a_damaged_copy_of_the_served_tables_is_not_taken(built, elsewhere, tmp_path) -> None:
    copy_there(elsewhere, tmp_path, "select * replace (orders + 1 as orders)")
    not_taken(elsewhere, tmp_path / "third", "other rows of marts.fct_daily_sales")


def test_push_keeps_the_served_tables_as_the_config_says(built, tmp_path, monkeypatch) -> None:
    api = Api()
    monkeypatch.setattr(remote, "open_store", lambda config: HuggingFace(api))
    datasets = {"shop-lake-served": {"served": True}}
    config = {"store": "huggingface", "datasets": datasets}
    built.edit("covenant.yaml", lambda d: d.update(remote=config))
    assert main(["--root", str(built.root), "push"]) == 0
    first = f"builds/{served(built)}"
    names = ("LATEST", "serving_log.jsonl", "runs.jsonl")
    parts = ("manifest.json", "dbt/manifest.json")
    day = run.read_manifest(built.project.lake(), served(built)).built_at.astimezone(UTC).date()
    assert api.repos[KEPT].keys() == {f"builds/{n}" for n in names} | {
        f"{first}/{p}" for p in parts
    } | {f"served/marts/fct_daily_sales/build_date={day}/build={served(built)}/data.parquet"}
    assert len(api.commits) == 1
    assert main(["--root", str(built.root), "push"]) == 0 and len(api.commits) == 1
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    assert main(["--root", str(built.root), "pull"]) == 0
    assert served(built) == first.removeprefix("builds/")


MORE = b"Z9,2026-01-31,paid,1.00,2026-01-31T10:00:00\n"
RECORDS, LOGS = "owner/shop-lake-records", Dataset(files=["builds/serving_log.jsonl"])


def with_a_mean(shop, sql: str = "avg(amount::double)") -> None:
    def add(contract) -> None:
        column = {"name": "mean", "physicalType": "DOUBLE", "logicalType": "number"}
        column |= {"description": "The mean order."}
        custom(column, "expression", sql)
        contract["schema"][0]["properties"].append(column)

    shop.edit(MART, add).sync()


def test_a_copy_that_lacks_a_served_table_is_not_taken(built, elsewhere, tmp_path) -> None:
    held = elsewhere.api.repos[KEPT]
    del held[next(file for file in held if "/fct_daily_sales/" in file)]
    lake = tmp_path / "third"
    not_taken(elsewhere, lake, "lacks served/marts/fct_daily_sales/build_date=.*Delete builds/")


def test_a_copy_holds_what_the_build_served_whatever_the_contracts_say_now(built, tmp_path) -> None:
    lake, there, contract = built.project.lake(), HuggingFace(Api()), built.root / MART
    kept_as = contract.read_text()
    contract.unlink()  # as on a branch that is older, or that takes the table out
    run.keep_served(built.project, lake)
    contract.write_text(kept_as)
    remote.push(there, lake, KEPT, SERVED)
    third = tmp_path / "third"
    remote.pull(there, third, KEPT, SERVED)
    first = third / "builds" / served(built)
    assert kept.held(first / "served.duckdb") == {"marts.fct_daily_sales"}


def test_the_owner_says_which_build_is_right_where_the_log_went_on(built) -> None:
    lake, first = built.project.lake(), served(built)
    there = pushed(built)
    land(built, built.sample + MORE)
    run.build(built.project)
    (lake / "builds/LATEST").write_text(first + "\n")  # put back by hand, or by an older pull
    with pytest.raises(AnotherLedger, match="which build is in use can't be told"):
        pushed(built, there)
    run.rollback(lake, first, "the later one never got out", built.tables)
    pushed(built, there)
    with pytest.raises(ValueError, match="already the build LATEST names"):
        run.rollback(lake, first, "again", built.tables)


def remote_datasets(shop: Shop, monkeypatch, **more):
    """The store behind `remote:`, with the served tables in a dataset and `more`."""
    there = HuggingFace(Api())
    monkeypatch.setattr(remote, "open_store", lambda config: there)
    datasets = {"shop-lake-served": {"served": True}, **more}
    config = {"store": "huggingface", "datasets": datasets}
    shop.edit("covenant.yaml", lambda d: d.update(remote=config))
    return there


def test_a_build_that_cannot_be_kept_keeps_no_raw_file_back(built, monkeypatch, capsys) -> None:
    orders = {"shop-lake-orders": {"sources": ["shop-orders"]}}
    there = remote_datasets(built, monkeypatch, **orders)
    # LATEST names a build whose folder is gone.
    folder = built.project.lake() / "builds" / served(built)
    folder.rename(built.root / "aside")
    for command, code in (("push", 1), ("pull", 1), ("check", 0)):
        assert main(["--root", str(built.root), command]) == code, command
    assert there.api.repos.keys() == {"owner/shop-lake-orders"}
    assert there.api.repos["owner/shop-lake-orders"]
    # Its source is no longer in the catalog.
    (built.root / "aside").rename(folder)
    path = built.root / "catalog/shop-orders.yaml"
    entry = yaml.safe_load(path.read_text())
    built.write("catalog/shop-v2.yaml", yaml.safe_dump(entry | {"id": "shop-v2"}))
    path.unlink()
    with pytest.raises(ValueError, match="was made from shop-orders, which the catalog doesn't"):
        remote._refuse_barred_build(built.project, built.project.lake())


@pytest.mark.parametrize(
    "part", ["served/marts.fct_daily_sales.parquet", "dbt/manifest.json", "manifest.json"]
)
def test_a_part_that_is_cut_short_or_another_builds_is_not_taken(
    built, elsewhere, tmp_path, part
) -> None:
    held, build_id = elsewhere.api.repos[KEPT], served(built)
    (name,) = kept.names_there(built.project.lake(), [f"builds/{build_id}/{part}"])
    other = json.dumps({"outputs": json.loads(held[f"builds/{build_id}/manifest.json"])["outputs"]})
    for n, body in enumerate((held[name][: len(held[name]) // 2], b"", other.encode())):
        held[name], lake = body, tmp_path / f"third{n}"
        not_taken(elsewhere, lake, "Delete builds/")


def test_what_was_rolled_back_stays_out_where_an_older_log_was_pulled_first(
    built, tmp_path, monkeypatch
) -> None:
    lake, there, first = built.project.lake(), HuggingFace(Api()), served(built)
    remote.push(there, lake, RECORDS, LOGS)
    land(built, built.sample + MORE)
    run.build(built.project)
    run.rollback(lake, first, "that day is wrong", built.tables)
    run.keep_served(built.project, lake)
    remote.push(there, lake, KEPT, SERVED)
    third = tmp_path / "third"
    remote.pull(there, third, RECORDS, LOGS)
    remote.pull(there, third, KEPT, SERVED)
    assert release.serving_log(third / "builds") == release.serving_log(lake / "builds")
    monkeypatch.setenv("COVENANT_LAKE", str(third))
    land(built, built.sample + MORE)
    built.edit(MART, lambda c: c["schema"][0].update(description="Other words.")).sync()
    with pytest.raises(BuildHeld, match="rolled back: that day is wrong"):
        run.build(built.project)


def test_a_refused_first_build_does_not_keep_the_served_tables_out(
    built, elsewhere, tmp_path, monkeypatch, capsys
) -> None:
    third, first = tmp_path / "third", served(built)
    monkeypatch.setenv("COVENANT_LAKE", str(third))
    land(built, built.sample + b",2026-01-31,paid,-5.00,2026-01-31T10:00:00\n")
    with pytest.raises(BuildFailed):
        run.build(built.project)
    remote.pull(elsewhere, third, KEPT, SERVED)
    assert served(built) == first
    # A lake whose own LATEST was lost keeps its builds, and says so.
    own = built.root / "lake"
    (own / "builds/LATEST").unlink()
    capsys.readouterr()
    remote.pull(elsewhere, own, KEPT, SERVED)
    assert release.latest_id(own / "builds") is None
    assert "Name the one in use: covenant rollback" in capsys.readouterr().err


def test_an_older_build_never_takes_a_newer_ones_place_there(built, elsewhere) -> None:
    lake = built.project.lake()
    land(built, built.sample + MORE)
    run.build(built.project)
    run.keep_served(built.project, lake)
    remote.push(elsewhere, lake, KEPT, SERVED)
    now, old = dict(elsewhere.api.repos[KEPT]), built.root / "lake"
    (old / "builds/serving_log.jsonl").unlink()
    with pytest.raises(AnotherLedger, match="2 line.s. that this lake lacks"):
        remote.push(elsewhere, old, KEPT, SERVED)
    remote.pull(elsewhere, old, KEPT, SERVED)  # brings no log, as LATEST stays its own
    with pytest.raises(AnotherLedger, match="2 line.s. that this lake lacks"):
        remote.push(elsewhere, old, KEPT, SERVED)
    assert elsewhere.api.repos[KEPT] == now


def test_a_mean_that_ends_in_another_digit_is_the_same_build(shop, tmp_path, monkeypatch) -> None:
    with_a_mean(shop)
    land(shop, shop.sample)
    first = run.build(shop.project)
    lake, there = shop.project.lake(), pushed(shop)
    # Whether two builds differ in a digit is chance, so here they do.
    dbt = run._run_dbt

    def another_digit(given, directory, build_id):
        status = dbt(given, directory, build_id)
        with duckdb.connect(str(directory / "warehouse.duckdb")) as con:
            con.execute("update marts.fct_daily_sales set mean = mean * (1 + 1e-15)")
        return status

    monkeypatch.setattr(run, "_run_dbt", another_digit)
    third = tmp_path / "third"
    remote.pull(there, third, KEPT, SERVED)
    monkeypatch.setenv("COVENANT_LAKE", str(third))
    for folder in ("raw", "manifests", "landing"):
        shutil.copytree(lake / folder, third / folder)
    again = run.build(shop.project)
    assert again.build_id == first.build_id == served(shop)
    assert ask(shop, "select count(*) > 0 from marts.fct_daily_sales") == [(True,)]

    # The dataset keeps the copy it has, which is what the manifest beside it says.
    def kept_there() -> dict[str, bytes]:  # all but the record of the runs, which this one is in
        return {n: b for n, b in there.api.repos[KEPT].items() if n != "builds/runs.jsonl"}

    now = kept_there()
    run.keep_served(shop.project, third)
    remote.push(there, third, KEPT, SERVED)
    assert kept_there() == now
    assert remote.pull(there, tmp_path / "fourth", KEPT, SERVED) == 6


def test_a_served_view_that_ends_in_another_digit_blocks_no_other_dataset(
    shop, monkeypatch
) -> None:
    there = HuggingFace(Api())
    monkeypatch.setattr(remote, "open_store", lambda config: there)
    datasets = {
        "shop-lake-served": {"served": True},
        "shop-lake-orders": {"sources": ["shop-orders"]},
    }

    def config(d) -> None:
        d["layers"]["marts"].update(materialized="view")
        d["sql_functions"] = ["random"]
        d["remote"] = {"store": "huggingface", "datasets": datasets}

    shop.edit("covenant.yaml", config)
    with_a_mean(shop, "avg(amount::double) + random()")
    land(shop, shop.sample)
    run.build(shop.project)
    with pytest.raises(ValueError, match="build it as a table .materialized: table"):
        list(remote.run(shop.project, shop.project.lake(), "push"))
    assert there.api.repos.keys() == {"owner/shop-lake-orders"}


def test_the_terms_asked_are_those_of_what_the_build_in_use_read(built, monkeypatch) -> None:
    there = remote_datasets(built, monkeypatch)
    entry = yaml.safe_load((built.root / "catalog/shop-orders.yaml").read_text())
    built.write("catalog/shop-v2.yaml", yaml.safe_dump(entry | {"id": "shop-v2"}))
    basis = ["https://example.com/terms: no part may be stored."]
    barred = {"read_on": "2026-01-01", "may_store": False, "basis": basis}
    built.edit("catalog/shop-orders.yaml", lambda d: d.update(terms=barred))

    def another(contract) -> None:
        (source,) = (p for p in contract["customProperties"] if p["property"] == "catalogSource")
        source["value"] = "shop-v2"

    built.edit("contracts/orders.odcs.yaml", another).sync()
    lake = built.project.lake()
    with pytest.raises(ValueError, match="shop-orders"):
        list(remote.run(built.project, lake, "push"))
    assert not there.api.repos
    # A repository that stages its own files has no inputs of a source, only the names.
    path = lake / "builds" / served(built) / "manifest.json"
    record = json.loads(path.read_text())
    assert record["sources"] == ["shop-orders"]
    path.chmod(0o644)
    path.write_text(json.dumps(record | {"inputs": {}}))
    with pytest.raises(ValueError, match="shop-orders"):
        list(remote.run(built.project, lake, "push"))


def test_a_typed_contract_that_names_its_source_is_asked_for_its_terms(shop) -> None:
    def config(d) -> None:
        d["raw"].update(read="typed", macro="pinned")
        d["remote"] = {"store": "huggingface", "datasets": {"shop-lake-served": {"served": True}}}

    barred = {"read_on": "2026-01-01", "may_store": False, "basis": ["https://example.com: no."]}
    shop.edit("covenant.yaml", config)
    shop.edit("catalog/shop-orders.yaml", lambda d: d.update(terms=barred))

    def plain(contract) -> None:
        for column in columns(contract).values():
            column.pop("customProperties", None)

    shop.edit("contracts/orders.odcs.yaml", plain)
    with pytest.raises(ValueError, match="shop-orders"):
        remote.configured(shop.project)


@pytest.mark.parametrize("then", ["gains", "loses"])
def test_a_table_that_was_rolled_back_stays_out_when_another_column_may_change(built, then) -> None:
    def expected(contract) -> None:
        custom(columns(contract)["orders"], "expectedToChange", "late orders join it")

    def not_expected(contract) -> None:
        own = columns(contract)["orders"]
        own["customProperties"] = [
            p for p in own["customProperties"] if p["property"] != "expectedToChange"
        ]

    if then == "loses":
        built.edit(MART, expected).sync()
        run.build(built.project)
    good = served(built)
    land(built, HEADER + row("Z1", amount="99999.00"), "2026-02")
    run.build(built.project)
    run.rollback(built.project.lake(), good, "the 99999 sale is an error", built.tables)
    built.edit(MART, expected if then == "gains" else not_expected).sync()
    with pytest.raises(BuildHeld, match="rolled back: the 99999 sale is an error"):
        run.build(built.project)


def test_a_served_view_counts_where_only_the_served_tables_are(shop, tmp_path, monkeypatch) -> None:
    shop.edit("covenant.yaml", lambda d: d["layers"]["marts"].update(materialized="view")).sync()
    land(shop, shop.sample)
    run.build(shop.project)
    there = pushed(shop)
    third = tmp_path / "third"
    remote.pull(there, third, KEPT, SERVED)
    monkeypatch.setenv("COVENANT_LAKE", str(third))
    land(shop, shop.sample)
    land(shop, HEADER + row("Z1"), "2026-02")
    first = served(shop)
    run.build(shop.project)  # a day more: nothing was lost
    assert served(shop) != first
    land(shop, b"".join(shop.sample.splitlines(keepends=True)[:55]))
    with pytest.raises(BuildHeld, match="lost"):
        run.build(shop.project)


# ------------------------------------------------------ a column that changes with every build


def test_a_column_that_is_expected_to_change_is_not_counted(built) -> None:

    def listed(sql: str, **more: str):
        def change(contract) -> None:
            column = {"name": "weeks", "physicalType": "BIGINT", "logicalType": "integer"}
            column["description"] = "How many weeks the day was listed."
            for key, value in {"expression": sql, **more}.items():
                custom(column, key, value)
            kept = [c for c in contract["schema"][0]["properties"] if c["name"] != "weeks"]
            contract["schema"][0]["properties"] = [*kept, column]

        return change

    why = {"expectedToChange": "one more each week"}
    built.edit(MART, listed("count(*)", **why)).sync()
    run.build(built.project)
    lake, digests = built.project.lake(), []
    for sql in ("count(*) + 1", "count(*) + 2"):
        built.edit(MART, listed(sql, **why)).sync()
        changes = json.dumps(run.build(built.project).outputs["tables"]["marts.fct_daily_sales"])
        digests.append(json.loads(changes))
    assert digests[0]["sha256"] != digests[1]["sha256"]
    assert digests[0]["steady_sha256"] == digests[1]["steady_sha256"]
    changes = run.build_diff(built.project, built.tables, lake)
    table = changes["tables"]["marts.fct_daily_sales"]
    assert table["expected"] == ["weeks"] and table["past"]["changed"] == 0 and not table["same"]
    said = "\n".join(release.describe(changes))
    assert "not counted, as its contract expects it: weeks" in said


def test_a_model_writes_into_its_rows_which_build_made_them(shop) -> None:
    def with_a_build(contract) -> None:
        column = {"name": "build_id", "physicalType": "VARCHAR", "logicalType": "string"}
        column |= {"required": True, "description": "The build these rows are from."}
        custom(column, "expectedToChange", "each build writes its own id")
        contract["schema"][0]["properties"].append(column)

    own = 'sales,\n  \'{{ env_var("COVENANT_BUILD_ID", "") }}\' as build_id'
    sql = HAND.replace(" as sales", f" as {own}").replace('env_var("AS_OF")', '"x"')
    mart_by_hand(shop, sql).edit(MART, with_a_build).sync()
    land(shop, shop.sample)
    made = []
    # The second build has the same rows from other inputs: every one bears another id.
    for words in ("One row a day.", "One row for each day."):
        shop.edit(MART, lambda d, said=words: d["schema"][0].update(description=said)).sync()
        made.append(run.build(shop.project, rebuild=True).build_id)
        held = ask(shop, "select distinct build_id from marts.fct_daily_sales")
        assert held == [(made[-1],)] and served(shop) == made[-1]
    assert made[0] != made[1]
    table = run.build_diff(shop.project, shop.tables, shop.project.lake())["tables"][
        "marts.fct_daily_sales"
    ]
    assert table["expected"] == ["build_id"] and table["past"]["changed"] == 0
    assert "by" not in table


SOFT = {"severity": "warning", "reason": "a benchmark: nothing fails a build on it"}


def in_python(shop: Shop, sql: str) -> None:
    """Write the mart as a model in Python that gives these rows."""
    text = f"""
def model(dbt, session):
    dbt.config(materialized="table")
    orders = dbt.ref("int_orders")
    return session.sql("{sql}")
"""
    shop.write("transform/models/marts/mart_orders.py", text)


KINDS = {
    "order_id": "VARCHAR",
    "ordered_on": "DATE",
    "status": "VARCHAR",
    "amount": "DECIMAL(18,2)",
}


@pytest.fixture(params=["rule", "table"])
def by_hand(shop, request) -> Shop:
    """A mart in Python: its key may lack the status, and two promises of its contract only warn."""

    def contract(d) -> None:
        d.update(id="mart_orders", customProperties=[{"property": "layer", "value": "marts"}])
        d["schema"][0]["name"] = "mart_orders"
        found = columns(d)
        found["status"].update(primaryKey=True, primaryKeyPosition=2, required=False)
        custom(found["status"], "keyMayBeEmpty", "the shop files some before it knows")
        found["ordered_on"].update(unique=True)
        custom(found["ordered_on"], "promises", {"unique": SOFT, "required": SOFT})
        # A model by hand takes nothing over, so its contract says it all.
        for name, kind in KINDS.items():
            found[name].setdefault("physicalType", kind)
            found[name].setdefault("description", f"The order's {name}.")

    d = yaml.safe_load((shop.root / "contracts/models/int_orders.odcs.yaml").read_text())
    contract(d)
    shop.write("contracts/models/mart_orders.odcs.yaml", yaml.safe_dump(d))
    port = {"name": "orders", "version": "1.0.0", "contractId": "mart_orders"}
    shop.edit("products/sales.odps.yaml", lambda p: p["outputPorts"].append(port))
    settings = {"handwritten": "allow", "tests_per": request.param}
    shop.edit("covenant.yaml", lambda c: c.update(settings))
    shop.edit("covenant.yaml", lambda c: c["layers"]["marts"].update(constraints=True))
    in_python(shop, "select status, ordered_on, order_id, amount from orders")
    shop.sync()
    land(shop, shop.sample)
    return shop


def test_a_model_in_python_is_held_to_its_contracts_columns(by_hand) -> None:
    said = {r.rule: (r.status, r.severity) for r in run.build(by_hand.project).quality}
    assert said["columns_and_types"] == ("pass", "error")
    assert said["not_null_ordered_on"] == ("pass", "warning")
    assert said["unique_ordered_on"] == ("warn", "warning")  # served all the same
    in_python(by_hand, "select status, ordered_on, order_id, amount::double as amount from orders")
    with pytest.raises(BuildFailed, match=r"amount is DOUBLE in the model, not DECIMAL\(18,2\)"):
        run.build(by_hand.project)


def test_a_key_part_that_may_be_empty_is_compared_as_a_value(by_hand) -> None:
    twice = (
        "select distinct on (order_id) * replace ({} as status) from orders union all from orders"
    )
    in_python(by_hand, twice.format("null"))
    run.build(by_hand.project)
    in_python(by_hand, f"{twice.format('null')} union all {twice.format('null')}")
    with pytest.raises(BuildFailed, match="Only status may be empty, which counts as a value"):
        run.build(by_hand.project)


def test_a_required_column_can_be_a_constraint_too(shop) -> None:
    shop.edit("covenant.yaml", lambda c: c["raw"].update(constraints=True)).sync()
    land(shop, shop.sample)
    run.build(shop.project)
    # A constraint stops the model itself; a test would let it be made, and judge it afterwards.
    land(shop, HEADER + row("", amount="2"), "2026-02")
    with pytest.raises(BuildFailed, match=r"model\(s\) not built \(stg_orders\)"):
        run.build(shop.project)


@pytest.mark.parametrize(("kind", "limit"), [("FLOAT", 1e20), ("HUGEINT", 10**20)])
def test_a_build_takes_a_limit_past_64_bits(shop, kind, limit) -> None:
    """dbt can't write its manifest with a whole number as long as these."""
    logical = "number" if kind == "FLOAT" else "integer"

    def bound(contract) -> None:
        columns(contract)["amount"].update(
            physicalType=kind, logicalType=logical, logicalTypeOptions={"maximum": limit}
        )

    for name in ("contracts/models/int_orders.odcs.yaml", "products/sales.odps.yaml"):
        (shop.root / name).unlink()
    (shop.root / "contracts/models/fct_daily_sales.odcs.yaml").unlink()
    shop.edit("contracts/orders.odcs.yaml", bound)
    shop.edit("covenant.yaml", lambda doc: doc.update(tests_per="rule")).sync()
    land(shop, HEADER + row("Z1", amount="5"))
    run.build(shop.project)


@pytest.mark.parametrize("asked", ["enum", "multipleOf"])
def test_what_a_double_would_take_for_right_is_never_served(shop, asked) -> None:
    """Both were published: a cent too much, and 999999999999998 as a multiple of 3."""
    for name in ("models/int_orders.odcs.yaml", "models/fct_daily_sales.odcs.yaml"):
        (shop.root / "contracts" / name).unlink()
    (shop.root / "products/sales.odps.yaml").unlink()

    def limited(contract) -> None:
        amount = columns(contract)["amount"]
        amount.update(physicalType="DECIMAL(19,2)", logicalType="number", enum=[{"value": 1e16}])
        if asked == "multipleOf":
            del amount["enum"]
            each = {"logicalType": "integer", "logicalTypeOptions": {"multipleOf": 3}}
            del amount["logicalTypeOptions"]
            amount.update(physicalType="JSON", logicalType="object")
            amount["properties"] = [{"name": "n", **each}]

    shop.edit("covenant.yaml", lambda doc: doc.update(enum_severity="error"))
    shop.edit("contracts/orders.odcs.yaml", limited)
    if asked == "multipleOf":
        with pytest.raises(ContractError, match=r"amount\.n: .*multipleOf 3 is asked of whole"):
            shop.sync()
        return
    shop.sync()
    land(shop, HEADER + row("Z1", amount="10000000000000000.00"))
    run.build(shop.project)
    before = served(shop)
    land(shop, HEADER + row("Z2", amount="10000000000000000.01"), "2026-02")
    with pytest.raises(BuildFailed, match="orders.enum_amount: .* 1 breaks this"):
        run.build(shop.project)
    assert before is not None and served(shop) == before
