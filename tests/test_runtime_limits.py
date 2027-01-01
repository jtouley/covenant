"""covenant's defaults stand in one shipped file (limits.py), and a repository's own values go on
as before."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from builds import HEADER, OPENED, land, log, opened, revision, row
from conftest import Shop, custom
from models import made_and_left, table

from covenant import limits
from covenant.build import decided, release, run
from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.cli import main
from covenant.files import read_records
from covenant.project import Build, Ingest

LINE = "- {key: build.shrink_limit, value: 0.01, unit: share, from: 0, to: 1, evidence: why}\n"


def test_the_defaults_are_those_of_the_shipped_file(monkeypatch, tmp_path) -> None:
    assert (Build().shrink_limit, Build().fill_limit, Build().time_limit_s) == (0.01, 0.25, None)
    assert Ingest().row_drop_refuse_fraction == 0.5
    other = tmp_path / "limits.yaml"
    other.write_text(limits.SHIPPED.read_text().replace("value: 0.01", "value: 0.03"))
    monkeypatch.setattr(limits, "SHIPPED", other)
    assert Build().shrink_limit == 0.03
    assert Build(shrink_limit=0.2).shrink_limit == 0.2


@pytest.mark.parametrize(
    ("lines", "said"),
    [
        (LINE.replace("value: 0.01", "value: 2"), "build.shrink_limit: 2.0 is outside 0.0 to 1.0"),
        (LINE.replace(", evidence: why", ""), "evidence"),
        (LINE.replace("unit: share", "unit: share, note: x"), "note"),
        (LINE + LINE, "build.shrink_limit is given twice"),
    ],
)
def test_a_file_of_defaults_that_is_not_sound_is_refused(tmp_path, lines: str, said: str) -> None:
    path = tmp_path / "limits.yaml"
    path.write_text("schema: 1\nlimits:\n" + lines)
    with pytest.raises(ValueError, match=said):
        limits.read_defaults(path)


@pytest.mark.parametrize(
    ("config", "said"),
    [
        ({"lint.complexity": OPENED}, "lint.complexity can't be opened"),
        ({"build.shrink_limit": OPENED | {"from": 0}}, "neither end included"),
        ({"build.shrink_limit": OPENED | {"unit": "rows"}}, "is a share between"),
        ({"build.shrink_limit": OPENED | {"default": 0.1}}, "has its default in build"),
        ({"build.shrink_limit": OPENED | {"from": 0.02}}, "is 0.01, outside 0.02 to 0.5"),
        ({"saves_a_minute": OPENED | {"default": 2}}, "the default 2 is outside its range"),
    ],
)
def test_what_can_not_be_opened_is_refused(shop: Shop, config: dict, said: str) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(limits=config))
    with pytest.raises(ValueError, match=said):
        _ = shop.project


WIDE = {"key": "build.shrink_limit", "value": 0.6, "unit": "share", "evidence": "a test"}


@pytest.mark.parametrize(
    ("over", "said"),
    [
        ({"limits": []}, None),
        ({"number": 0}, "number"),
        ({"limits": [{"key": "build.fill_limit", "default": True}]}, "is not opened"),
        ({"limits": [{"key": "build.shrink_limit", "value": 0.4}]}, "give value, unit"),
        (
            {"limits": [WIDE]},
            "outside 0.005 to 0.5",
        ),
    ],
)
def test_a_revision_is_taken_whole_or_not_at_all(
    shop: Shop, tmp_path: Path, over: dict, said: str | None
) -> None:
    opened(shop)
    path = revision(tmp_path, 1, **over)
    if said is None:
        used = limits.read_revision(shop.project, path, None)
        assert used.values["build.shrink_limit"] == 0.01
        return
    with pytest.raises(ValueError, match=said):
        limits.read_revision(shop.project, path, None)


def test_a_published_value_stays_when_the_file_is_missing_or_refused(
    shop: Shop, tmp_path: Path
) -> None:
    opened(shop)
    builds = shop.project.lake() / "builds"
    builds.mkdir(parents=True)
    with pytest.raises(ValueError, match="nothing stays"):
        limits.resolve(shop.project, builds, tmp_path / "none.yaml")
    assert limits.resolve(shop.project, builds)[0].origin["build.shrink_limit"] == "default"
    used = limits.read_revision(shop.project, revision(tmp_path, 3), None)
    release.draft(builds, "build-" + "a" * 64, "a look", limits=used.record())
    for file, why in (
        (None, ""),
        (tmp_path / "none.yaml", "can't be read"),
        (revision(tmp_path, 2, 0.1), "older than 3"),
        (revision(tmp_path, 4, limits=[]), "had a published value"),
        (revision(tmp_path, 3, 0.2), "other content"),
    ):
        found, refused = limits.resolve(shop.project, builds, file)
        assert found.values["build.shrink_limit"] == 0.4 and why in refused
    back = [{"key": "build.shrink_limit", "default": True}]
    found, refused = limits.resolve(shop.project, builds, revision(tmp_path, 5, limits=back))
    assert (found.values["build.shrink_limit"], refused) == (0.01, "")
    shop.edit("covenant.yaml", lambda d: d["limits"]["build.shrink_limit"].update(to=0.3))
    with pytest.raises(ValueError, match="revision 3: build.shrink_limit: 0.4 is outside"):
        limits.resolve(shop.project, builds)


def test_a_held_build_is_served_under_a_new_value_without_another_run(
    built: Shop, tmp_path: Path
) -> None:
    opened(built)
    build(built.project)
    first = log(built)[-1]
    assert first["limits"]["from"]["build.shrink_limit"] == "default"
    land(built, b"".join(built.sample.splitlines(keepends=True)[:55]))
    with pytest.raises(BuildHeld):
        build(built.project)
    held = log(built)[-1]
    assert held["limits"]["values"]["build.shrink_limit"] == 0.01
    runs = read_records(built.project.lake() / "builds" / release.RUNS)
    assert runs[-1]["limits"] == held["limits"]
    manifest = build(built.project, limits_file=revision(tmp_path, 1))
    assert manifest.build_id == held["build_id"]
    assert len(read_records(built.project.lake() / "builds" / release.RUNS)) == len(runs)
    served = log(built)[-1]
    assert (served["action"], served["to"]) == ("serve", manifest.build_id)
    assert served["limits"]["revision"]["number"] == 1
    assert served["limits"]["from"]["build.shrink_limit"] == "revision"


def test_a_draft_is_judged_by_the_values_of_its_own_entry(built: Shop, tmp_path: Path) -> None:
    opened(built)
    land(built, b"".join(built.sample.splitlines(keepends=True)[:55]))
    loose = revision(tmp_path, 1)
    draft = build(built.project, draft="fewer rows", limits_file=loose).build_id
    # A tighter revision was published since, beside another build.
    tight = limits.read_revision(built.project, revision(tmp_path, 2, 0.01), None)
    builds = built.project.lake() / "builds"
    release.draft(builds, "build-" + "a" * 64, "another", limits=tight.record())
    run.serve(built.project, draft, "looks right")
    assert log(built)[-1]["limits"]["values"]["build.shrink_limit"] == 0.4
    assert log(built)[-1]["to"] == draft


MAY_LEAVE = {"unit": "names", "from": 1, "to": 100, "default": 1, "evidence": "why these"}
MAY_LEAVE_CASES = """
  - {limit: may_leave, name: a-list-gone-wrong, expect: held, amount: 50, from: test}
  - {limit: may_leave, name: one-request, expect: passes, amount: 1, from: test}
"""


def taken_out_shop(shop: Shop) -> list[bytes]:
    """A served table that excuses the rows of whoever asked to be left out, as many as a setting
    says; and the orders of two makers, each of whom may be the one who asks."""
    made_and_left(shop)
    given = {"list": "int_left", "on": {"maker": "maker"}, "names": "$may_leave", "reason": "asked"}
    table(shop, "fct_made", {"order_id": "VARCHAR!", "maker": "VARCHAR*"}, source="int_made",
          layer="marts", takenOut=given,
          matching=[{"model": "int_left", "on": {"maker": "maker"}, "rows": "drop"}])  # fmt: skip
    shop.edit("covenant.yaml", lambda d: d.update(
        settings={"may_leave": {"type": "INTEGER"}}, limits={"may_leave": MAY_LEAVE}))  # fmt: skip
    (shop.root / "limits_cases.yaml").write_text("schema: 1\ncases:" + MAY_LEAVE_CASES)
    day = "contracts/models/fct_daily_sales.odcs.yaml"
    shop.edit(day, lambda d: custom(d, "mayChange", {"limit": "not judged", "reason": "one day"}))
    port = {"name": "fct_made", "version": "1.0.0", "contractId": "fct_made"}
    shop.edit("products/sales.odps.yaml", lambda d: d["outputPorts"].append(port))
    shop.sync()
    return [row(f"{m}-{n}") for m, many in (("big", 60), ("b", 140)) for n in range(many)]


def may_leave(folder: Path, n: int, value: float) -> Path:
    entry = {"key": "may_leave", "value": value, "unit": "names", "evidence": "a test"}
    return revision(folder, n, limits=[entry])


def test_a_revision_gives_a_build_the_setting_that_takenout_reads(
    shop: Shop, tmp_path: Path
) -> None:
    orders = taken_out_shop(shop)
    land(shop, HEADER + b"".join([*orders, row("c-1")]))
    build(shop.project)
    # Two makers ask to be left out, so both lose their rows, and one may be excused.
    land(shop, HEADER + b"".join([*orders[60:], row("big-left"), row("c-left")]))
    with pytest.raises(BuildHeld):
        build(shop.project)
    held = log(shop)[-1]
    assert (held["limits"]["values"]["may_leave"], held["limits"]["from"]["may_leave"]) == (
        1,
        "default",
    )
    manifest = build(shop.project, limits_file=may_leave(tmp_path, 1, 2))
    served = log(shop)[-1]
    assert served["to"] == manifest.build_id != held["build_id"]  # dbt was given another value
    assert (served["limits"]["values"]["may_leave"], served["limits"]["from"]["may_leave"]) == (
        2,
        "revision",
    )
    assert manifest.pinned["published"] == {"vars": {"may_leave": 2}}
    build(shop.project, limits_file=may_leave(tmp_path, 2, 60))  # lets 50 through: 2 stays
    assert log(shop)[-1]["limits"]["values"]["may_leave"] == 2


def test_a_setting_that_is_opened_has_one_value_only(shop: Shop) -> None:
    taken_out_shop(shop)
    land(shop, HEADER + b"".join([row("big-1")]))
    shop.edit("transform/dbt_project.yml", lambda d: d.update(vars={"may_leave": 3}))
    with pytest.raises(BuildFailed, match="may_leave: its value is published"):
        build(shop.project)


@pytest.mark.parametrize(
    ("kind", "opened_as", "said"),
    [
        ("DATE", MAY_LEAVE, "holds no number"),
        ("INTEGER", {k: v for k, v in MAY_LEAVE.items() if k != "default"}, "needs a default"),
        ("INTEGER", MAY_LEAVE | {"default": 1.5}, "a whole number"),
    ],
)
def test_a_setting_that_cannot_be_opened(shop: Shop, kind: str, opened_as: dict, said: str) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(
        settings={"may_leave": {"type": kind}}, limits={"may_leave": opened_as}))  # fmt: skip
    with pytest.raises(ValueError, match=said):
        _ = shop.project


def test_a_published_setting_has_to_be_whole(shop: Shop, tmp_path: Path) -> None:
    taken_out_shop(shop)
    with pytest.raises(ValueError, match="a whole number"):
        limits.read_revision(shop.project, may_leave(tmp_path, 1, 1.5), None)


def test_an_incremental_table_counts_a_published_setting() -> None:
    deciding = decided.Deciding.__new__(decided.Deciding)
    deciding.vars = {}
    asks = [SimpleNamespace(any_variable=False, variables={("n",)}, environment=set())]
    found = []
    for n in (2, 3):
        deciding.pinned = {"environment": {}, "published": {"vars": {"n": n}}}
        found.append(deciding._variables(asks))
    assert found[0] != found[1] and [len(one) for one in found] == [1, 1]


DROP = "ingest.row_drop_refuse_fraction"
DROP_CASES = """schema: 1
cases:
  - {limit: ingest.row_drop_refuse_fraction, name: cut-off, expect: held, rows: 100,
     rows_after: 20, from: test}
  - {limit: ingest.row_drop_refuse_fraction, name: revised, expect: passes, rows: 100,
     rows_after: 90, from: test}
"""


def dropped(folder: Path, n: int, value: float) -> Path:
    entry = {"key": DROP, "value": value, "unit": "share", "evidence": "a test"}
    return revision(folder, n, limits=[entry])


def test_a_load_is_refused_or_taken_by_the_published_row_drop(
    shop: Shop, tmp_path: Path, capsys
) -> None:
    opening = {"unit": "share", "from": 0.1, "to": 0.9, "evidence": "why these"}
    shop.edit("covenant.yaml", lambda d: d.update(limits={DROP: opening}))
    (shop.root / "limits_cases.yaml").write_text(DROP_CASES)
    rows = [row(f"A-{n}") for n in range(10)]
    land(shop, HEADER + b"".join(rows))
    with pytest.raises(ValueError, match="rows may be missing"):
        land(shop, HEADER + b"".join(rows[:4]))
    (tmp_path / "smaller.csv").write_bytes(HEADER + b"".join(rows[:4]))
    ingest = ["--root", str(shop.root), "ingest", "shop-orders", "2026-01"]
    ingest += ["--file", str(tmp_path / "smaller.csv")]
    assert main([*ingest, "--limits", str(dropped(tmp_path, 1, 0.15))]) == 1
    assert "lets through cut-off" in capsys.readouterr().err  # nothing published: nothing stays
    assert main([*ingest, "--limits", str(dropped(tmp_path, 2, 0.3))]) == 0
    assert "row_drop_refuse_fraction 0.3 (revision 2 by owner)" in capsys.readouterr().err
    # Without the file, the published value stays: 2 of 4 rows is over 0.3.
    assert land(shop, HEADER + b"".join(rows[:2])).limits["values"][DROP] == 0.3


def test_the_limits_of_a_crawl_can_be_published(shop: Shop, tmp_path: Path) -> None:
    key = "ingest.crawl.time_limit_s"
    opening = {"unit": "s", "from": 600, "to": 36000, "evidence": "why these"}
    shop.edit("covenant.yaml", lambda d: d.update(limits={key: opening}))
    (shop.root / "limits_cases.yaml").write_text(
        f"schema: 1\ncases:\n  - {{limit: {key}, name: a-day, expect: held, seconds: 86400, "
        f"from: test}}\n  - {{limit: {key}, name: ten-minutes, expect: passes, seconds: 600, "
        "from: test}\n"
    )
    assert Ingest().crawl.time_limit_s == 18000
    entry = {"key": key, "value": 900, "unit": "s", "evidence": "a test"}
    path = revision(tmp_path, 1, limits=[entry])
    loaded = limits.for_loads(shop.project, shop.project.lake(), "shop-orders", path)
    assert loaded.config.ingest.crawl.time_limit_s == 900
    assert loaded.config.ingest.crawl.resume_within_s == 3600
    assert shop.project.config.ingest.crawl.time_limit_s == 18000
