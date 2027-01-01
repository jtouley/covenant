"""Cases that a limit's value has to get right, before it takes effect (limit_cases.py)."""

import re
from pathlib import Path

import pytest
import yaml
from builds import HEADER, land, log, opened, revision, row
from conftest import Shop

from covenant import limit_cases, limits
from covenant.build.run import BuildFailed, build
from covenant.cli import main

LOSS = {"limit": "build.shrink_limit", "name": "one-store", "expect": "held"}
LOSS |= {"rows": 10000, "gone": 300, "changed": 0, "from": "constructed"}
ORDINARY = {"limit": "build.shrink_limit", "name": "revisions", "expect": "passes"}
ORDINARY |= {"rows": 10000, "gone": 0, "changed": 40, "from": "constructed"}


def cases(shop: Shop, *given: dict) -> None:
    (shop.root / limit_cases.FILE).write_text(yaml.safe_dump({"schema": 1, "cases": list(given)}))


@pytest.mark.parametrize(
    ("value", "said"),
    [(0.02, None), (0.04, "lets through one-store"), (0.005, None), (0.003, "outside")],
)
def test_a_value_that_gets_a_case_wrong_is_refused(
    shop: Shop, tmp_path: Path, value: float, said: str | None
) -> None:
    opened(shop)
    cases(shop, LOSS, ORDINARY)
    path = revision(tmp_path, 1, value)
    if said is None:
        assert len(limits.read_revision(shop.project, path, None).cases) == 2
        return
    with pytest.raises(ValueError, match=said):
        limits.read_revision(shop.project, path, None)


def test_a_value_that_holds_an_ordinary_change_is_refused(shop: Shop, tmp_path: Path) -> None:
    opened(shop)
    cases(shop, LOSS, ORDINARY | {"changed": 250})
    with pytest.raises(ValueError, match="holds revisions, which has to pass"):
        limits.read_revision(shop.project, revision(tmp_path, 1, 0.02), None)


def test_each_limit_a_revision_sets_needs_a_case_on_both_sides(shop: Shop, tmp_path: Path) -> None:
    opened(shop)
    cases(shop, LOSS)
    with pytest.raises(ValueError, match="lacks a case"):
        limits.read_revision(shop.project, revision(tmp_path, 1, 0.02), None)


def test_a_withdrawn_case_judges_no_more(shop: Shop, tmp_path: Path) -> None:
    opened(shop)
    mark = {"by": "owner", "at": "2027-01-01", "reason": "the store really closed"}
    cases(shop, LOSS, ORDINARY, LOSS | {"name": "small", "gone": 150, "withdrawn": mark})
    assert len(limits.read_revision(shop.project, revision(tmp_path, 1, 0.02), None).cases) == 2
    assert limits.gone(shop.project, {"cases": ["build.shrink_limit/small"]}) == []
    cases(shop, LOSS, ORDINARY)
    assert limits.gone(shop.project, {"cases": ["build.shrink_limit/small"]}) == [
        "build.shrink_limit/small"
    ]


@pytest.mark.parametrize(
    ("case", "said"),
    [
        (LOSS | {"limit": "build.memory"}, "has no cases"),
        (LOSS | {"limit": "saves"}, "gives amount"),
        ({k: v for k, v in LOSS.items() if k != "changed"}, "gives rows, gone, changed"),
        (
            {**LOSS, "limit": "saves", "amount": 1, "rows": None, "gone": None, "changed": None},
            "no limit that covenant.yaml knows",
        ),
    ],
)
def test_a_case_that_says_too_little_is_refused(shop: Shop, case: dict, said: str) -> None:
    cases(shop, case)
    with pytest.raises(ValueError, match=said):
        limit_cases.load(shop.project)


@pytest.mark.parametrize(
    ("side", "amount", "expect"),
    [
        ("above", 61, "held"),
        ("above", 60, "passes"),
        ("below", 59, "held"),
        ("below", 60, "passes"),
    ],
)
def test_a_limit_of_the_projects_own_holds_on_its_side(
    shop: Shop, side: str, amount: int, expect: str
) -> None:
    own = {"unit": "saves", "from": 1, "to": 600, "default": 60, "holds": side, "evidence": "why"}
    shop.edit("covenant.yaml", lambda d: d.update(limits={"saves": own}))
    cases(shop, {"limit": "saves", "name": "n", "expect": expect, "amount": amount, "from": "made"})
    assert limits.resolve(shop.project, shop.root / "none")[0].values["saves"] == 60


def test_covenants_own_defaults_get_the_examples_of_the_docs_right(shop: Shop) -> None:
    page = (Path(__file__).parents[1] / "docs/limits.md").read_text()
    *_, example = [b for b in re.findall(r"```yaml\n(.*?)```", page, re.S) if "cases:" in b]
    (shop.root / limit_cases.FILE).write_text(example)
    found = limit_cases.load(shop.project)
    values = {"build.shrink_limit": 0.01, "build.fill_limit": 0.25, "build.time_limit_s": 7200.0}
    assert limit_cases.wrong(shop.project, values, found) == []
    assert limits.declared(shop.project).values["build.shrink_limit"] == 0.01


def test_a_refused_value_leaves_the_old_one_in_a_whole_build(
    built: Shop, tmp_path: Path, capsys
) -> None:
    opened(built)
    cases(built, LOSS, ORDINARY)
    build(built.project, limits_file=revision(tmp_path, 1, 0.02))
    land(built, HEADER + row("9001", day="2026-03-01"), "2026-02")
    build(built.project, limits_file=revision(tmp_path, 2, 0.4))
    assert "lets through one-store" in capsys.readouterr().err
    assert log(built)[-1]["limits"]["values"]["build.shrink_limit"] == 0.02
    assert (
        main(["--root", str(built.root), "limits", "check", str(revision(tmp_path, 3, 0.4))]) == 1
    )
    assert (
        main(["--root", str(built.root), "limits", "check", str(revision(tmp_path, 3, 0.015))]) == 0
    )
    # A case added since, which the value in use gets wrong, stops the next build.
    cases(built, LOSS, ORDINARY, LOSS | {"name": "smaller", "gone": 150})
    with pytest.raises(BuildFailed, match="lets through smaller"):
        build(built.project)


OWN = Path(__file__).with_name("limits_cases.yaml")
# Of each default with a value, one that is wrong on each side of it.
WRONG = {
    "build.shrink_limit": (0.5, 0.001),
    "build.fill_limit": (0.9, 0.05),
    "build.fewest_missing": (100, 2),
    "ingest.row_drop_refuse_fraction": (0.1, 0.9),
    "ingest.crawl.time_limit_s": (172800, 3600),
    "ingest.crawl.resume_within_s": (86400, 60),
}


def test_every_default_of_covenant_has_cases_that_a_wrong_value_fails(shop: Shop) -> None:
    found = limit_cases.parse(OWN)
    shipped = {key: one.value for key, one in limits.read_defaults(limits.SHIPPED).items()}
    assert set(WRONG) == {key for key, value in shipped.items() if value is not None}
    assert limit_cases.lacking(list(WRONG), found) == []
    assert limit_cases.wrong(shop.project, shipped, found) == []
    for key, values in WRONG.items():
        for value in values:
            assert limit_cases.wrong(shop.project, {key: value}, found), (key, value)


def test_a_fill_case_is_judged_with_the_count_that_is_published_beside_it(shop: Shop) -> None:
    values = {"build.fill_limit": 0.25, "build.fewest_missing": 500}
    said = limit_cases.wrong(shop.project, values, limit_cases.parse(OWN))
    assert any("build.fill_limit 0.25 lets through half-a-column" in one for one in said), said
