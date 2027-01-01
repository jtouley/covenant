"""How a build runs and what it takes to be served: tests after all models, nodes that only
report, tests that must have passed, drafts, and what a contract lets its table lose. With real
dbt."""

import json
import re
import shutil
from datetime import date
from pathlib import Path

import pytest
from builds import HEADER, ask, land, log, row, served, settings, singular
from conftest import Shop, custom
from models import table

from covenant.build import release, run, steps
from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.cli import main
from covenant.sqltext import without_values
from covenant.status import lines

MART = "marts.fct_daily_sales"
PER_DAY = "contracts/models/fct_daily_sales.odcs.yaml"


def _read(said: BuildFailed) -> str:
    return Path(re.search(r"Record: (\S+)", str(said))[1]).read_text()


# What a machine has room for ------------------------------------------------------


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize(
    ("room", "said"),
    [
        (
            {"max_temp_directory_size": "1MB"},
            r"DuckDB's max_temp_directory_size was reached: \d+\.\d GB were free when dbt began",
        ),
        ({"temp_directory": ""}, "the memory is full: build.memory_limit is 60MB"),
    ],
)
def test_a_build_that_finds_no_room_says_what_was_full(landed, private, room, said) -> None:
    settings(landed, private=private, memory_limit="60MB", threads=2)
    profiles = landed.root / "transform/profiles.yml"
    shared = "      settings:\n"
    more = "".join(f"        {name}: '{value}'\n" for name, value in room.items())
    profiles.write_text(profiles.read_text().replace(shared, shared + more))
    landed.write(
        "transform/models/intermediate/big.sql",
        "{{ config(materialized='table') }} select md5(i::varchar) || md5((i + 1)::varchar) as x\n"
        "from range(3000000) as t (i) order by x",
    )
    # Another step that ran at the same moment may be named beside it.
    asked = rf"{said}, and (\w+, )*big(, \w+)* needed more\. .*lower build\.threads .*; now it is 2"
    with pytest.raises(BuildFailed, match=asked):
        build(landed.project)


def test_as_many_steps_run_at_once_as_the_project_says(landed) -> None:
    def threads(target: str) -> set[str]:
        folder = landed.project.lake() / "builds" / served(landed) / target
        record = json.loads((folder / "run_results.json").read_text())
        return {result["thread_id"] for result in record["results"]} - {"main"}

    build(landed.project)
    assert len(threads("dbt")) > 1  # of profiles.yml
    settings(landed, threads=1, tests="after")
    build(landed.project)
    assert len(threads("dbt")) == len(threads("dbt_models")) == 1


# Tests after all models --------------------------------------------------------


def test_with_tests_after_a_failed_one_leaves_every_table_and_the_build_is_held(landed) -> None:
    settings(landed, tests="after")
    singular(landed, "no_orders", "select * from {{ ref('stg_orders') }}")
    with pytest.raises(BuildFailed, match=r"1 rule\(s\) failed \(no_orders\)") as refused:
        build(landed.project)
    verdict = json.loads(_read(refused.value))["verdict"]
    assert not verdict["skipped"] and verdict["models_built"] == 3
    assert served(landed) is None
    # Without the setting, what depends on the table is not built.
    settings(landed, tests="with")
    with pytest.raises(BuildFailed) as refused:
        build(landed.project)
    assert json.loads(_read(refused.value))["verdict"]["skipped"]


def test_two_runs_are_judged_as_one(landed, monkeypatch) -> None:
    settings(landed, tests="after")
    first = build(landed.project)
    assert served(landed) == first.build_id
    assert {r.status for r in first.quality} <= {"pass", "warn"} and first.quality
    # A model that fails is told once: its tests had nothing to judge.
    landed.write(
        "transform/models/intermediate/broken.sql",
        "{{ config(materialized='table') }} select error('no') as x",
    )
    singular(landed, "of_broken", "select * from {{ ref('broken') }}")
    with pytest.raises(BuildFailed, match=r"1 model\(s\) not built \(broken\)") as refused:
        build(landed.project)
    assert "could not run" not in str(refused.value)
    (landed.root / "transform/models/intermediate/broken.sql").unlink()
    (landed.root / "transform/tests/of_broken.sql").unlink()
    # A run whose first step left no record is none.
    real = run._run_dbt

    def lost(given, directory, build_id):
        status = real(given, directory, build_id)
        (directory / "dbt_models/run_results.json").unlink()
        return status

    monkeypatch.setattr(run, "_run_dbt", lost)
    landed.write("transform/models/intermediate/more.sql", "select 1 as x")
    with pytest.raises(BuildFailed, match="run record could not be read"):
        build(landed.project)


# What the steps of one build read ----------------------------------------------


def test_a_build_reads_its_project_whole_once_and_takes_nothing_from_another(landed) -> None:
    settings(landed, tests="after", report_only="report")
    for text in (REPORT, f"{REPORT} limit 9"):
        landed.write("transform/models/intermediate/changes.sql", text)
        made = build(landed.project)
        folder = landed.project.lake() / "builds" / made.build_id
        said = (folder / "logs/dbt.log").read_text()
        assert said.count("Running with dbt=") == 3
        assert said.count("Partial parsing not enabled") == 1
        assert said.count("Nothing changed, skipping partial parsing") == 2
        assert made.report["status"] == "ok"


@pytest.mark.parametrize("what", ["models/intermediate/int_n.sql", "tests/no_n.sql"])
def test_a_file_that_changes_between_two_steps_holds_the_build(landed, monkeypatch, what) -> None:
    settings(landed, tests="after")
    landed.write("transform/models/intermediate/int_n.sql", "select 1 as n")
    singular(landed, "no_n", "select * from {{ ref('int_n') }} where n = 0")
    file, real = landed.root / "transform" / what, steps.subprocess.run
    text = file.read_text()

    def edited(command, **given):
        """The file is another one while the tests run, and is back afterwards."""
        file.write_text(text.replace("1", "2").replace("0", "3") if "test" in command else text)
        ended = real(command, **given)
        file.write_text(text)
        return ended

    monkeypatch.setattr(steps.subprocess, "run", edited)
    monkeypatch.setenv("DBT_PARTIAL_PARSE_FILE_PATH", str(landed.root / "covenant.yaml"))
    with pytest.raises(BuildFailed, match=f"{what} changed while the build ran"):
        build(landed.project)


# Nodes that only report --------------------------------------------------------

REPORT = "{{ config(tags=['report']) }} select ordered_on from {{ ref('stg_orders') }}"


@pytest.mark.parametrize("tests", ["with", "after"])
def test_what_only_reports_never_holds_a_build(landed, tests) -> None:
    settings(landed, tests=tests, report_only="report")
    landed.write("transform/models/intermediate/changes.sql", REPORT)
    landed.write("transform/models/intermediate/reads_it.sql", "select * from {{ ref('changes') }}")
    singular(landed, "no_changes", "select * from {{ ref('changes') }}")
    made = build(landed.project)
    assert served(landed) == made.build_id
    assert made.report["status"] == "failed"
    ended = {uid.split(".")[2]: status for uid, status in made.report["nodes"].items()}
    assert ended == {"changes": "success", "reads_it": "skipped", "no_changes": "fail"}
    # It is there to be read, and is no part of what a build promises to repeat.
    assert ask(landed, "select count(*) from warehouse.changes") != [(0,)]
    assert not [name for name in made.outputs["tables"] if "changes" in name]


def test_what_only_reports_changes_no_table_after_the_tests(landed) -> None:
    """dbt runs it once they have passed, so a hook of its could change what they judged."""
    settings(landed, report_only="report")
    hook = 'post_hook="update marts.fct_daily_sales set orders = orders + 1"'
    sql = REPORT.replace("tags=", f"{hook}, tags=")
    landed.write("transform/models/intermediate/changes.sql", sql)
    with pytest.raises(BuildFailed, match="changes can't have a hook"):
        build(landed.project)


def test_a_promise_can_not_only_report(landed) -> None:
    settings(landed, report_only="report")
    with pytest.raises(BuildFailed, match="nothing in the dbt project is tagged report"):
        build(landed.project)
    landed.edit(
        "transform/dbt_project.yml",
        lambda d: (
            d["models"]
            .setdefault(d["name"], {})
            .setdefault("marts", {})
            .update({"+tags": ["report"]})
        ),
    )
    with pytest.raises(BuildFailed, match=r"fct_daily_sales.* can't only report \(report\)"):
        build(landed.project)


CHECKS = """
apiVersion: v3.2.0
kind: DataContract
id: int_checks
name: Orders to look at
version: 1.0.0
status: active
customProperties:
- {property: layer, value: intermediate}
- {property: source, value: stg_orders}
- {property: reportOnly, value: a person reads it after the release}
schema:
- name: int_checks
  quality:
  - name: nothing_to_look_at
    type: sql
    severity: error
    description: No order is left to look at.
    query: select count(*) from {object}
    mustBe: 0
  properties:
  - name: order_id
    physicalType: VARCHAR
    logicalType: string
    required: true
    primaryKey: true
    primaryKeyPosition: 1
    description: The publisher's number.
  - name: amount
    description: What it cost.
    physicalType: DECIMAL(12, 2)
    logicalType: number
    required: true
    logicalTypeOptions: {minimum: 100000}
"""
CONTRACT = "contracts/models/int_checks.odcs.yaml"


def tagged(shop: Shop, model: str, tags: list[str]) -> None:
    def change(d) -> None:
        layer = d["models"].setdefault(d["name"], {}).setdefault("intermediate", {})
        layer[model] = {"+tags": tags}

    shop.edit("transform/dbt_project.yml", change)


@pytest.fixture
def checked(landed: Shop) -> Shop:
    """With a table that has a contract, breaks two rules of it and only reports."""
    settings(landed, report_only="report")
    landed.write(CONTRACT, CHECKS)
    tagged(landed, "int_checks", ["report"])
    landed.sync()
    return landed


def without_reports(monkeypatch) -> None:
    """dbt can't start the step that reports."""
    real = steps.subprocess.run

    def broken(command, **given):
        reports = "tag:report+" in command and "--select" in command
        return real([*command, "--vars", "{"] if reports else command, **given)

    monkeypatch.setattr(steps.subprocess, "run", broken)


def test_pairs_that_only_report_and_were_not_built_stop_no_build(landed, monkeypatch) -> None:
    """The table is not there to be counted."""
    settings(landed, report_only="report")
    key = {"order_id": "VARCHAR!", "other_id": ("VARCHAR!", {"from": "other.order_id"})}
    other = {"other": {"model": "int_orders", "on": {"status": "status"}}}
    asked = {"filter": "order_id <> other.order_id", "reportOnly": "a person reads it"}
    table(landed, "int_alike", key, source="int_orders", pairs=other, **asked)
    tagged(landed, "int_alike", ["report"])
    landed.sync()
    without_reports(monkeypatch)
    made = build(landed.project)
    assert served(landed) == made.build_id
    assert (made.report["status"], made.pairs) == ("did not run", {})


@pytest.mark.parametrize("source", ["int_orders", "int_known"])
def test_pairs_with_a_report_that_failed_stop_no_build(landed, source) -> None:
    """dbt skips what reads a table that was not made, also where the pairs begin with it."""
    limit = {"limit": {"type": "DOUBLE"}}
    settings(landed, report_only="report")
    landed.edit("covenant.yaml", lambda d: d.update(settings=limit))
    landed.edit("transform/dbt_project.yml", lambda d: d.update(vars={"limit": ""}))
    told = {"told": ("DOUBLE", {"expression": "$limit"})}
    fields = {"order_id": "VARCHAR!", "status": "VARCHAR", **told}
    table(landed, "int_known", fields, source="int_orders", reportOnly="a person reads it")
    other = {"other": {"model": "int_known", "on": {"status": "status"}}}
    key = {"order_id": "VARCHAR!", "other_id": ("VARCHAR!", {"from": "other.order_id"})}
    table(landed, "int_alike", key, source=source, pairs=other, reportOnly="a person reads it")
    for model in ("int_known", "int_alike"):
        tagged(landed, model, ["report"])
    landed.sync()
    made = build(landed.project)
    assert served(landed) == made.build_id
    assert (made.report["status"], made.pairs) == ("failed", {})


@pytest.mark.parametrize("tests", ["with", "after"])
def test_a_contracted_table_that_only_reports_decides_nothing(checked, tests) -> None:
    settings(checked, tests=tests)
    made = build(checked.project)
    assert served(checked) == made.build_id
    told = {r.rule: r.status for r in made.quality if r.reported}
    assert told["nothing_to_look_at"] == "fail" and "not_run" not in told.values()
    assert {r.contract for r in made.quality if r.reported} == {"int_checks"}
    ended = {uid.split(".")[2]: status for uid, status in made.report["nodes"].items()}
    assert ended["int_checks"] == "success" and "fail" in ended.values()
    assert "intermediate.int_checks" not in made.outputs["tables"]
    folder = checked.project.lake() / f"builds/{made.build_id}"
    written = json.loads((folder / "quality.json").read_text())
    assert {r["contract"] for r in written if r["reported"]} == {"int_checks"}
    said = "\n".join(lines(checked.project, date(2026, 3, 1)))
    assert "  reported int_checks.nothing_to_look_at: 73" in said
    # Where it did not run either, or another table holds the build, it is no reason.
    checked.write("transform/tests/late.sql", "select * from {{ ref('stg_orders') }}")
    with pytest.raises(BuildFailed) as refused:
        build(checked.project)
    assert "late" in str(refused.value) and "int_checks" not in str(refused.value)


def banded(shop: Shop) -> None:
    """The table that only reports, with a band over builds and a latency, both of them errors."""
    band = {"of": "rows", "over": "builds", "last": 3, "atLeast": 1, "times": 2}
    rule = {"name": "in_band", "description": "d", "type": "custom", "engine": "covenant",
            "implementation": {"band": band}, "severity": "error"}  # fmt: skip
    day = {"name": "ordered_on", "physicalType": "DATE", "logicalType": "date", "description": "d"}
    late = {"property": "latency", "element": "int_checks.ordered_on", "value": 1,
            "customProperties": [{"property": "severity", "value": "error"}]}  # fmt: skip

    def change(d) -> None:
        d["schema"][0]["quality"].append(rule)
        d["schema"][0]["properties"].append(day)
        d["slaProperties"] = [late]

    shop.edit(CONTRACT, change).sync()


def test_a_band_and_a_latency_of_what_only_reports_decide_nothing(checked, capsys) -> None:
    banded(checked)
    asked = ["--root", str(checked.root), "build"]
    assert main(asked) == 0
    capsys.readouterr()
    assert main(asked) == 0  # nothing is built again, and the latency is asked all the same
    assert "LATE int_checks: The newest ordered_on" in capsys.readouterr().err
    land(checked, checked.sample + b"".join(row(f"b{i}") for i in range(80)))
    made = build(checked.project)
    assert "WARN int_checks.in_band: 153, where 73 is usual" in capsys.readouterr().err
    assert served(checked) == made.build_id


def test_a_band_of_a_report_that_was_not_made_stops_no_build(checked, monkeypatch, capsys) -> None:
    banded(checked)
    without_reports(monkeypatch)
    made = build(checked.project)
    assert (served(checked), made.report["status"]) == (made.build_id, "did not run")
    assert "WARN int_checks.in_band found no number to judge" in capsys.readouterr().err


def test_a_report_that_never_ran_holds_no_build(checked, monkeypatch) -> None:
    real = run._run_dbt

    def lost(given, directory, build_id):
        status = real(given, directory, build_id)
        (directory / "dbt_report/run_results.json").unlink()
        return status

    monkeypatch.setattr(run, "_run_dbt", lost)
    made = build(checked.project)
    assert served(checked) == made.build_id and made.report["status"] == "did not run"
    assert {r.status for r in made.quality if r.reported} >= {"not_run"}


def test_the_contract_and_dbt_say_alike_what_only_reports(checked) -> None:
    tagged(checked, "int_checks", [])
    tagged(checked, "int_orders", ["report"])
    with pytest.raises(BuildFailed) as refused:
        build(checked.project)
    said = str(refused.value)
    assert "int_checks: the contract says reportOnly, and no model of that name has the tag" in said
    # What reads a table that only reports can promise nothing either.
    assert re.search(r"fct_daily_sales, int_orders.* can't only report .* says no reportOnly", said)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda d: custom(d["schema"][0], "reportOnly", True), "reportOnly gives a written reason"),
        (lambda d: custom(d["schema"][0], "reportOnly", " "), "reportOnly gives a written reason"),
        (lambda d: custom(d["schema"][0], "reportOnly", "a look"), "on a table that is not served"),
    ],
)
def test_what_only_reports_is_not_served_and_says_why(shop, change, said) -> None:
    settings(shop, report_only="report")
    file = PER_DAY if "served" in said else "contracts/models/int_orders.odcs.yaml"
    with pytest.raises(ValueError, match=said):
        _ = shop.edit(file, change).tables


def test_report_only_in_a_contract_needs_the_tag_of_the_build(checked) -> None:
    settings(checked, report_only=None)
    with pytest.raises(ValueError, match="reportOnly needs build.report_only"):
        _ = checked.tables


def test_the_gate_asks_nothing_of_what_only_reports_either(checked) -> None:
    """Of a project that runs dbt itself, all of it at once."""
    folder = checked.project.lake() / f"builds/{build(checked.project).build_id}"
    ran = [json.loads((folder / d / "run_results.json").read_text()) for d in ("dbt", "dbt_report")]
    assert {"fail"} < {r["status"] for r in ran[1]["results"]}
    ran[0]["results"] += ran[1]["results"]
    target = checked.root / "transform/target"
    shutil.copytree(folder / "dbt", target)
    (target / "run_results.json").write_text(json.dumps(ran[0]))
    assert main(["--root", str(checked.root), "gate"]) == 0


# dbt's own unit tests ------------------------------------------------------------

UNIT = """
unit_tests:
- name: suspected_bug
  model: {model}
  given: [{{input: ref('stg_orders'), rows: [{{ordered_on: 2026-01-01}}]}}]
  expect: {{rows: [{{ordered_on: 2026-01-02}}]}}
"""


@pytest.mark.parametrize("tests", ["with", "after"])
def test_a_build_may_leave_out_the_unit_tests(landed, capsys, tests) -> None:
    settings(landed, tests=tests, report_only="report")
    landed.write("transform/models/intermediate/days.sql", REPORT.partition("}} ")[2])
    landed.write("transform/models/intermediate/changes.sql", REPORT)
    landed.write("transform/models/intermediate/units.yml", UNIT.format(model="days"))
    with pytest.raises(BuildFailed, match="suspected_bug"):
        build(landed.project)
    also = UNIT.format(model="changes").replace("suspected", "reported")
    landed.write("transform/models/intermediate/reported.yml", also)
    settings(landed, unit_tests=False)
    lake = landed.project.lake()
    assert main(["--root", str(landed.root), "build"]) == 0
    assert "2 unit tests of dbt were left out (build.unit_tests)" in capsys.readouterr().out
    made = run.read_manifest(lake, served(landed))
    assert made.unit_tests_left_out == ("reported_bug", "suspected_bug")
    assert release.read_records(lake / "builds" / release.RUNS)[-1]["unit_tests_left_out"] == 2
    for results in (lake / f"builds/{made.build_id}").glob("dbt*/run_results.json"):
        assert "unit_test." not in results.read_text()
    # The setting is part of what a build is, and no test that is left out can be asked for.
    settings(landed, servable_if=["suspected_bug"])
    with pytest.raises(BuildFailed, match="names suspected_bug, which is no test") as refused:
        build(landed.project)
    assert json.loads(_read(refused.value))["verdict"]["unit_tests_left_out"]


# Tests that must have passed ---------------------------------------------------

VERDICTS = """{{ config(severity='warn' if var('off', false) else 'error') }}
select * from {{ ref('stg_orders') }} where {{ var('off', false) }} or amount < 0"""


def test_a_build_is_not_served_before_the_named_tests_passed(landed, capsys) -> None:
    settings(landed, servable_if=["verdicts"])
    with pytest.raises(BuildFailed, match="names verdicts, which is no test"):
        build(landed.project)
    singular(landed, "verdicts", VERDICTS)
    good = build(landed.project).build_id
    assert served(landed) == good and run.read_manifest(landed.project.lake(), good).servable == {
        "verdicts": "pass"
    }
    landed.edit("transform/dbt_project.yml", lambda d: d.update(vars={"off": True}))
    with pytest.raises(BuildHeld, match=r"before these tests pass: verdicts \(warn\)") as held:
        build(landed.project)
    assert served(landed) == good
    # No way round it but by its name, which the log keeps.
    back = ["--root", str(landed.root), "rollback", held.value.build_id, "--reason", "a look"]
    assert main(back) == 1 and "verdicts (warn)" in capsys.readouterr().err
    assert main([*back, "--without", "verdict"]) == 1
    assert main([*back, "--without", "verdicts"]) == 0
    assert log(landed)[-1]["without"] == {"verdicts": "warn"}


@pytest.mark.parametrize("asked_first", [True, False])
def test_a_draft_is_served_without_a_test_by_the_command_it_is_told(
    landed, capsys, asked_first
) -> None:
    root = ["--root", str(landed.root)]
    settings(landed, servable_if=["verdicts"])
    singular(landed, "verdicts", "{{ config(severity='warn') }} select 1 as x")
    draft = build(landed.project, draft="a look").build_id
    said = f"covenant rollback {draft} --without verdicts --reason WHY"
    if asked_first:
        assert main([*root, "serve", draft, "--reason", "x"]) == 1
        assert said in capsys.readouterr().err
        assert main([*root, "rollback", draft, "--reason", "x"]) == 1
        assert "--without TEST" in capsys.readouterr().err
    assert main([*root, *said.replace("WHY", "x").split()[1:]]) == 0
    assert served(landed) == draft and log(landed)[-1]["without"] == {"verdicts": "warn"}


def test_a_draft_that_was_taken_back_before_is_served_by_the_command_it_is_told(
    built, capsys
) -> None:
    """Another build with the tables of one that was rolled back."""
    root, first = ["--root", str(built.root)], served(built)
    land(built, HEADER + row("9001", day="2026-03-01"), "2026-03")
    build(built.project)
    assert main([*root, "rollback", first, "--reason", "wrong"]) == 0
    built.edit("transform/dbt_project.yml", lambda d: d.update(version="9.9.9"))
    draft = build(built.project, draft="a look").build_id
    capsys.readouterr()
    assert main([*root, "serve", draft, "--reason", "x"]) == 1
    assert f"covenant rollback {draft} --reason WHY" in capsys.readouterr().err
    assert main([*root, "rollback", draft, "--reason", "x"]) == 0 and served(built) == draft


def test_what_the_project_asks_for_later_holds_for_older_builds_too(built) -> None:
    first = served(built)
    land(built, HEADER + row("9001"), "2026-02")
    build(built.project)
    settings(built, servable_if=["verdicts"])
    lake = built.project.lake()
    with pytest.raises(ValueError, match="verdicts .not asked for when it was built"):
        run.rollback(lake, first, "back", asked=["verdicts"])
    assert run.rollback(lake, first, "back").build_id == first


# Drafts --------------------------------------------------------------------------


def test_a_draft_is_looked_at_before_it_is_served(built, capsys) -> None:
    first, root = served(built), ["--root", str(built.root)]
    land(built, HEADER + row("9001"), "2026-02")
    assert main([*root, "build", "--draft", "new shops"]) == 0
    draft = re.search(r"draft (build-\w+)", capsys.readouterr().out)[1]
    assert served(built) == first and log(built)[-1]["action"] == "draft"
    lake = built.project.lake()
    assert json.loads((lake / f"builds/{draft}/diff.json").read_text())["old"] == first
    # It is never gone back to, as nobody was served it.
    assert main([*root, "rollback", draft, "--reason", "x"]) == 1
    assert "is a draft that was never served" in capsys.readouterr().err
    assert main([*root, "serve", first, "--reason", "x"]) == 0  # there already
    assert main([*root, "serve", draft, "--reason", "looks right"]) == 0
    assert served(built) == draft
    assert (log(built)[-1]["action"], log(built)[-1]["from"]) == ("serve_draft", first)
    assert log(built)[-1]["reason"].startswith("looks right [passed its tests")
    entries = len(log(built))
    assert main([*root, "serve", draft, "--reason", "the upload broke off"]) == 0
    assert len(log(built)) == entries
    assert main([*root, "rollback", first, "--reason", "it was not"]) == 0
    assert main([*root, "serve", draft, "--reason", "again"]) == 1
    assert "is no draft" in capsys.readouterr().err


def test_a_draft_is_refused_once_another_build_is_in_use(built) -> None:
    land(built, HEADER + row("9001"), "2026-02")
    draft = build(built.project, draft="a look").build_id
    land(built, HEADER + row("9002"), "2026-03")
    newer = build(built.project).build_id
    with pytest.raises(ValueError, match="is in use now"):
        run.serve(built.project, draft, "fine")
    assert served(built) == newer
    # Built again without --draft it is a build as any other.
    assert not release.is_draft(built.project.lake() / "builds", newer)


def test_a_draft_that_is_no_first_is_gone_back_to(built, capsys) -> None:
    root, first = ["--root", str(built.root)], served(built)
    for n in (1, 2):
        land(built, HEADER + row(f"900{n}", day=f"2026-03-0{n}"), f"2026-0{n + 2}")
        build(built.project)
    release.draft(built.project.lake() / "builds", first, "looked at once more")
    assert main([*root, "serve", first, "--reason", "x"]) == 1
    assert f"covenant rollback {first} --reason WHY" in capsys.readouterr().err
    assert main([*root, "rollback", first, "--reason", "x"]) == 0 and served(built) == first


def test_a_draft_that_lost_rows_waits_for_the_owner_as_any_build(built) -> None:
    lines = built.sample.splitlines(keepends=True)
    first = served(built)
    land(built, b"".join(lines[:55]))
    draft = build(built.project, draft="fewer").build_id
    with pytest.raises(BuildHeld, match=f"covenant serve {draft} --accept-shrink --reason WHY"):
        run.serve(built.project, draft, "fine")
    assert served(built) == first
    run.serve(built.project, draft, "the shop closed", accept_shrink=True)
    assert served(built) == draft and log(built)[-1]["action"] == "accept_shrink"
    with pytest.raises(ValueError, match="a draft is made with a reason"):
        build(built.project, draft=" ")


# What a table may lose -----------------------------------------------------------


@pytest.mark.parametrize(
    ("limit", "passes"),
    [("60%", True), (100, True), ("not judged", True), ("5%", False), (0, False)],
)
def test_a_contract_says_what_its_table_may_lose(built, limit, passes) -> None:
    def allow(contract) -> None:
        given = {"limit": limit, "reason": "a window that rolls on"}
        for name in ("mayLose", "mayChange"):
            custom(contract["schema"][0], name, given)

    built.edit(PER_DAY, allow)
    built.sync()
    build(built.project)
    lines = built.sample.splitlines(keepends=True)
    land(built, b"".join(lines[:55]))
    if passes:
        made = build(built.project).build_id
        assert served(built) == made
        said = log(built)[-1]["reason"]
        assert "its contract allows" in said and "a window that rolls on" in said
    else:
        with pytest.raises(BuildHeld, match="where its contract allows (5%|0 rows)"):
            build(built.project)


def test_an_empty_table_is_held_whatever_its_contract_allows(built) -> None:
    changes = {"tables": {MART: {"rows": {"old": 9, "new": 0}, "past": {"gone": 9, "changed": 0}}}}
    built.edit(
        PER_DAY,
        lambda d: custom(
            d["schema"][0], "mayLose", {"limit": "not judged", "reason": "a window that rolls on"}
        ),
    )
    assert release.shrunk(changes, 0.01, run._allowed(built.tables)) == [
        f"{MART} lost 9 of 9 rows (100.0%)"
    ]


@pytest.mark.parametrize(
    "given",
    [{"limit": "5%"}, {"limit": "5%", "reason": " "}, {"limit": "120%", "reason": "x"},
     {"limit": -1, "reason": "x"}, {"limit": True, "reason": "x"}, "5%"],
)  # fmt: skip
def test_a_limit_without_a_reason_or_a_sense_is_refused(shop, given) -> None:
    shop.edit(PER_DAY, lambda d: custom(d["schema"][0], "mayLose", given))
    with pytest.raises(ValueError, match="mayLose gives a limit and a reason"):
        shop.tables  # noqa: B018 - reading them is what refuses


def test_a_limit_is_for_a_served_table(shop) -> None:
    given = {"limit": "5%", "reason": "x"}
    path = "contracts/models/int_orders.odcs.yaml"
    shop.edit(path, lambda d: custom(d["schema"][0], "mayLose", given))
    with pytest.raises(ValueError, match="mayLose is for a served table"):
        shop.tables  # noqa: B018


# What code a build ran -----------------------------------------------------------


def test_an_image_names_its_commit_and_its_own_code(landed, monkeypatch) -> None:
    def none(root, *args):
        raise OSError("no git here")

    monkeypatch.setattr(run, "git", none)
    monkeypatch.syspath_prepend(landed.root)
    landed.write("image_code/__init__.py", "A = 1")
    settings(landed, commit_from="SHOP_COMMIT", packages=["image_code"])
    monkeypatch.setenv("SHOP_COMMIT", "main")
    with pytest.raises(BuildFailed, match="SHOP_COMMIT.* holds no full git commit id"):
        build(landed.project)
    monkeypatch.setenv("SHOP_COMMIT", "a" * 40)
    first = build(landed.project)
    assert first.pinned["code"]["commit"] == "a" * 40
    landed.write("image_code/__init__.py", "A = 2")
    second = build(landed.project)
    assert first.build_id != second.build_id


# What may not be told ------------------------------------------------------------


@pytest.mark.parametrize("why", ["a private build", "a table that is never copied", "a source"])
def test_an_error_names_the_model_the_column_and_its_kind_and_no_value(landed, why, capfd) -> None:
    if why == "a private build":
        settings(landed, private=True)
    elif why == "a source":
        landed.edit("catalog/shop-orders.yaml", lambda d: d.update(access="private"))
    else:
        landed.edit(PER_DAY, lambda d: custom(d["schema"][0], "keepNoCopy", "names of people"))
    bad = "select cast(order_id as decimal(18, 2)) as score from {{ ref('stg_orders') }}"
    head = "{{ config(materialized='table') }} "
    landed.write("transform/models/intermediate/int_broken.sql", head + bad)
    singular(landed, "scored", f"select * from ({bad}) as s where score < 0")
    settings(landed, tests="after")
    capfd.readouterr()
    with pytest.raises(BuildFailed) as refused:
        build(landed.project)
    for node in ("int_broken", "scored"):
        assert f"{node}: Conversion Error in the column order_id" in str(refused.value)
    told = capfd.readouterr()
    builds = landed.project.lake() / "builds"
    (logs,) = builds.glob("*/logs")
    assert f"dbt's own words, which may repeat a value, are in {logs}" in str(refused.value)
    record = _read(refused.value)
    assert json.loads(record)["verdict"]["model_errors"][0]["message"].startswith("Conversion")
    for text in (
        str(refused.value),
        told.out,
        told.err,
        record,
        (builds / "runs.jsonl").read_text(),
    ):
        assert not re.search(r"\bA0\d\d\d", text)


@pytest.mark.parametrize(
    ("message", "told"),
    [
        ("Got 3 results, configured to fail if != 0", "Got 3 results, configured to fail if != 0"),
        (
            "Runtime Error in model int_x (models/int_x.sql)\n  Conversion Error: date field value "
            'out of range: "2026-13-01" when casting from source column day\n  \n  LINE 1: x',
            "Conversion Error in the column day",
        ),
        (
            'Constraint Error: Duplicate key "name: Ann" violates primary key constraint.',
            "Constraint Error in the column name",
        ),
        ("Constraint Error: NOT NULL constraint failed: t.n", "Constraint Error in the column t.n"),
        ("Invalid Input Error: Catalog Error of Ann", "Invalid Input Error"),
        ("Out of Range Error: Overflow in addition of INT32 (7 + 5)!", "Out of Range Error"),
        ("Compilation Error in model x\n  Ann is no number", "Compilation Error"),
        ("Compilation Error in model x\n  Ann Error", "Compilation Error"),
        (
            "Runtime Error in model x\n  Python model failed:\n  Binder Error: Ann",
            "Python model failed",
        ),
        (
            "IO Error: Could not write file /home/ann/x: No space left on device",
            "IO Error: the disk is full",
        ),
        ("IO Error: Cannot open file /home/ann/x", "IO Error"),
        (
            "Out of Memory Error: failed to offload data block of size 160.0 KiB",
            "Out of Memory Error: DuckDB's max_temp_directory_size was reached",
        ),
        (
            "Out of Memory Error: could not allocate block of size 256.0 KiB",
            "Out of Memory Error: the memory is full",
        ),
        ("Conversion Error: No space left on device", "Conversion Error"),
        ("Ann", "Unknown Error"),
        ("", ""),
        ('Binder Error: Referenced column "nope" not found', None),
    ],
)
def test_what_is_told_of_an_error(message, told) -> None:
    """What speaks of the SQL alone stays as it is."""
    assert without_values(message) == (message if told is None else told)
