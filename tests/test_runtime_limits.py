"""covenant's defaults stand in one shipped file (limits.py), and a repository's own values go on
as before."""

from pathlib import Path

import pytest
import yaml
from builds import land
from conftest import Shop

from covenant import limits
from covenant.build import release, run
from covenant.build.run import BuildHeld, build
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


OPENED = {"unit": "share", "from": 0.005, "to": 0.5, "evidence": "what the owner would take"}


def opened(shop: Shop, **more: dict) -> None:
    shop.edit(
        "covenant.yaml",
        lambda d: d.update(limits={"build.shrink_limit": OPENED, **more}),
    )


def revision(folder: Path, n: int, value: float = 0.4, **over: object) -> Path:
    entry = {"key": "build.shrink_limit", "value": value, "unit": "share", "evidence": "a test"}
    doc = {"schema": 1, "number": n, "by": "owner", "at": "2027-01-01T09:00:00Z"}
    doc |= {"reason": "a test", "limits": [entry]} | over
    path = folder / f"revision-{n}.yaml"
    path.write_text(yaml.safe_dump(doc))
    return path


def log(shop: Shop) -> list[dict]:
    return release.serving_log(shop.project.lake() / "builds")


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
