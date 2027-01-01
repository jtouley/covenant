"""The release gate, the serving log and rollback, the diff between builds and the shrink guard.

From QuantFlux's test_release.py. Everything here is synthetic: dbt run records, tiny DuckDB files
and build folders made by hand. test_build.py runs the same with real dbt.
"""

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml
from conftest import Shop, columns

from covenant import files
from covenant.build import lineage, release, rows, run
from covenant.build.manifest import output_digest, sha256_file
from covenant.build.release import judge, serve, serving_log
from covenant.build.run import (
    BuildFailed,
    BuildHeld,
    BuildManifest,
    latest_build,
    one_at_a_time,
    read_manifest,
    rollback,
)
from covenant.contracts import Table, tables_in

BUILD = "build-" + "a" * 64
OLD = "20261101T000000Z-000000000001"
NEW = "20261102T000000Z-000000000002"
NEXT = "20261103T000000Z-000000000003"
LAST = "20261104T000000Z-000000000004"
MART = "marts.fct_daily_sales"
SERVED: release.Allowed = {MART: {}}


def target(
    tmp_path: Path,
    results: list[tuple[str, str]],
    *,
    declared: tuple[str, ...] = (),
    invocation: str = "inv-1",
    manifest_invocation: str | None = None,
    build_id: str = BUILD,
    args: dict[str, Any] | None = None,
    disabled: tuple[str, ...] = (),
) -> Path:
    """A dbt target folder: (unique_id, status) per result, as dbt writes them.
    `declared` adds manifest nodes the run has no result for, `disabled` tests of
    stg_a that are turned off, and `args` the flags dbt ran with."""
    folder = tmp_path / f"target-{invocation}-{manifest_invocation}"
    folder.mkdir()
    run = {
        "metadata": {
            "invocation_id": invocation,
            "env": {"COVENANT_BUILD_ID": build_id},
        },
        "args": args or {},
        "results": [
            {
                "unique_id": uid,
                "status": status,
                "message": "boom" if status == "error" else None,
            }
            for uid, status in results
        ],
    }
    nodes = {
        uid: {"name": uid.split(".")[2], "resource_type": uid.split(".")[0]}
        for uid in [*(uid for uid, _ in results), *declared]
    }
    meta = {"invocation_id": manifest_invocation or invocation, "project_name": "shop"}
    off = {
        uid: [{"name": uid.split(".")[2], "attached_node": "model.shop.stg_a"}] for uid in disabled
    }
    document = {"metadata": meta, "nodes": nodes, "disabled": off}
    (folder / "run_results.json").write_text(json.dumps(run))
    (folder / "manifest.json").write_text(json.dumps(document))
    return folder


GOOD = [
    ("model.shop.stg_a", "success"),
    ("test.shop.odcs__a__codes.1", "pass"),
    ("test.shop.odcs__a__fill.2", "warn"),
]
EXPECTED = {"odcs__a__codes": "error", "odcs__a__fill": "warn"}


def warehouse(path: Path, count: int, extra_column: bool = False, mart: str = "TABLE") -> Path:
    """A tiny warehouse: the shop's mart with `count` days, and one staging table."""
    path.parent.mkdir(parents=True, exist_ok=True)
    extra = ", 'x' AS note" if extra_column else ""
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE SCHEMA marts")
        con.execute("CREATE SCHEMA staging")
        con.execute(
            f"CREATE {mart} {MART} AS SELECT DATE '2020-01-01' + i::INT AS ordered_on, "
            f"1 AS orders, 2.5 AS sales{extra} FROM range({count}) t(i)"
        )
        con.execute("CREATE TABLE staging.stg_toy AS SELECT 1 AS id")
    return path


def old_build(
    lake: Path, build_id: str, count: int, *, digest: bool = False, **kw: Any
) -> BuildManifest:
    """A build folder as builds before the pinned id wrote them: a manifest and a
    warehouse. With `digest`, the manifest also records its output digest."""
    directory = lake / "builds" / build_id
    db = warehouse(directory / "warehouse.duckdb", count, **kw)
    manifest = BuildManifest(
        build_id=build_id,
        built_at=datetime(2026, 11, 1, tzinfo=UTC),
        contracts={"fct_daily_sales": "1.0.0"},
        inputs={},
        warehouse_sha256=sha256_file(db),
        outputs=output_digest(db, build_id=build_id) if digest else None,
    )
    (directory / "manifest.json").write_text(manifest.model_dump_json(indent=2))
    return manifest


def promote(shop: Shop, manifest: BuildManifest, accept_shrink: str | None = None) -> None:
    run._promote(shop.project, shop.tables, shop.project.lake(), manifest, accept_shrink)


def diff(shop: Shop, *ids: str) -> dict[str, Any]:
    return run.build_diff(shop.project, shop.tables, shop.project.lake(), *ids)


# The gate ----------------------------------------------------------------------


def test_a_clean_build_passes_and_a_warning_is_recorded(tmp_path: Path) -> None:
    verdict = judge(target(tmp_path, GOOD), EXPECTED, BUILD)
    assert verdict.passed and verdict.reason() == ""
    assert (verdict.models_built, verdict.tests_passed) == (1, 1)
    assert [w["node"] for w in verdict.warnings] == ["odcs__a__fill"]
    assert verdict.record()["status"] == "pass"


@pytest.mark.parametrize(
    ("result", "sorted_to", "reason"),
    [
        (("model.shop.stg_b", "error"), "model_errors", "not built"),
        (("model.shop.stg_b", "skipped"), "skipped", "skipped after a failure"),
        (("test.shop.t.3", "error"), "rule_errors", "could not run"),
        (("test.shop.t.3", "skipped"), "skipped", "skipped after a failure"),
        (("test.shop.t.3", "runtime error"), "rule_errors", "could not run"),
        (("test.shop.t.3", "fail"), "rule_failures", "rule(s) failed"),
        # a resource type the gate does not know fails closed
        (("mystery.shop.x", "error"), "model_errors", "not built"),
    ],
)
def test_each_failure_is_sorted_under_its_own_label(
    tmp_path: Path, result: tuple[str, str], sorted_to: str, reason: str
) -> None:
    verdict = judge(target(tmp_path, [*GOOD, result]), EXPECTED, BUILD)
    assert not verdict.passed
    assert [i["node"] for i in getattr(verdict, sorted_to)] == [result[0].split(".")[2]]
    labels = {"model_errors", "rule_errors", "rule_failures", "skipped"}
    others = labels - {sorted_to}
    assert all(not getattr(verdict, name) for name in others)
    assert reason in verdict.reason() and verdict.record()["status"] == "hold"


def test_every_test_the_project_declares_must_have_a_result(tmp_path: Path) -> None:
    """A test that never ran (left out, or stopped before it) is never a pass."""
    declared = ("test.shop.stg_a_has_rows.9", "model.shop.fct_b")
    verdict = judge(target(tmp_path, GOOD, declared=declared), EXPECTED, BUILD)
    assert [i["node"] for i in verdict.rule_errors] == ["stg_a_has_rows"]
    assert [i["node"] for i in verdict.model_errors] == ["fct_b"]
    assert "could not run (stg_a_has_rows)" in verdict.reason()


def test_an_ephemeral_model_has_no_result_and_is_missed_only_where_a_contract_promises_it(
    tmp_path: Path,
) -> None:
    folder = target(tmp_path, GOOD, declared=("model.shop.passing",))
    document = json.loads((folder / "manifest.json").read_text())
    document["nodes"]["model.shop.passing"]["config"] = {"materialized": "ephemeral"}
    (folder / "manifest.json").write_text(json.dumps(document))
    assert judge(folder, EXPECTED, BUILD).passed
    verdict = judge(folder, EXPECTED, BUILD, models=["passing"])
    assert [i["node"] for i in verdict.model_errors] == ["passing"]


def test_a_contract_rule_with_no_test_in_the_project_holds(tmp_path: Path) -> None:
    """A renamed or dropped test: dbt is content, the contracts are not."""
    expected = {**EXPECTED, "odcs__a__renamed_away": "error"}
    verdict = judge(target(tmp_path, GOOD), expected, BUILD)
    assert [i["node"] for i in verdict.rule_errors] == ["odcs__a__renamed_away"]
    assert not verdict.passed


@pytest.mark.parametrize(
    ("made", "said"),
    [
        ({"args": {"empty": True}}, "dbt ran with --empty, so its tests judged no rows"),
        ({"args": {"sample": "3 days"}}, "dbt ran with --sample"),
        ({"disabled": ("test.shop.stg_a_day_is_known.4",)}, "could not run (stg_a_day_is_known)"),
    ],
)
def test_a_run_whose_tests_judged_nothing_is_held(
    tmp_path: Path, made: dict[str, Any], said: str
) -> None:
    verdict = judge(target(tmp_path, GOOD, **made), EXPECTED, BUILD, models=["stg_a"])
    assert not verdict.passed and said in verdict.reason()


def test_a_run_of_another_project_or_without_a_contracts_model_is_held(tmp_path: Path) -> None:
    ran = target(tmp_path, GOOD)
    assert judge(ran, EXPECTED, models=["stg_a"], project="shop").passed
    assert "dbt ran the project shop, not till" in judge(ran, EXPECTED, project="till").reason()
    missing = judge(ran, EXPECTED, models=["stg_a", "fct_a"])
    assert [i["node"] for i in missing.model_errors] == ["fct_a"]


def test_results_are_matched_by_name_never_by_position(tmp_path: Path) -> None:
    turned = judge(target(tmp_path, GOOD[::-1]), EXPECTED, BUILD)
    assert turned.passed and turned.tests_passed == 1


def test_an_empty_unreadable_or_foreign_run_is_held(tmp_path: Path) -> None:
    empty = judge(target(tmp_path, []), set(), BUILD)
    assert "lists nothing built or tested" in empty.reason()
    assert "could not be read" in judge(tmp_path / "none", EXPECTED, BUILD).reason()
    mixed = target(tmp_path, GOOD, invocation="inv-2", manifest_invocation="inv-3")
    assert "different runs" in judge(mixed, EXPECTED, BUILD).reason()
    other = target(tmp_path, GOOD, invocation="inv-4", build_id="build-" + "b" * 64)
    assert "does not name this build" in judge(other, EXPECTED, BUILD).reason()
    (mixed / "run_results.json").write_text("[1, 2")
    assert not judge(mixed, EXPECTED, BUILD).passed


# The serving log and rollback --------------------------------------------------


def test_latest_moves_only_with_a_log_entry_and_the_log_only_grows(
    tmp_path: Path,
) -> None:
    builds = tmp_path / "builds"
    old_build(tmp_path, OLD, 100)
    old_build(tmp_path, NEW, 100)
    assert release.latest_id(builds) is None and serving_log(builds) == []
    serve(builds, OLD, reason="the first build that passed")
    first = (builds / release.SERVING_LOG).read_text()
    serve(builds, NEW, reason="passed its tests")
    assert (builds / release.SERVING_LOG).read_text().startswith(first)
    assert release.latest_id(builds) == NEW
    one, two = serving_log(builds)
    assert (one["action"], one["from"], one["to"]) == ("serve", None, OLD)
    assert (two["from"], two["to"], two["reason"]) == (OLD, NEW, "passed its tests")
    assert two["who"] and two["at"].endswith("+00:00") and two["build_id"] == NEW
    assert release.replaced_by(builds, NEW) == OLD
    for refused in (
        lambda: serve(builds, OLD, reason=" "),  # no reason
        lambda: serve(builds, OLD, action="quietly", reason="x"),
        lambda: serve(builds, "20260101T000000Z-00000000000f", reason="x"),
    ):
        with pytest.raises(ValueError):
            refused()
    assert release.latest_id(builds) == NEW and len(serving_log(builds)) == 2


def test_an_account_with_no_name_serves_a_build_that_others_can_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def nameless() -> str:
        raise OSError("No username set in the environment")

    monkeypatch.setattr(files.getpass, "getuser", nameless)
    monkeypatch.delenv("GITHUB_ACTOR", raising=False)
    old_build(tmp_path, OLD, 3)
    builds = tmp_path / "builds"
    before = os.umask(0o022)
    try:
        serve(builds, OLD, reason="the first build that passed")
    finally:
        os.umask(before)
    assert serving_log(builds)[0]["who"] == f"uid {os.getuid()}"
    assert (builds / release.LATEST).stat().st_mode & 0o777 == 0o644


def test_a_log_line_cut_short_is_named_and_spoils_no_later_one(tmp_path: Path) -> None:
    log = tmp_path / release.SERVING_LOG
    log.write_text('{"build_id": "a"}\n{"build_id": "b')
    files.append_record(log, {"build_id": "c"})
    with pytest.raises(ValueError, match=r"serving_log.jsonl, line 2 is not a whole record"):
        serving_log(tmp_path)
    first, _, last = log.read_text().splitlines(keepends=True)
    log.write_text(first + last)
    assert [entry["build_id"] for entry in serving_log(tmp_path)] == ["a", "c"]


def test_builds_from_before_the_pinned_id_are_still_read(tmp_path: Path) -> None:
    manifest = old_build(tmp_path, OLD, 3)
    serve(tmp_path / "builds", OLD, reason="the first build that passed")
    found = latest_build(tmp_path)
    assert found is not None and found[0] == manifest
    assert found[0].pinned is None and found[0].outputs is None
    assert found[1] == tmp_path / "builds" / OLD / "warehouse.duckdb"


def test_a_manifest_that_is_not_its_ids_pin_is_refused(tmp_path: Path) -> None:
    manifest = old_build(tmp_path, OLD, 3)
    forged = tmp_path / "builds" / ("build-" + "c" * 64) / "manifest.json"
    forged.parent.mkdir()
    for pinned in (None, {"inputs": {}}):
        copy = manifest.model_copy(update={"build_id": forged.parent.name, "pinned": pinned})
        forged.write_text(copy.model_dump_json())
        with pytest.raises(ValueError, match="not the hash"):
            read_manifest(tmp_path, forged.parent.name)
    with pytest.raises(ValueError, match="not a build id"):
        read_manifest(tmp_path, "../../etc")


def test_rollback_serves_an_earlier_build_that_passed(tmp_path: Path) -> None:
    builds = tmp_path / "builds"
    old_build(tmp_path, OLD, 100)
    old_build(tmp_path, NEW, 100)
    serve(builds, OLD, reason="the first build that passed")
    serve(builds, NEW, reason="passed its tests")
    rollback(tmp_path, OLD, "the new bars look wrong")
    assert release.latest_id(builds) == OLD
    last = serving_log(builds)[-1]
    assert (last["action"], last["from"], last["to"]) == ("rollback", NEW, OLD)
    assert last["reason"] == "the new bars look wrong"
    with pytest.raises(ValueError, match="already"):
        rollback(tmp_path, OLD, "again")
    # a build that failed has no manifest, so it is never served
    failed = builds / "20261103T000000Z-000000000003"
    failed.mkdir()
    (failed / "failure.json").write_text("{}")
    with pytest.raises(ValueError, match="passed its tests"):
        rollback(tmp_path, failed.name, "try it anyway")
    # nor is a build whose warehouse changed after it was built
    warehouse = builds / NEW / "warehouse.duckdb"
    warehouse.write_bytes(warehouse.read_bytes() + b"\0")
    with pytest.raises(ValueError, match="differs"):
        rollback(tmp_path, NEW, "back again")
    assert release.latest_id(builds) == OLD and len(serving_log(builds)) == 3


# The diff and the shrink guard -------------------------------------------------


def test_the_diff_names_contracts_inputs_rows_and_columns(shop: Shop) -> None:
    lake = shop.project.lake()
    old_build(lake, OLD, 100)
    old_build(lake, NEW, 120, extra_column=True, digest=True)
    with pytest.raises(ValueError, match="need two builds"):
        diff(shop)
    changes = diff(shop, OLD, NEW)
    mart = changes["tables"]["marts.fct_daily_sales"]
    assert mart["rows"] == {"old": 100, "new": 120} and not mart["same"]
    assert mart["columns"] == {"added": ["note"], "removed": [], "retyped": []}
    assert changes["tables"]["staging.stg_toy"]["same"]
    assert changes["contracts"] == {"added": {}, "removed": {}, "changed": {}}
    lines = release.describe(changes)
    assert "marts.fct_daily_sales: rows 100 -> 120, content differs, columns: 1 added" in lines
    assert "staging.stg_toy: rows 1 -> 1, same content" in lines


def test_the_diff_compares_pinned_contracts_and_inputs() -> None:
    def side(build_id: str, version: str, sha: str | None, files: list) -> dict:
        contracts = {
            "kept": {"version": "1.0.0", "sha256": "k"},
            "edited": {"version": version, "sha256": sha},
            build_id: {"version": "1.0.0", "sha256": None},
        }
        entries = [{"period": p, "raw_sha256": h} for p, h in files]
        return {
            "build_id": build_id,
            "contracts": contracts,
            "inputs": {"prices": entries, "same": [{"period": "p", "raw_sha256": "s"}]},
            "tables": {},
        }

    old = side("a", "1.0.0", "x", [("d1", "1"), ("d2", "2"), ("d3", "3")])
    new = side("b", "1.1.0", "y", [("d2", "2"), ("d3", "changed"), ("d4", "4")])
    changes = release.diff(old, new)
    assert changes["contracts"] == {
        "added": {"b": "1.0.0"},
        "removed": {"a": "1.0.0"},
        "changed": {"edited": {"old": "1.0.0", "new": "1.1.0"}},
    }
    counts = {"old": 3, "new": 3, "added": 1, "removed": 1, "changed": 1}
    assert changes["inputs"] == {"prices": counts}
    # the same version with other bytes is a change; an unknown hash is not
    unbumped = release.diff(old, side("b", "1.0.0", "y", []))
    assert "edited" in unbumped["contracts"]["changed"]
    unknown = release.diff(old, side("b", "1.0.0", None, []))
    assert "edited" not in unknown["contracts"]["changed"]


@pytest.mark.parametrize(("rows", "held"), [(1000, False), (990, False), (989, True), (0, True)])
def test_a_mart_that_loses_over_one_percent_of_its_rows_is_a_shrink(rows: int, held: bool) -> None:
    table = {"rows": {"old": 1000, "new": rows}}
    changes = {
        "contracts": {"removed": {}},
        "tables": {"marts.fct_daily_sales": table, "staging.stg_toy": table},
    }
    found = release.shrunk(changes, 0.01, SERVED)
    assert bool(found) == held
    if held:  # only the mart is named, with what it lost
        assert found == [
            f"marts.fct_daily_sales lost {1000 - rows:,} of 1,000 rows ({(1000 - rows) / 1000:.1%})"
        ]


def test_a_missing_mart_is_a_shrink_unless_its_contract_was_removed() -> None:
    gone = {"rows": {"old": 5, "new": None}, "missing_from": "new", "same": False}
    changes = {"contracts": {"removed": {}}, "tables": {MART: gone}}
    assert release.shrunk(changes, 0.01, SERVED) == [f"{MART} lost 5 of 5 rows (100.0%)"]
    # Its contract gone, it is no longer among the served tables.
    assert release.shrunk(changes, 0.01, {}) == []


def test_a_shrunk_build_is_held_until_the_owner_accepts_it(shop: Shop) -> None:
    lake = shop.project.lake()
    builds = lake / "builds"
    first = old_build(lake, OLD, 1000)
    shrunk = old_build(lake, NEW, 900)
    promote(shop, first)  # a first build has nothing to compare with
    assert release.latest_id(builds) == OLD
    with pytest.raises(BuildHeld, match="lost 100 of 1,000 rows") as held:
        promote(shop, shrunk)
    assert held.value.build_id == NEW
    assert f"covenant build --accept-shrink {NEW} --reason WHY" in str(held.value)
    assert release.latest_id(builds) == OLD
    entry = serving_log(builds)[-1]
    assert (entry["action"], entry["from"], entry["to"]) == ("hold", OLD, OLD)
    assert entry["build_id"] == NEW and "lost 100" in entry["reason"]
    written = json.loads((builds / NEW / "diff.json").read_text())
    assert written["tables"]["marts.fct_daily_sales"]["rows"] == {"old": 1000, "new": 900}
    promote(shop, shrunk, "ten delisted symbols were dropped upstream")
    assert release.latest_id(builds) == NEW
    entry = serving_log(builds)[-1]
    assert (entry["action"], entry["from"], entry["to"]) == ("accept_shrink", OLD, NEW)
    assert entry["reason"].startswith("ten delisted symbols were dropped upstream [")
    assert "lost 100 of 1,000 rows" in entry["reason"]
    assert diff(shop) == written  # LATEST against the build it replaced


def test_a_build_is_held_when_the_one_to_compare_it_with_is_gone(shop: Shop) -> None:
    lake = shop.project.lake()
    promote(shop, old_build(lake, OLD, 100))
    shutil.rmtree(lake / "builds" / OLD)
    newer = old_build(lake, NEW, 10)
    with pytest.raises(BuildHeld, match=f"{OLD}, which is gone.* covenant rollback {NEW} "):
        promote(shop, newer)
    rollback(lake, NEW, "nothing to compare it with")
    assert release.latest_id(lake / "builds") == NEW


def test_a_build_that_grew_is_served_and_serving_it_again_logs_nothing(shop: Shop) -> None:
    lake = shop.project.lake()
    builds = lake / "builds"
    promote(shop, old_build(lake, OLD, 1000))
    grown = old_build(lake, NEW, 1010)
    promote(shop, grown)
    promote(shop, grown)
    assert release.latest_id(builds) == NEW
    assert [e["action"] for e in serving_log(builds)] == ["serve", "serve"]


def test_a_build_that_was_rolled_back_is_not_served_again(shop: Shop) -> None:
    lake = shop.project.lake()
    builds = lake / "builds"
    promote(shop, old_build(lake, OLD, 100))
    newer = old_build(lake, NEW, 100)
    promote(shop, newer)
    rollback(lake, OLD, "the new bars look wrong")
    # The same inputs give the same build, so the next run would undo the rollback.
    with pytest.raises(BuildHeld, match="rolled back: the new bars look wrong"):
        promote(shop, newer)
    assert release.latest_id(builds) == OLD
    rollback(lake, NEW, "they were right")
    promote(shop, newer)
    assert release.latest_id(builds) == NEW


def test_another_build_with_the_tables_of_one_rolled_back_is_held_too(shop: Shop) -> None:
    """A commit gives the same tables a new id."""
    lake = shop.project.lake()
    promote(shop, old_build(lake, OLD, 100, digest=True))
    promote(shop, old_build(lake, NEW, 110, digest=True))
    rollback(lake, OLD, "February is in cents")
    again = old_build(lake, NEXT, 110)  # no digest recorded, as in the oldest builds
    with pytest.raises(BuildHeld, match=f"covenant rollback {NEXT} --reason WHY"):
        promote(shop, again)
    assert release.latest_id(lake / "builds") == OLD
    promote(shop, old_build(lake, LAST, 100))  # what the owner went back to
    assert release.latest_id(lake / "builds") == LAST


def test_a_served_view_that_shrank_is_held(shop: Shop) -> None:
    lake = shop.project.lake()
    shop.edit("covenant.yaml", lambda d: d["build"].update(command="shop-build"))
    promote(shop, old_build(lake, OLD, 200, digest=True, mart="VIEW"))
    said = f"lost 80 of 200 rows .* shop-build --accept-shrink {NEW} --reason WHY"
    with pytest.raises(BuildHeld, match=said):
        promote(shop, old_build(lake, NEW, 120, digest=True, mart="VIEW"))


def test_two_builds_of_one_lake_never_run_together(tmp_path: Path) -> None:
    with (
        one_at_a_time(tmp_path),
        pytest.raises(BuildFailed, match="another build"),
        one_at_a_time(tmp_path),
    ):
        pass
    with one_at_a_time(tmp_path):  # let go once the first is done
        pass


# Past rows, matched by key ------------------------------------------------------

BARS = "marts.fct_daily_bars"


def bars_table(shop: Shop, *, key: bool = True) -> Table:
    """The shop's mart with the bars' key, which is what the rows are matched by."""

    def change(contract: dict[str, Any]) -> None:
        day = columns(contract)["ordered_on"]
        day["name"] = "day"
        symbol = {"name": "symbol", "physicalType": "VARCHAR", "logicalType": "string"}
        second = {"primaryKey": True, "primaryKeyPosition": 2, "description": "A share."}
        contract["schema"][0]["properties"].append(symbol | second)
        if not key:
            day.pop("primaryKey"), symbol.pop("primaryKey", None)
            contract["schema"][0]["properties"][-1].pop("primaryKey")

    document = yaml.safe_load(
        (shop.root / "contracts/models/fct_daily_sales.odcs.yaml").read_text()
    )
    change(document)
    (table,) = tables_in(document, shop.root / "contracts/models/x.odcs.yaml", shop.project)
    return table


def _bars(path: Path, closes: dict[int, float | None]) -> Path:
    """A warehouse whose daily bars are one symbol's, by day of January."""
    with duckdb.connect(str(path)) as con:
        con.execute("CREATE SCHEMA marts")
        con.execute(f"CREATE TABLE {BARS} (symbol TEXT, day DATE, close DOUBLE)")
        con.executemany(
            f"INSERT INTO {BARS} VALUES ('SYNA', DATE '2026-01-01' + ?::INT, ?)",
            [[day, close] for day, close in closes.items()],
        )
    return path


def _changes(old: int, new: int) -> dict:
    return {
        "contracts": {"added": {}, "removed": {}, "changed": {}},
        "tables": {BARS: {"rows": {"old": old, "new": new}, "same": False}},
    }


def _past(table: Table, old: Path, new: Path, counts: tuple[int, int]) -> tuple[int, int]:
    """How many of the rows of `old` are gone, and how many changed."""
    changes = _changes(*counts)
    rows.add(changes, old, new, {BARS: table})
    past = changes["tables"][BARS]["past"]
    assert past["pooled"] is False
    return past["gone"], past["changed"]


@pytest.mark.parametrize("pass_rows", [1_000, 7])
def test_every_kind_of_change_is_counted_once_in_however_many_passes(
    shop: Shop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pass_rows: int
) -> None:
    monkeypatch.setattr(rows, "PASS_ROWS", pass_rows)
    paths = [tmp_path / "old.db", tmp_path / "new.db"]
    for path in paths:
        with duckdb.connect(str(path)) as con:
            con.execute("CREATE SCHEMA marts")
            con.execute(
                f"CREATE TABLE {BARS} AS SELECT 'SYN' || i % 3 AS symbol, "
                "DATE '2026-01-01' + i::INT AS day, i * 1.5::DOUBLE AS close, "
                "i AS volume, CASE WHEN i % 2 = 0 THEN 'x' END AS note "
                "FROM range(60) t(i)"
            )
    day = "day = DATE '2026-01-01' +"
    with duckdb.connect(str(paths[1])) as con:
        con.execute(f"DELETE FROM {BARS} WHERE {day} 1 OR {day} 2")
        con.execute(f"UPDATE {BARS} SET note = 'y' WHERE {day} 4")
        con.execute(f"UPDATE {BARS} SET note = NULL WHERE {day} 6")
        con.execute(f"UPDATE {BARS} SET note = '' WHERE {day} 7")
        con.execute(f"UPDATE {BARS} SET volume = -8, close = 0 WHERE {day} 8")
        con.execute(f"UPDATE {BARS} SET close = NULL WHERE {day} 9")
        con.execute(f"UPDATE {BARS} SET close = close * (1 + 1e-15) WHERE {day} 10")
    assert _past(bars_table(shop), *paths, (60, 58)) == (2, 5)


NAN, INF = float("nan"), float("inf")


@pytest.mark.parametrize(
    ("before", "after", "changed"),
    [
        (0.0, NAN, 1),  # DuckDB's answer to 0.0 / 0
        (NAN, 0.0, 1),
        (5.0, INF, 1),
        (INF, -INF, 1),
        (None, NAN, 1),
        (NAN, NAN, 0),
        (INF, INF, 0),
        (1.0, 1.0 + 1e-6, 1),
        (1.0, 1.0 + 1e-15, 0),  # the last digit of a sum depends on its order
    ],
)
def test_a_double_changed_unless_it_is_the_same_or_a_last_digit_apart(
    shop: Shop, tmp_path: Path, before: float | None, after: float | None, changed: int
) -> None:
    old, new = _bars(tmp_path / "old.db", {1: before}), _bars(tmp_path / "new.db", {1: after})
    assert _past(bars_table(shop), old, new, (1, 1)) == (0, changed)


def test_past_rows_that_went_or_changed_are_not_hidden_by_new_ones(
    shop: Shop,
    tmp_path: Path,
) -> None:
    before = {day: 10.0 for day in range(200)}
    after = before | {day: 10.0 for day in range(200, 260)}
    del after[0], after[1], after[2]
    after |= {5: 11.0, 6: 11.0, 7: 11.0, 8: 10.0 * (1 + 1e-15)}
    old, new = _bars(tmp_path / "old.db", before), _bars(tmp_path / "new.db", after)
    changes = _changes(200, 257)
    rows.add(changes, old, new, {BARS: bars_table(shop)})
    past = changes["tables"][BARS]["past"]
    # A last digit that moved with the order of a sum is not a change.
    assert past == {"gone": 3, "changed": 3, "pooled": False}
    assert release.shrunk(changes, 0.01, {BARS: {}}) == [
        f"{BARS} lost 3 of 200 rows (1.5%)",
        f"{BARS} changed 3 of 200 rows (1.5%)",
    ]
    # An edited contract explains nothing by being edited: what it changed of the table does, and
    # never a missing row.
    changes["contracts"]["changed"] = {"daily_bars": {"old": "1", "new": "2"}}
    assert len(release.shrunk(changes, 0.01, {BARS: {}})) == 2
    assert release.let_through(changes, 0.01, {BARS: {}}) == []
    changes["tables"][BARS]["by"] = ["daily_bars"]
    assert release.shrunk(changes, 0.01, {BARS: {}}) == [f"{BARS} lost 3 of 200 rows (1.5%)"]
    assert release.let_through(changes, 0.01, {BARS: {}}) == [
        f"{BARS} changed 3 of 200 rows (1.5%): daily_bars changed how it is made"
    ]
    # Pooled rows are meant to move: never held, and always said.
    del changes["tables"][BARS]["by"]
    past["pooled"] = True
    assert release.shrunk(changes, 0.01, {BARS: {}}) == [f"{BARS} lost 3 of 200 rows (1.5%)"]
    assert release.let_through(changes, 0.01, {BARS: {}}) == [
        f"{BARS} changed 3 of 200 rows (1.5%): its rows are pooled"
    ]


@pytest.mark.parametrize("key", [True, False], ids=["by key", "without a key"])
def test_only_what_both_builds_expected_to_change_is_left_out(
    shop: Shop, tmp_path: Path, key: bool
) -> None:
    table = bars_table(shop, key=key)
    old = _bars(tmp_path / "old", {day: 10.0 for day in range(20)})
    new = _bars(tmp_path / "new", {day: 11.0 for day in range(20)})
    shape = {"rows": 20, "columns": [], "sha256": "a", "expected": ["close"]}
    for before, changed in ((["close"], 0), ([], 20)):
        tables = release.compare_tables(
            {BARS: shape | {"expected": before}}, {BARS: shape | {"sha256": "b"}}
        )
        changes = {"tables": tables}
        rows.add(changes, old, new, {BARS: table})
        assert tables[BARS]["past"] == {"gone": 0, "changed": changed, "pooled": False}


@pytest.mark.parametrize(
    ("column", "before", "after", "counts"),
    [
        ("valid_to", None, "2026-01-08", (0, 0, 1)),
        ("valid_to", "2026-01-08", "2026-01-09", (0, 1, 0)),
        ("valid_to", "2026-01-08", None, (0, 1, 0)),
        ("ending", "removed", "changed", (0, 1, 0)),
        ("close", 10.0, 11.0, (0, 1, 0)),
        ("symbol", "SYNA", "SYNB", (1, 0, 0)),
    ],
)
def test_a_version_that_only_ended_is_not_a_changed_one(
    shop: Shop, tmp_path: Path, column: str, before: Any, after: Any, counts: tuple[int, ...]
) -> None:
    table = bars_table(shop)
    given = {"property": "history", "value": {"from": "snapshots", "seen": "day"}}
    table.doc.setdefault("customProperties", []).append(given)
    old, new = (_bars(tmp_path / name, {0: 10.0}) for name in ("old", "new"))
    for path, value in ((old, before), (new, after)):
        with duckdb.connect(str(path)) as con:
            con.execute(f"ALTER TABLE {BARS} ADD valid_to DATE")
            con.execute(f"ALTER TABLE {BARS} ADD ending VARCHAR")
            con.execute(f"UPDATE {BARS} SET {column} = ?", [value])
    changes = _changes(1, 1)
    rows.add(changes, old, new, {BARS: table})
    past = changes["tables"][BARS]["past"]
    assert (past["gone"], past["changed"], past["ended"]) == counts


def test_a_row_whose_key_has_an_empty_column_is_matched(shop: Shop, tmp_path: Path) -> None:
    before: dict[int, float | None] = {day: 10.0 for day in range(20)}
    old = _bars(tmp_path / "old.db", before)
    new = _bars(tmp_path / "new.db", before | {4: 11.0})
    empty = "UPDATE marts.fct_daily_bars SET symbol = NULL WHERE day < DATE '2026-01-11'"
    gone = "DELETE FROM marts.fct_daily_bars WHERE day = DATE '2026-01-08'"
    for path, statements in ((old, [empty]), (new, [empty, gone])):
        with duckdb.connect(str(path)) as con:
            for statement in statements:
                con.execute(statement)
    assert _past(bars_table(shop), old, new, (20, 19)) == (1, 1)


@pytest.mark.parametrize("pass_rows", [1_000, 7])
def test_rows_without_a_key_are_matched_by_all_they_hold(
    shop: Shop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pass_rows: int
) -> None:
    monkeypatch.setattr(rows, "PASS_ROWS", pass_rows)
    before: dict[int, float | None] = {day: day * 0.1 - 2 for day in range(40)} | {5: NAN, 6: None}
    after = {day: close and close * (1 + 1e-15) for day, close in before.items()}
    after |= {7: 99.0, 8: None, 9: 2 - 0.9, 50: 1.0, 51: 1.0}  # three others, one its negative
    old, new = _bars(tmp_path / "old.db", before), _bars(tmp_path / "new.db", after)
    keyless = bars_table(shop, key=False)
    assert _past(keyless, old, new, (40, 42)) == (0, 3)
    with duckdb.connect(str(new)) as con:
        con.execute(f"DELETE FROM {BARS} WHERE day > DATE '2026-01-31'")
    assert _past(keyless, old, new, (40, 31)) == (9, 3)
    # Nor does a key that names a column the old build did not have.
    with duckdb.connect(str(old)) as con:
        con.execute(f"ALTER TABLE {BARS} DROP symbol")
    assert _past(bars_table(shop), old, new, (40, 31)) == (9, 3)


@pytest.mark.parametrize(
    ("now", "changed"),
    [
        ("close::DECIMAL(9, 1)", 0),
        ("close::DECIMAL(9, 0)", 0),  # what the new type cannot hold is no other value
        ("close::VARCHAR", 0),
        ("close::FLOAT", 0),
        ("(close + CASE WHEN day < DATE '2026-01-03' THEN 1 ELSE 0 END)::DECIMAL(9, 1)", 2),
        ("DATE '2026-01-01'", 20),
    ],
)
def test_a_column_of_another_type_is_compared_as_the_new_one_holds_it(
    shop: Shop, tmp_path: Path, now: str, changed: int
) -> None:
    closes: dict[int, float | None] = {day: day * 0.5 for day in range(20)}
    old, new = _bars(tmp_path / "old.db", closes), _bars(tmp_path / "new.db", closes)
    with duckdb.connect(str(new)) as con:
        con.execute(
            f"CREATE OR REPLACE TABLE {BARS} AS SELECT * REPLACE ({now} AS close) FROM {BARS}"
        )
    assert _past(bars_table(shop), old, new, (20, 20)) == (0, changed)


# What explains other values -----------------------------------------------------

MODELS = ("stg_a", "stg_b", "fct_a")


def ran(
    folder: Path,
    sql: dict[str, str],
    fields: str = "T",
    version: str = "1.0.0",
    filled: dict[str, str] | None = None,
    macro: str = "1",
) -> Path:
    """dbt's record of a run: fct_a reads stg_a by way of a helper no contract names, and a seed;
    stg_b is read by nothing. `sql` is what each model says, and what dbt ran but for those that it
    `filled` in otherwise. fct_a calls a macro that calls `macro`."""
    filled = filled or {}
    meta = {"columns": {"symbol": fields}, "contract_version": version}
    nodes = {
        f"model.shop.{name}": {
            "name": name,
            "resource_type": "model",
            "raw_code": sql.get(name, "select 1"),
            "compiled_code": filled.get(name, sql.get(name, "select 1")),
            "depends_on": {"macros": ["macro.shop.outer"] if name == "fct_a" else []},
        }
        for name in (*MODELS, "helper")
    }
    macros = {
        "macro.shop.outer": {
            "macro_sql": "{{ inner() }}",
            "depends_on": {"macros": ["macro.shop.inner", "macro.shop.outer"]},
        },
        "macro.shop.inner": {"macro_sql": macro},
    }
    nodes["seed.shop.days"] = {"name": "days", "resource_type": "seed", "raw_code": ""}
    source = {"name": "a", "resource_type": "source", "meta": meta}
    parents = {
        "model.shop.stg_a": ["source.shop.raw.a"],
        "model.shop.helper": ["model.shop.stg_a"],
        "model.shop.fct_a": ["model.shop.helper", "seed.shop.days"],
    }
    record = {"nodes": nodes, "sources": {"source.shop.raw.a": source}, "parent_map": parents}
    record["macros"] = macros
    folder.mkdir()
    (folder / "manifest.json").write_text(json.dumps(record))
    return folder


@pytest.mark.parametrize(
    ("now", "edited", "by"),
    [
        ({"version": "1.0.1"}, "stg_a", None),  # other words: no SQL and no field moved
        ({"sql": {"stg_b": "select 2"}}, "stg_b", None),  # not what the mart is built from
        ({"sql": {"stg_a": "select 2"}}, "stg_b", None),  # SQL changed, its contract did not
        ({"sql": {"stg_a": "select 2"}}, "stg_a", ["a"]),
        ({"fields": "Ticker"}, "stg_a", ["a"]),
        ({"sql": {"fct_a": "select 2"}}, "fct_a", ["fct_a"]),
        ({"sql": {"helper": "select 2"}}, "fct_a", ["fct_a"]),  # the mart's contract answers for it
        ({"sql": {"helper": "select 2"}}, "stg_a", None),
        ({"sql": {"stg_a": "select 2"}}, "fct_a", None),  # what is above it is not its own
        ({"sql": {"fct_a": "-- Generated from b.yaml\nSELECT\n  1 /* one */"}}, "fct_a", None),
        ({"sql": {"fct_a": "select 'A'"}, "then": {"fct_a": "select 'a'"}}, "fct_a", ["fct_a"]),
        # Filled in otherwise, as with a time or a variable of one build: nobody wrote that.
        ({"filled": {"fct_a": "select '2026-02-02'"}}, "fct_a", None),
        ({"macro": "2", "filled": {"fct_a": "select 2"}}, "fct_a", ["fct_a"]),
        # A comment is no way to make a table, even where dbt filled in something else.
        (
            {
                "sql": {"fct_a": "select /* 2 */ '--' {# 3 #} -- 4"},
                "then": {"fct_a": "select '--' -- 1"},
                "filled": {"fct_a": "select 5"},
            },
            "fct_a",
            None,
        ),
        (
            {"sql": {"fct_a": "select '-- 2'"}, "then": {"fct_a": "select '-- 1'"}},
            "fct_a",
            ["fct_a"],
        ),
        ({"macro": "2"}, "fct_a", None),  # another macro that comes to the same SQL
    ],
)
def test_only_a_contract_that_changed_how_a_table_is_made_explains_it(
    tmp_path: Path, now: dict[str, Any], edited: str, by: list[str] | None
) -> None:
    then = ran(tmp_path / "old", now.pop("then", {}))
    after = ran(tmp_path / "new", **{"sql": {}, **now})
    contracts = {"stg_a": "a", "stg_b": "b", "fct_a": "fct_a"}
    found = lineage.explained(then, after, MODELS, {edited: contracts[edited]})
    assert found.get("fct_a") == by
    # Without dbt's record of both builds nothing is explained.
    assert lineage.explained(tmp_path / "gone", after, MODELS, {edited: contracts[edited]}) == {}


def test_settings_that_dbt_fills_in_explain_and_the_folder_of_a_build_does_not(
    tmp_path: Path,
) -> None:
    def explained(before: str, now: str, settings_too: bool) -> dict[str, list[str]]:
        old, new = tmp_path / f"{before} {settings_too}", tmp_path / f"{now} {settings_too}, new"
        folders = [ran(f, {}, filled={"fct_a": sql}) for f, sql in ((old, before), (new, now))]
        return lineage.explained(*folders, MODELS, {"fct_a": "f"}, settings_too=settings_too)

    assert explained("select 1", "select 2", True) == {"fct_a": ["f"]}
    assert explained("select 1", "select 2", False) == {}


def test_the_folder_of_a_build_in_its_sql_is_no_other_way_to_make_a_table(tmp_path: Path) -> None:
    then, now = (
        f"from read_parquet('{lake}/builds/build-{digit * 64}{end}/staged/a/*.parquet')"
        for lake, digit, end in (("/a/lake", "0", ""), ("/it''s b", "1", ".rebuild"))
    )
    old = ran(tmp_path / "old", {}, filled={"stg_a": then})
    new = ran(tmp_path / "new", {}, filled={"stg_a": now})
    assert lineage.explained(old, new, MODELS, {"stg_a": "a"}, settings_too=True) == {}
    # Nor is the id by itself, as a model that writes it into its rows has it.
    of = [
        ran(tmp_path / f"id {digit}", {}, filled={"fct_a": f"select 'build-{digit * 64}'"})
        for digit in "01"
    ]
    assert lineage.explained(*of, MODELS, {"fct_a": "f"}, settings_too=True) == {}


# What the log keeps -------------------------------------------------------------


@pytest.mark.parametrize("digest", [True, False])
def test_a_rolled_back_build_stays_out_when_its_folder_is_gone(shop: Shop, digest: bool) -> None:
    lake = shop.project.lake()
    promote(shop, old_build(lake, OLD, 100, digest=digest))
    promote(shop, old_build(lake, NEW, 110, digest=digest))
    rollback(lake, OLD, "February is in cents")
    shutil.rmtree(lake / "builds" / NEW)
    with pytest.raises(BuildHeld, match="rolled back: February is in cents"):
        promote(shop, old_build(lake, NEXT, 110))
    promote(shop, old_build(lake, LAST, 120))  # other tables
    assert release.latest_id(lake / "builds") == LAST


def test_a_served_view_an_older_covenant_kept_no_digest_of_stays_out_too(
    shop: Shop, capsys: pytest.CaptureFixture[str]
) -> None:
    lake = shop.project.lake()
    for build, count in ((OLD, 100), (NEW, 110)):
        promote(shop, old_build(lake, build, count, digest=True, mart="VIEW"))
    capsys.readouterr()
    rollback(lake, OLD, "February is in cents", shop.tables)
    assert capsys.readouterr().err == ""
    (lake / "builds" / NEW / "warehouse.duckdb").unlink()
    with pytest.raises(BuildHeld, match=f"{MART} holds what was rolled back"):
        promote(shop, old_build(lake, NEXT, 110, digest=True, mart="VIEW"))
    # Where nothing is left to work it out from, that is said.
    rollback(lake, NEXT, "it was right after all", shop.tables)
    (lake / "builds" / NEXT / "warehouse.duckdb").unlink()
    rollback(lake, OLD, "and then not", shop.tables)
    assert f"no digest of {MART} in {NEXT}" in capsys.readouterr().err
    assert list(serving_log(lake / "builds")[-1]["tables"][NEXT]) == ["staging.stg_toy"]


def logged(builds: Path, *moves: tuple[str, str | None, str, dict[str, dict[str, int]]]) -> None:
    """A serving log: each move with its action, the builds it left and served, and what the log
    keeps of their tables."""
    builds.mkdir(parents=True)
    kept = [
        {"action": a, "build_id": to, "from": left, "to": to, "reason": f"{a} {to}"} | {"tables": t}
        for a, left, to, t in moves
    ]
    (builds / "serving_log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in kept))


A, B, C = {"x": 1, "y": 1}, {"x": 2, "y": 2}, {"x": 3, "y": 2}
SERVED_TWO = (("serve", None, "a", {}), ("serve", "a", "b", {}))
BACK = ("rollback", "b", "a", {"a": A, "b": B})


@pytest.mark.parametrize(
    ("moves", "here", "said"),
    [
        ([BACK], {"x": 2, "y": 9}, "x holds"),  # y moved on, by a file of another source
        ([BACK], {"x": 2, "y": 2}, "x, y hold"),
        ([BACK], {"x": 1, "y": 9}, None),
        ([BACK], {"x": 9, "y": 9}, None),
        ([("rollback", "b", "a", {"a": A, "b": A | {"new": 1}})], A | {"new": 1}, "new holds"),
        ([("rollback", "b", "a", {"a": A, "b": A | {"new": 1}})], A | {"new": 2}, None),
        ([("rollback", "b", "a", {"b": B})], B, "x, y hold"),  # nothing says what a held
        ([("rollback", "b", "a", {"b": B})], {"x": 2, "y": 1}, None),
        ([("rollback", "b", "a", {})], B, None),  # an older covenant kept only the id
        # Two steps back: what the owner stopped at stands, and what was left first does not.
        ([("serve", "b", "c", {}), ("rollback", "c", "b", {"b": B, "c": C}), BACK], C, "y holds"),
        (
            [("serve", "b", "c", {}), ("rollback", "c", "b", {"b": B, "c": C}), BACK],
            {"x": 3, "y": 1},
            "x holds",
        ),
        ([("serve", "b", "c", {}), ("rollback", "c", "b", {"b": B, "c": C})], B, None),
        # Another machine served it by itself, which decides nothing. The owner does.
        ([BACK, ("serve", None, "b", {})], B, "x, y hold"),
        ([BACK, ("rollback", "a", "b", {"a": A, "b": B})], B, None),
        ([BACK, ("rollback", "a", "b", {"a": A, "b": B})], A, None),
        # So does an approval of another build that was held for holding the same.
        ([BACK, ("hold", "a", "c", {}), ("rollback", "a", "c", {"a": A, "c": B})], B, None),
        ([("hold", "b", "c", {}), ("rollback", "b", "c", {"b": B, "c": C})], B, None),
        # But one that was held before the build that is left came into use is older than that.
        (
            [("hold", "b", "h", {}), ("serve", "b", "c", {})]
            + [("rollback", "c", "h", {"c": C, "h": A})],
            C,
            "x, y hold",
        ),
    ],
)
def test_a_table_that_was_rolled_back_stays_out_until_the_owner_serves_it(
    tmp_path: Path, moves: list[Any], here: dict[str, int], said: str | None
) -> None:
    logged(tmp_path / "builds", *SERVED_TWO, *moves)

    def why(build_id: str = "new", set_aside: bool = False) -> str | None:
        return release.rolled_back(
            tmp_path / "builds", build_id, here, lambda _, kept: kept, lambda *_: set_aside
        )

    found = why()
    assert found is None if said is None else str(found).startswith(f"{said} what was rolled back")
    assert why(set_aside=True) is None


@pytest.mark.parametrize("again", [False, True])
def test_a_rolled_back_build_is_named_by_its_id_whatever_the_log_keeps(
    tmp_path: Path, again: bool
) -> None:
    served_since = [("serve", None, "b", {})] if again else []
    logged(tmp_path / "builds", *SERVED_TWO, ("rollback", "b", "a", {}), *served_since)
    found = release.rolled_back(tmp_path / "builds", "b", {}, lambda _, kept: kept)
    assert found == "it was rolled back: rollback a"


def test_a_build_that_cannot_be_read_is_still_left(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for build in (OLD, NEW):
        old_build(tmp_path, build, 3)
        serve(tmp_path / "builds", build, reason="passed its tests")
    (tmp_path / "builds" / NEW / "manifest.json").write_text("{")
    rollback(tmp_path, OLD, "the new one is damaged")
    assert release.latest_id(tmp_path / "builds") == OLD
    assert f"The log keeps no digest of any table in {NEW}" in capsys.readouterr().err


def test_a_build_that_did_not_repeat_waits_until_it_does_or_the_owner_names_it(shop: Shop) -> None:
    lake = shop.project.lake()
    builds = lake / "builds"
    first, newer = old_build(lake, OLD, 100), old_build(lake, NEW, 100)
    promote(shop, first)
    release.repeated(builds, NEW)  # nothing was in doubt, so there is nothing to say
    assert len(serving_log(builds)) == 1
    release.hold(builds, NEW, "another result: marts.a", differs=["marts.a"])
    for _ in range(2):  # being held again settles nothing
        with pytest.raises(BuildHeld, match="another result: marts.a. It is held until"):
            promote(shop, newer)
    release.repeated(builds, NEW)
    promote(shop, newer)
    assert release.latest_id(builds) == NEW
    # The build in use can be in doubt too. Named by the owner it is kept, and is no rollback.
    release.hold(builds, NEW, "another result: marts.a", differs=["marts.a"])
    rollback(lake, NEW, "a sample is meant to vary")
    promote(shop, first)
    promote(shop, newer)
    assert release.latest_id(builds) == NEW and release.differed(builds, NEW) is None


def test_a_build_that_did_not_repeat_is_held_with_what_it_lost(shop: Shop) -> None:
    lake, said = shop.project.lake(), f"Next to {OLD}, {MART} lost 50 of 100 rows"
    promote(shop, old_build(lake, OLD, 100))
    shorter = old_build(lake, NEW, 50)
    release.hold(lake / "builds", NEW, "another result: marts.a", differs=["marts.a"])
    with pytest.raises(BuildHeld, match=said):
        promote(shop, shorter)
    assert said in serving_log(lake / "builds")[-1]["reason"]
    # Another machine that served it by itself, in a log put together since, settles nothing.
    entry = serving_log(lake / "builds")[-1] | {"action": "serve", "to": NEW}
    with (lake / "builds" / "serving_log.jsonl").open("a") as log:
        log.write(json.dumps(entry) + "\n")
    assert release.differed(lake / "builds", NEW)


def test_what_to_do_about_a_lost_latest_works(shop: Shop) -> None:
    lake = shop.project.lake()
    builds = lake / "builds"
    promote(shop, old_build(lake, OLD, 100))
    (builds / "LATEST").unlink()
    assert f"covenant rollback {OLD}" in str(release.lost(builds))
    (builds / OLD / "warehouse.duckdb").unlink()
    assert f"covenant pull --build {OLD}" in str(release.lost(builds))
    with pytest.raises(ValueError, match=f"or is gone. Move {builds / OLD} elsewhere"):
        rollback(lake, OLD, "LATEST was lost")
    (builds / OLD).rename(lake / "aside")
    assert "covenant build --draft WHY" in str(release.lost(builds))
    # What is served by nobody unasked may be built, and so may what a project keeps no copy of.
    assert release.lost(builds, alone=True) is None
    release.hold(builds, NEW, "a build that was held meanwhile")
    assert f"it named {OLD}" in str(release.lost(builds))
    # After a pull that did not finish nobody knows what was in use, whatever the project keeps.
    (builds / "serving_log.jsonl").unlink()
    (builds / release.PULLING).touch()
    assert "Pull again" in str(release.lost(builds, alone=True))


def test_the_builds_that_were_compared_with_one() -> None:
    def move(action: str, old: str | None, new: str) -> dict[str, str | None]:
        return {"action": action, "from": old, "to": new}

    assert release.compared([move("serve", None, "b")], "a") == {"a"}
    assert release.compared([move("serve", "a", "b"), move("serve", "b", "c")], "a") == {*"abc"}
    assert release.compared([move("accept_shrink", "x", "b")], "a") == {"a"}
    assert release.compared([move("rollback", "x", "b"), move("hold", "b", "b")], "a") == {*"ab"}


@pytest.mark.parametrize(
    "given",
    [
        {"accept_shrink": "right"},
        {"accept_id": NEW},
        {"accept_shrink": "  ", "accept_id": NEW},
        {"accept_shrink": "", "accept_id": NEW},
    ],
)
def test_a_build_is_accepted_only_by_its_id_and_with_a_reason(
    shop: Shop, given: dict[str, str]
) -> None:
    with pytest.raises(ValueError, match="by its id and with a reason"):
        run.build(shop.project, **given)
    assert not shop.project.lake().exists()


@pytest.mark.parametrize(("limit", "gone", "held"), [(0.29, 29, False), (0.29, 30, True)])
def test_the_shrink_limit_is_counted_exactly(limit: float, gone: int, held: bool) -> None:
    """0.29 as a float is a little less, and 29 of 100 rows were more than that."""
    change = {"rows": {"old": 100, "new": 100 - gone}, "past": {"gone": gone, "changed": 0}}
    changes = {"tables": {BARS: change | {"same": False}}}
    assert bool(release.shrunk(changes, limit, {BARS: {}})) is held
