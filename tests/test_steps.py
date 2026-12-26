"""How a build runs and what it takes to be served: tests after all models, nodes that only
report, tests that must have passed, drafts, and what a contract lets its table lose. With real
dbt."""

import json
import re
from pathlib import Path

import pytest
from builds import HEADER, ask, land, row, served
from conftest import Shop, custom

from covenant.build import release, run
from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.cli import main

MART = "marts.fct_daily_sales"
PER_DAY = "contracts/models/fct_daily_sales.odcs.yaml"


def settings(shop: Shop, **given) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(build={**d.get("build", {}), **given}))


def singular(shop: Shop, name: str, sql: str) -> None:
    shop.write(f"transform/tests/{name}.sql", sql)


def log(shop: Shop) -> list[dict]:
    return release.serving_log(shop.project.lake() / "builds")


def _read(said: BuildFailed) -> str:
    return Path(re.search(r"Record: (\S+)", str(said))[1]).read_text()


@pytest.fixture
def landed(shop: Shop) -> Shop:
    land(shop, shop.sample)
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    return shop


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


# Tests that must have passed ---------------------------------------------------

VERDICTS = """{{ config(severity='warn' if var('off', false) else 'error') }}
select 1 as x where {{ var('off', false) }}"""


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
    landed.write("shop_code/__init__.py", "A = 1")
    settings(landed, commit_from="SHOP_COMMIT", packages=["shop_code"])
    monkeypatch.setenv("SHOP_COMMIT", "main")
    with pytest.raises(BuildFailed, match="SHOP_COMMIT.* holds no full git commit id"):
        build(landed.project)
    monkeypatch.setenv("SHOP_COMMIT", "a" * 40)
    first = build(landed.project)
    assert first.pinned["code"]["commit"] == "a" * 40
    landed.write("shop_code/__init__.py", "A = 2")
    second = build(landed.project)
    assert first.build_id != second.build_id
