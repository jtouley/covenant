"""What is kept of earlier builds and who may read it: going back on a machine that starts empty,
exports for a project's own readers, releases from before covenant, and files read at a store. With
real dbt."""

import json
import shutil
from contextlib import nullcontext
from datetime import UTC, date, datetime
from tempfile import mkdtemp

import duckdb
import httpx2
import pyarrow.parquet
import pytest
import yaml
from builds import HEADER, KEPT, SERVED, ask, land, pushed, row, served, tables_there
from conftest import Api, Shop, columns, custom
from models import table

from covenant.build import kept, release, run
from covenant.build.adopt import adopt
from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.build.staged import Staged, prepare
from covenant.cli import main
from covenant.files import append_record, read_records
from covenant.lake import exports, fixed, remote
from covenant.lake.huggingface import HuggingFace
from covenant.lake.remote import RemoteError, Unsteady
from covenant.status import lines

MART = "contracts/models/fct_daily_sales.odcs.yaml"
TABLE = "marts.fct_daily_sales"


@pytest.fixture
def kept_store(built, monkeypatch) -> HuggingFace:
    """The store behind `remote:`, with one dataset that keeps the served tables."""
    there = HuggingFace(Api())
    monkeypatch.setattr(remote, "open_store", lambda config: there)
    monkeypatch.setattr(remote, "WAITS_S", (0, 0))
    config = {"store": "huggingface", "datasets": {"shop-lake-served": {"served": True}}}
    built.edit("covenant.yaml", lambda d: d.update(remote=config))
    return there


def exporting(shop: Shop, *given: dict) -> None:
    def change(d) -> None:
        d["remote"]["datasets"]["shop-lake-served"]["exports"] = list(given)

    shop.edit("covenant.yaml", change)


def covenant(shop: Shop, *args: str) -> int:
    return main(["--root", str(shop.root), *args])


def log(shop: Shop) -> list[dict]:
    return release.serving_log(shop.project.lake() / "builds")


def status(shop: Shop) -> list[str]:
    return lines(shop.project, date(2026, 3, 1))


def weeks(shop: Shop, n: int) -> list[str]:
    """The builds of n weeks, each pushed, with the one in use last."""
    made = [served(shop)]
    assert covenant(shop, "push") == 0
    for week in range(1, n):
        land(shop, HEADER + row(f"W{week}", day=f"2026-03-0{week}"), f"2026-0{week + 2}")
        made.append(build(shop.project).build_id)
        assert covenant(shop, "push") == 0
    return made


# Going back ---------------------------------------------------------------------


def test_a_machine_that_starts_empty_goes_back_to_the_build_before(
    built, kept_store, tmp_path, monkeypatch, capsys
) -> None:
    first, second, third = weeks(built, 3)
    rows = {}
    for build_id in (first, second, third):
        file = built.project.lake() / "builds" / build_id / "warehouse.duckdb"
        with duckdb.connect(str(file), read_only=True) as con:
            rows[build_id] = con.execute(f"select count(*) from {TABLE}").fetchall()
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    assert covenant(built, "pull") == 0 and served(built) == third
    assert covenant(built, "rollback", "previous", "--reason", "x") == 1
    assert f"covenant pull --build {second}" in capsys.readouterr().err
    assert covenant(built, "pull", "--build", "previous") == 0
    assert served(built) == third  # it is only here to go back to
    assert covenant(built, "rollback", "previous", "--reason", "a bad week") == 0
    assert served(built) == second and covenant(built, "push") == 0
    # Before that comes the first; the one that was taken back is no candidate.
    assert covenant(built, "pull", "--build", "previous") == 0
    assert covenant(built, "rollback", "previous", "--reason", "that one too") == 0
    assert served(built) == first and covenant(built, "push") == 0
    assert covenant(built, "rollback", "previous", "--reason", "x") == 1
    assert "no build was in use before this one" in capsys.readouterr().err
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "another"))
    assert covenant(built, "pull") == 0 and served(built) == first
    copy = tmp_path / f"another/builds/{first}/served.duckdb"
    with duckdb.connect(str(copy), read_only=True) as con:
        assert con.execute(f"select count(*) from {TABLE}").fetchall() == rows[first]


def test_a_lake_with_runs_of_its_own_gets_those_of_the_dataset_too(
    built, kept_store, tmp_path, monkeypatch
) -> None:
    """A band over builds is held against them. A build that failed here had left a log of runs."""
    weeks(built, 2)
    there = read_records(built.project.lake() / "builds/runs.jsonl")
    failed = {"at": "2026-01-01T00:00:00+00:00", "build_id": "build-x", "outcome": "failed"}
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "another"))
    append_record(tmp_path / "another/builds/runs.jsonl", failed)
    assert covenant(built, "pull") == 0
    assert read_records(tmp_path / "another/builds/runs.jsonl") == [failed, *there]


def test_the_build_before_is_the_one_that_was_in_use_last(built, kept_store, capsys) -> None:
    built.edit("covenant.yaml", lambda d: d["build"].update(shrink_limit=0.5))
    first = build(built.project).build_id
    bad = land(built, HEADER + row("BAD", day="2026-03-01"), "2026-03")
    second = build(built.project).build_id
    why = ("--reject", bad.dataset_version, "--reason", "a bad file")
    assert covenant(built, "ingest", "shop-orders", *why) == 0
    assert build(built.project).build_id == first == served(built)  # as it was before that file
    land(built, HEADER + row("C1", day="2026-04-01"), "2026-04")
    third = build(built.project).build_id
    assert release.earlier(built.project.lake() / "builds")[:2] == [first, second]
    assert covenant(built, "rollback", "previous", "--reason", "x") == 0 and served(built) == first
    # Where the one before holds that file, it is passed over.
    assert covenant(built, "rollback", second, "--reason", "after all") == 0
    assert covenant(built, "rollback", third, "--reason", "no") == 0
    capsys.readouterr()
    assert covenant(built, "rollback", "previous", "--reason", "x") == 0 and served(built) == first
    said = f"Passed over: {second}, with a file of shop-orders that was set aside since"
    assert said in capsys.readouterr().err


def test_a_build_that_was_never_pushed_is_passed_over(
    built, kept_store, tmp_path, monkeypatch, capsys
) -> None:
    (first,) = weeks(built, 1)
    made = []
    for n in (1, 2):
        land(built, HEADER + row(f"W{n}", day=f"2026-03-0{n}"), f"2026-0{n + 2}")
        made.append(build(built.project).build_id)
    assert covenant(built, "push") == 0
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    capsys.readouterr()
    # On a lake without a build it first brings the one in use, and with it the log.
    assert covenant(built, "pull", "--build", "previous") == 0
    said = capsys.readouterr()
    assert f"Passed over: {made[0]}, of which no copy is kept" in said.err
    assert f"Here to go back to: {first}" in said.out and served(built) == made[1]
    assert covenant(built, "rollback", "previous", "--reason", "x") == 1
    assert "and then covenant rollback with that id" in capsys.readouterr().err
    assert covenant(built, "rollback", first, "--reason", "x") == 0
    assert covenant(built, "pull", "--build", made[0]) == 1
    assert f"the dataset keeps no copy of {made[0]}" in capsys.readouterr().err


@pytest.mark.parametrize("after", ["dbt/manifest.json", ".parquet"])
def test_a_pull_that_was_killed_is_mended_by_the_next(
    built, kept_store, tmp_path, monkeypatch, after
) -> None:
    first, second = weeks(built, 2)
    lake, real = tmp_path / "empty", kept_store.api.hf_hub_download
    monkeypatch.setenv("COVENANT_LAKE", str(lake))

    class Killed(BaseException):
        """Nothing that stands after it runs, as where the process is killed."""

    def dies(repo, name, **kw):
        if name.endswith(after):
            raise Killed
        return real(repo, name, **kw)

    monkeypatch.setattr(remote, "TemporaryDirectory", lambda **kw: nullcontext(mkdtemp(**kw)))
    for args, wanted in (((), second), (("--build", first), first)):
        monkeypatch.setattr(kept_store.api, "hf_hub_download", dies)
        with pytest.raises(Killed):
            covenant(built, "pull", *args)
        assert not (lake / "builds" / wanted).exists()
        monkeypatch.setattr(kept_store.api, "hf_hub_download", real)
        assert covenant(built, "pull", *args) == 0
        assert (lake / "builds" / wanted / "served.duckdb").is_file()
    # What an older covenant left of such a pull is no build either.
    (lake / "builds" / first / "served.duckdb").unlink()
    assert covenant(built, "rollback", "previous", "--reason", "x") == 1
    assert covenant(built, "pull", "--build", first) == 0
    assert covenant(built, "rollback", "previous", "--reason", "x") == 0


def broken_line(monkeypatch, there, ending: str):
    """The store's downloads, which stop at the first file of this ending."""
    real = there.api.hf_hub_download

    def drops(repo, name, **kw):
        if name.endswith(ending):
            raise httpx2.ConnectError("the line dropped")
        return real(repo, name, **kw)

    monkeypatch.setattr(there.api, "hf_hub_download", drops)
    return lambda: monkeypatch.setattr(there.api, "hf_hub_download", real)


def a_third(shop: Shop) -> bytes:
    lines = shop.sample.splitlines(keepends=True)
    return b"".join(lines[: len(lines) // 3])


@pytest.mark.parametrize("ending", ["LATEST", "serving_log.jsonl", "/manifest.json", ".parquet"])
def test_after_a_pull_that_failed_no_build_is_served_uncompared(
    built, kept_store, tmp_path, monkeypatch, capsys, ending
) -> None:
    (first,) = weeks(built, 1)
    lake = tmp_path / "job"
    monkeypatch.setenv("COVENANT_LAKE", str(lake))
    mended = broken_line(monkeypatch, kept_store, ending)
    assert covenant(built, "pull") == 1
    # The log comes with the build that it speaks of, or not at all.
    assert not (lake / "builds/serving_log.jsonl").exists() and served(built) is None
    land(built, a_third(built))
    with pytest.raises(BuildFailed, match="did not finish, so a new build .* Pull again"):
        build(built.project)
    mended()
    assert covenant(built, "pull") == 0 and served(built) == first
    with pytest.raises(BuildHeld, match="lost 11 of 18 rows"):
        build(built.project)


def test_a_push_sends_no_build_that_was_never_compared(
    built, kept_store, tmp_path, monkeypatch, capsys
) -> None:
    """As an older covenant left it, whose pull brought the log before the build."""
    first, second = weeks(built, 2)
    there = dict(kept_store.api.repos[KEPT])
    lake = tmp_path / "job"
    monkeypatch.setenv("COVENANT_LAKE", str(lake))
    assert covenant(built, "pull") == 0
    (lake / "builds/LATEST").unlink()
    shutil.rmtree(lake / "builds" / second)
    land(built, a_third(built))
    # It is refused for as long as nothing is here to compare with, and a draft is served by hand.
    with pytest.raises(BuildFailed, match=f"covenant pull --build {second} and then covenant roll"):
        build(built.project)
    drafted = build(built.project, draft="no copy is left").build_id
    with pytest.raises(BuildFailed, match=f"it named {second}"):  # nor does the draft hide it
        build(built.project)
    release.serve(lake / "builds", drafted, reason="passed its tests; no earlier build is here")
    capsys.readouterr()
    assert covenant(built, "push") == 1
    said = f"{drafted} was served here without being compared with {second}"
    assert said in capsys.readouterr().err and kept_store.api.repos[KEPT] == there
    # What the owner serves by name goes.
    assert covenant(built, "pull", "--build", second) == 0
    assert covenant(built, "rollback", second, "--reason", "it is right") == 0
    assert covenant(built, "rollback", drafted, "--reason", "looked at") == 0
    assert covenant(built, "push") == 0


def test_a_lost_latest_comes_back_from_the_dataset(
    built, kept_store, tmp_path, monkeypatch
) -> None:
    (first,) = weeks(built, 1)
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "job"))
    assert covenant(built, "pull") == 0
    builds = tmp_path / "job/builds"
    (builds / "LATEST").unlink()  # as where the process was killed right before it
    land(built, a_third(built))
    with pytest.raises(BuildFailed, match=f"Put it back first: covenant rollback {first}"):
        build(built.project)
    assert covenant(built, "pull") == 0 and served(built) == first
    (builds / "LATEST").unlink()
    assert covenant(built, "rollback", first, "--reason", "LATEST was lost") == 0
    with pytest.raises(BuildHeld, match="lost 11 of 18 rows"):
        build(built.project)


def test_a_draft_that_waits_comes_with_the_log_where_nothing_is_served(
    shop, tmp_path, monkeypatch
) -> None:
    there = HuggingFace(Api())
    monkeypatch.setattr(remote, "open_store", lambda config: there)
    config = {"store": "huggingface", "datasets": {"shop-lake-served": {"served": True}}}
    shop.edit("covenant.yaml", lambda d: d.update(remote=config))
    land(shop, shop.sample)
    drafted = build(shop.project, draft="to look at").build_id
    assert covenant(shop, "push") == 0
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "another"))
    assert covenant(shop, "pull") == 0
    assert release.is_draft(tmp_path / "another/builds", drafted)


def test_a_build_that_was_logged_and_not_yet_named_is_served_by_the_next(
    built, kept_store, monkeypatch
) -> None:
    (first,) = weeks(built, 1)
    builds, write = built.project.lake() / "builds", release.atomic_write

    def killed(path, text) -> None:
        if path.name == "LATEST":
            raise KeyboardInterrupt
        write(path, text)

    land(built, HEADER + row("W1", day="2026-03-01"), "2026-03")
    monkeypatch.setattr(release, "atomic_write", killed)
    with pytest.raises(KeyboardInterrupt):
        build(built.project)
    monkeypatch.setattr(release, "atomic_write", write)
    assert served(built) == first and covenant(built, "push") == 1
    second = build(built.project).build_id
    assert [(e["from"], e["to"]) for e in log(built)[-2:]] == [(first, second)] * 2
    assert release.in_use(log(built)) == served(built) == second and covenant(built, "push") == 0
    assert release.earlier(builds) == [first]


def test_a_release_that_was_taken_in_by_half_is_taken_in_again(shop, tmp_path, monkeypatch) -> None:
    given = {"built_at": datetime(2026, 1, 5, tzinfo=UTC), "reason": "ours", "in_use": True}
    name, tables = "20260105T060000-75ac64", {TABLE: old_release(tmp_path, 60)}
    for step in ("adopt", "serve"):
        with monkeypatch.context() as stopped:
            stopped.setattr(release, step, lambda *a, **kw: 1 / 0)
            with pytest.raises(ZeroDivisionError):
                adopt(shop.project, name, tables=tables, **given)
        assert served(shop) is None
    adopt(shop.project, name, tables=tables, **given)
    assert served(shop) == name and [e["action"] for e in log(shop)] == ["adopt", "serve"]


def test_a_pull_never_takes_the_folder_of_a_build_that_is_running(
    built, kept_store, tmp_path, monkeypatch, capsys
) -> None:
    (first,) = weeks(built, 1)
    lake = tmp_path / "empty"
    monkeypatch.setenv("COVENANT_LAKE", str(lake))
    written = lake / "builds" / first / "warehouse.duckdb"
    written.parent.mkdir(parents=True)
    written.write_text("as dbt writes it")
    with run.one_at_a_time(lake):
        for args in (("--build", first), ()):
            assert covenant(built, "pull", *args) == 1
            assert "another build of this lake is running" in capsys.readouterr().err
    assert written.read_text() == "as dbt writes it"


def test_what_an_older_covenant_pulled_is_pushed_as_this_one_keeps_it(
    built, kept_store, tmp_path, monkeypatch, capsys
) -> None:
    """v0.4.0 pulled one served.duckdb and no file for each table."""
    (first,) = weeks(built, 1)
    held = kept_store.api.repos[KEPT]
    now = dict(held)
    lake = tmp_path / "hosted"
    monkeypatch.setenv("COVENANT_LAKE", str(lake))
    assert covenant(built, "pull") == 0
    shutil.rmtree(lake / "builds" / first / "served")
    for name in [n for n in held if n.endswith(".parquet")]:
        del held[name]
    held[f"builds/{first}/served.duckdb"] = b"all of its tables"
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "another"))
    assert covenant(built, "pull") == 1
    assert f"the copy of {first} can't be read" in capsys.readouterr().err
    # One is made of rows. A view in it would read what is on this machine.
    with duckdb.connect(str(tmp_path / "view.duckdb")) as con:
        con.execute(f"create schema marts; create view {TABLE} as from read_text('{__file__}')")
    held[f"builds/{first}/served.duckdb"] = (tmp_path / "view.duckdb").read_bytes()
    assert covenant(built, "pull") == 1
    assert "can't be read (PermissionException), so it is damaged" in capsys.readouterr().err
    # A whole one is read as it is (test_upgrade.py has one that v0.4.0 made).
    held[f"builds/{first}/served.duckdb"] = (lake / f"builds/{first}/served.duckdb").read_bytes()
    assert covenant(built, "pull") == 0 and served(built) == first
    monkeypatch.setenv("COVENANT_LAKE", str(lake))
    assert covenant(built, "push") == 0 and held.keys() >= now.keys()
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "a third"))
    assert covenant(built, "pull") == 0 and served(built) == first


def test_a_copy_that_was_changed_here_is_not_gone_back_to(
    built, kept_store, tmp_path, monkeypatch, capsys
) -> None:
    first, _ = weeks(built, 2)
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    assert covenant(built, "pull") == 0 and covenant(built, "pull", "--build", first) == 0
    copy = tmp_path / f"empty/builds/{first}/served.duckdb"
    copy.chmod(0o644)
    with duckdb.connect(str(copy)) as con:
        con.execute(f"update {TABLE} set orders = orders + 1")
    assert covenant(built, "rollback", first, "--reason", "x") == 1
    assert "holds other rows of marts.fct_daily_sales" in capsys.readouterr().err
    assert covenant(built, "pull", "--build", "build-" + "0" * 64) == 1


def test_previous_passes_over_a_build_that_may_not_be_served(built, kept_store, capsys) -> None:
    first, second, _ = weeks(built, 3)
    path = built.project.lake() / f"builds/{second}/manifest.json"
    path.chmod(0o644)
    for build_id, status in ((first, "pass"), (second, "warn")):
        file = path.parents[1] / build_id / "manifest.json"
        file.chmod(0o644)
        file.write_text(json.dumps({**json.loads(file.read_text()), "servable": {"v": status}}))
    assert covenant(built, "rollback", "previous", "--reason", "x") == 0
    assert served(built) == first
    assert f"Passed over: {second}, without v (warn)" in capsys.readouterr().err


def test_a_build_served_without_its_tests_stays_on_this_machine(built, kept_store, capsys) -> None:
    first, _ = weeks(built, 2)
    before = dict(kept_store.api.repos[KEPT])
    run.rollback(built.project.lake(), first, "a look", asked=["verdicts"], without=["verdicts"])
    assert covenant(built, "push") == 1
    assert "in use here without verdicts, so it is not sent" in capsys.readouterr().err
    assert kept_store.api.repos[KEPT] == before


def is_held_when_rows_go(built) -> None:
    land(built, b"".join(built.sample.splitlines(keepends=True)[:55]))
    with pytest.raises(BuildHeld, match=f"{TABLE} lost"):
        build(built.project)


def keep_no_copy(shop) -> None:
    shop.edit(MART, lambda d: custom(d["schema"][0], "keepNoCopy", "a person may ask for it"))


def test_a_table_that_is_never_copied_is_still_guarded_by_its_rows(
    built, kept_store, tmp_path, monkeypatch
) -> None:
    keep_no_copy(built)
    built.sync()
    build(built.project)
    assert covenant(built, "push") == 0
    assert not [n for n in kept_store.api.repos[KEPT] if n.endswith(".parquet")]
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    assert covenant(built, "pull") == 0
    is_held_when_rows_go(built)


def test_no_export_takes_a_table_that_is_never_copied(built, kept_store, capsys) -> None:
    keep_no_copy(built)
    built.sync()
    build(built.project)
    land(built, HEADER + row("B1", amount="-5.00"), "2026-02")
    with pytest.raises(BuildFailed):  # which leaves a folder without a manifest
        build(built.project)
    runs = {"path": "runs/{schema}/{table}.parquet", "tables": ["marts.*", "staging.*"]}
    exporting(built, MARTS, {**runs, "with": "run"})
    assert covenant(built, "push") == 0
    exported = {n for n in kept_store.api.repos[KEPT] if n.endswith(".parquet")}
    assert exported == {"runs/staging/stg_orders.parquet"}
    exporting(built, {**runs, "tables": [TABLE], "with": "run"})
    assert covenant(built, "push") == 1
    assert f"{TABLE} is never copied" in capsys.readouterr().err


def test_a_table_that_is_never_copied_from_now_on_is_left_out_of_every_copy(
    built, kept_store, tmp_path, monkeypatch, capsys
) -> None:
    """Its contract says so only after the builds were made, and one of them was pushed."""
    first, second = weeks(built, 2)
    there = kept_store.api.repos[KEPT]
    land(built, HEADER + row("W9", day="2026-03-09"), "2026-09")
    third = build(built.project).build_id
    keep_no_copy(built)
    capsys.readouterr()
    assert covenant(built, "push") == 0
    # What was sent before stays until its owner deletes it, and the push says so.
    copies = sorted(tables_there(there, first) + tables_there(there, second))
    assert len(copies) == 2
    assert sorted(n for n in there if n.endswith(".parquet")) == copies
    said = capsys.readouterr().err
    assert f"has 2 file(s) from before that hold or may hold {TABLE}, such as {copies[0]}" in said
    assert "delete them there, and from its history" in said
    for name in copies:
        del there[name]
    assert covenant(built, "push") == 0 and not [n for n in there if n.endswith(".parquet")]
    assert "from before" not in capsys.readouterr().err
    # Another machine takes the builds without it, and guards it by its number of rows.
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    assert covenant(built, "pull") == 0 and served(built) == third
    assert kept.not_kept(tmp_path / "empty/builds" / third) == {TABLE}
    assert covenant(built, "pull", "--build", "previous") == 0
    is_held_when_rows_go(built)
    assert covenant(built, "rollback", "previous", "--reason", "a bad week") == 0
    assert covenant(built, "push") == 0 and not [n for n in there if n.endswith(".parquet")]


@pytest.mark.parametrize("told", ["not_kept.json", "manifest.json"])
@pytest.mark.parametrize("lead", ["/", "marts/../../"])
def test_a_dataset_names_tables_and_no_other_file(
    built, kept_store, tmp_path, monkeypatch, capsys, told, lead
) -> None:
    keep_no_copy(built)
    assert covenant(built, "push") == 0
    mine = tmp_path / "of my own.parquet"
    mine.write_text("mine")
    there, folder = kept_store.api.repos[KEPT], f"builds/{served(built)}"
    name = lead + str(mine)[1:].removesuffix(".parquet")
    if told == "manifest.json":
        manifest = json.loads(there[f"{folder}/{told}"])
        manifest["outputs"]["served"].append(name)
        manifest["outputs"]["tables"][name] = manifest["outputs"]["tables"][TABLE]
        there[f"{folder}/{told}"] = json.dumps(manifest).encode()
    else:
        there[f"{folder}/{told}"] = json.dumps([name]).encode()
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    capsys.readouterr()
    assert covenant(built, "pull") == 1 and mine.read_text() == "mine"
    said = capsys.readouterr().err
    assert f"{told} of {folder.removeprefix('builds/')} names {name!r}, which is no table" in said
    assert f"Delete {folder}/" in said


def test_an_adopted_release_keeps_the_same_tables_here(shop, tmp_path) -> None:
    keep_no_copy(shop)
    old = {TABLE: old_release(tmp_path, 60)}
    at = datetime(2026, 1, 5, tzinfo=UTC)
    adopt(shop.project, "20260105T060000-75ac64", built_at=at, tables=old, reason="x", in_use=True)
    assert not [n for n in pushed(shop).api.repos[KEPT] if n.endswith(".parquet")]


def test_a_reason_goes_with_a_table_that_is_never_copied(shop) -> None:
    shop.edit(MART, lambda d: custom(d["schema"][0], "keepNoCopy", True))
    with pytest.raises(ValueError, match="keepNoCopy gives a written reason"):
        shop.tables  # noqa: B018 - reading them is what refuses


def test_what_waits_for_the_owner_can_be_served_from_another_machine(
    built, kept_store, tmp_path, monkeypatch, capsys
) -> None:
    (first,) = weeks(built, 1)
    land(built, HEADER + row("B1"), "2026-02")
    draft = build(built.project, draft="new shops").build_id
    land(built, b"".join(built.sample.splitlines(keepends=True)[:55]))
    with pytest.raises(BuildHeld):
        build(built.project)
    held = log(built)[-1]["build_id"]
    assert covenant(built, "push") == 0
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    assert covenant(built, "pull") == 0 and served(built) == first
    assert covenant(built, "pull", "--build", draft) == 0
    assert covenant(built, "serve", draft, "--reason", "looks right") == 0
    assert covenant(built, "push") == 0 and served(built) == draft
    # One that was held is served by its name, as on the machine that made it.
    assert covenant(built, "pull", "--build", held) == 0
    assert covenant(built, "rollback", held, "--reason", "a shop closed") == 0
    assert served(built) == held and covenant(built, "push") == 0
    # Once LATEST moved, nothing waits: a later push keeps the one in use.
    assert release.waiting(built.project.lake() / "builds") == []


def test_a_draft_that_no_copy_can_be_kept_of_stops_no_push(
    built, kept_store, monkeypatch, capsys
) -> None:
    weeks(built, 1)
    land(built, HEADER + row("B1"), "2026-02")
    draft = build(built.project, draft="new shops").build_id
    write = kept.write

    def refuse(directory, limit):
        if directory.name == draft:
            raise ValueError("a view that reads otherwise")
        write(directory, limit)

    monkeypatch.setattr(kept, "write", refuse)
    assert covenant(built, "push") == 0
    assert f"{draft} can be served on this machine alone" in capsys.readouterr().err


def another_source(shop: Shop, name: str) -> None:
    """Have the shop's orders come from `name`, a source like shop-orders."""
    entry = yaml.safe_load((shop.root / "catalog/shop-orders.yaml").read_text())
    shop.write(f"catalog/{name}.yaml", yaml.safe_dump(entry | {"id": name}))

    def change(contract) -> None:
        (named,) = (p for p in contract["customProperties"] if p["property"] == "catalogSource")
        named["value"] = name

    shop.edit("contracts/orders.odcs.yaml", change).sync()


def barred(shop: Shop, name: str) -> None:
    terms = {"read_on": "2026-01-01", "may_store": False, "basis": ["https://example.com: no."]}
    shop.edit(f"catalog/{name}.yaml", lambda d: d.update(terms=terms))


@pytest.mark.parametrize("sent_before", [False, True])
def test_a_draft_of_a_source_that_may_not_be_copied_is_not_sent(
    built, kept_store, capsys, sent_before
) -> None:
    current = served(built)
    another_source(built, "shop-v2")
    land(built, built.sample, source="shop-v2")
    draft = build(built.project, draft="another shop").build_id
    if sent_before:
        assert covenant(built, "push") == 0
    another_source(built, "shop-orders")
    barred(built, "shop-v2")
    before = len(tables_there(kept_store.api.repos.get(KEPT, {}), draft))
    capsys.readouterr()
    assert covenant(built, "push") == 0
    held, said = kept_store.api.repos[KEPT], capsys.readouterr().err
    assert len(tables_there(held, draft)) == before == int(sent_before)
    assert any(f"/{draft}/" in name for name in held) is sent_before
    assert tables_there(held, current)
    assert f"{draft} was not sent: shop-v2: its publisher's terms" in said
    assert ("files of it from before" in said) is sent_before


def test_a_failed_run_of_a_source_that_may_not_be_copied_is_not_exported(
    built, kept_store, tmp_path
) -> None:
    exporting(built, EACH_RUN)
    another_source(built, "shop-v2")
    land(built, HEADER + row("B1", amount="-5.00"), source="shop-v2")
    with pytest.raises(BuildFailed):
        build(built.project)
    another_source(built, "shop-orders")
    barred(built, "shop-v2")
    assert covenant(built, "push") == 0
    (own := tmp_path / "own.parquet").write_bytes(
        kept_store.api.repos[KEPT]["own/stg_orders.parquet"]
    )
    sql = f"select count(*), count(*) filter (order_id = 'B1') from '{own}'"
    rows, of_the_failed = duckdb.sql(sql).fetchall()[0]
    assert rows > 0 and of_the_failed == 0


# What each run leaves -------------------------------------------------------------


def test_every_run_is_written_down_whether_it_passed_or_not(built, kept_store, monkeypatch) -> None:
    monkeypatch.setenv("COVENANT_WHO", "an owner")
    monkeypatch.setenv("COVENANT_RUN", "https://ci.example/7")
    land(built, HEADER + row("B1", amount="-5.00"), "2026-02")
    for _ in range(2):  # the second run replaces the folder of the first
        with pytest.raises(BuildFailed):
            build(built.project, notes={"in_flight": 3})
    runs = release.read_records(built.project.lake() / kept.RUNS)
    assert [r["outcome"] for r in runs] == ["passed", "failed", "failed"]
    assert runs[-1]["notes"] == {"in_flight": 3} and "amount" in runs[-1]["why"]
    assert (runs[-1]["who"], runs[-1]["run"]) == ("an owner", "https://ci.example/7")
    assert "-5.0" not in json.dumps(runs)  # no value of a row
    assert covenant(built, "push") == 0
    assert kept_store.api.repos[KEPT][kept.RUNS].count(b"\n") == 3


def test_a_run_that_was_stopped_is_written_down_too(built) -> None:
    lake, first = built.project.lake(), served(built)
    built.edit("covenant.yaml", lambda d: d["build"].update(time_limit_s=0.2))
    with pytest.raises(BuildFailed, match="stopped after 0.2 seconds"):
        build(built.project)
    last = release.read_records(lake / kept.RUNS)[-1]
    assert last["outcome"] == "failed" and "stopped after 0.2 seconds" in last["why"]
    failure = json.loads((lake / f"builds/{last['build_id']}/failure.json").read_text())
    assert failure["build_id"] == last["build_id"] != first == served(built)
    assert any(f"{last['build_id']}, failed: dbt was stopped" in s for s in status(built))


def test_a_second_run_of_the_same_inputs_is_marked_as_one(built, kept_store, monkeypatch) -> None:
    built.write("shop_release.py", HOOK)
    monkeypatch.syspath_prepend(built.root)
    exporting(built, {"files": "shop_release:files", "with": "run"})
    build(built.project, rebuild=True)
    runs = release.read_records(built.project.lake() / kept.RUNS)
    assert [r.get("rebuild", False) for r in runs] == [False, False, True]
    assert {r["build_id"] for r in runs[1:]} == {served(built)}
    # It made no build, so a function of the project's own hears of the others alone.
    assert covenant(built, "push") == 0
    assert len([n for n in kept_store.api.repos[KEPT] if n.startswith("log/run")]) == 2


def test_notes_that_can_not_be_kept_stop_the_build_before_dbt(built, monkeypatch) -> None:
    monkeypatch.setattr(run, "_run_dbt", lambda *args: pytest.fail("dbt ran"))
    land(built, HEADER + row("9001"), "2026-02")
    for value in (datetime(2026, 1, 1), float("nan")):
        with pytest.raises(ValueError, match="notes can't be written as JSON"):
            build(built.project, notes={"at": value})


def test_a_private_build_prints_no_value(built, capfd) -> None:
    land(built, HEADER + row("B1", amount="secret-7"), "2026-02")
    assert covenant(built, "build") == 1
    assert "secret-7" in "".join(capfd.readouterr())
    built.edit("covenant.yaml", lambda d: d["build"].update(private=True))
    assert covenant(built, "build") == 1
    said = "".join(capfd.readouterr())
    assert "secret-7" not in said and "amount" in said


@pytest.mark.parametrize("severity", ["warning", "error"])
def test_a_private_build_hides_what_a_rules_own_sql_measures(built, capfd, severity) -> None:
    largest = {"type": "sql", "name": "largest", "severity": severity, "mustBeLessThan": 1000}
    largest["query"] = "select coalesce(max(amount), 0) from {object}"
    counted = {"type": "sql", "name": "dear", "severity": "warning", "mustBe": 0}
    counted["customProperties"] = [{"property": "listsBroken", "value": True}]
    counted["query"] = "select order_id, updated_at from {object} where amount > 1000"
    built.edit("covenant.yaml", lambda d: d["build"].update(private=True))
    built.edit(
        "contracts/orders.odcs.yaml",
        lambda d: d["schema"][0].setdefault("quality", []).extend([largest, counted]),
    )
    assert covenant(built, "generate") == 0
    land(built, HEADER + row("B1", amount="918273645"), "2026-02")
    assert covenant(built, "build") == (severity == "error")
    assert covenant(built, "status") == 0
    said = "".join(capfd.readouterr())
    assert "orders.largest" in said and "a number that is not shown" in said
    builds = built.project.lake() / "builds"
    records = {
        path: path.read_text() for path in builds.rglob("*.json") if "logs" not in path.parts
    }
    for text in (said, *records.values()):
        # The whole of it: five digits of it stood in a run time of dbt's once.
        assert "918273645" not in text.replace(",", "") and "9.18274" not in text
    told = [json.loads(text) for path, text in records.items() if path.name == "quality.json"]
    (rules,) = [found for t in told if "largest" in (found := {r["rule"]: r for r in t})]
    assert rules["largest"]["value"] is None and rules["largest"]["value_hidden"]
    assert rules["dear"]["value"] == 1 and not rules["dear"]["value_hidden"]


def test_a_manifest_of_a_newer_covenant_is_named_as_that(built) -> None:
    lake, build_id = built.project.lake(), served(built)
    path = lake / f"builds/{build_id}/manifest.json"
    path.chmod(0o644)
    path.write_text(json.dumps({**json.loads(path.read_text()), "format": 9, "more": 1}))
    with pytest.raises(ValueError, match="written by a newer covenant .format 9"):
        run.read_manifest(lake, build_id)


# Exports ----------------------------------------------------------------------------

MARTS = {"path": "marts/{table}.parquet", "tables": ["marts.*"]}
OWN = {"path": "releases/{date}/{build}/{table}.parquet", "tables": ["marts.*"]}
EACH_RUN = {"path": "own/{table}.parquet", "tables": ["staging.*"], "with": "run"}
HOOK = """
import json
SEEN = []
def files(event, folder):
    SEEN.append(event.build_id)
    path = folder / "row.json"
    path.write_text(json.dumps({**event.entry, "in_use": event.in_use}))
    return {f"log/{event.kind}-{len(SEEN)}.json": path}
def bad(event, folder):
    return {"builds/LATEST": folder}
"""


def test_exports_go_in_one_commit_with_what_they_belong_to(built, kept_store) -> None:
    exporting(built, MARTS, OWN, EACH_RUN)
    assert covenant(built, "push") == 0
    held, first = kept_store.api.repos[KEPT], served(built)
    assert len(kept_store.api.commits) == 1
    names = {n for n in held if not n.startswith("builds/")}
    assert {"marts/fct_daily_sales.parquet", "own/stg_orders.parquet"} <= names
    assert any(first in name for name in names)
    # A reader's own process may change one, and no later push puts it back.
    held["marts/fct_daily_sales.parquet"] = b"less one person"
    assert covenant(built, "push") == 0 and len(kept_store.api.commits) == 1
    # Until what is served is written out once more, which the log says.
    assert covenant(built, "serve", "LATEST", "--reason", "the site lost a file") == 0
    assert log(built)[-1]["action"] == "reexport"
    assert covenant(built, "push") == 0
    assert kept_store.api.repos[KEPT]["marts/fct_daily_sales.parquet"] != b"less one person"


def test_only_the_build_in_use_is_exported(built, kept_store) -> None:
    exporting(built, OWN)
    first = served(built)
    land(built, HEADER + row("BAD", day="2026-03-01"), "2026-03")
    bad = build(built.project).build_id
    # Served and taken back before any push: no reader ever gets it.
    assert covenant(built, "rollback", first, "--reason", "a bad file") == 0
    assert covenant(built, "push") == 0
    assert [n.split("/")[2] for n in kept_store.api.repos[KEPT] if n.startswith("rel")] == [first]
    assert bad != first


def test_a_build_served_without_a_test_is_never_exported(built, kept_store, monkeypatch) -> None:
    built.write("shop_release.py", HOOK)
    monkeypatch.syspath_prepend(built.root)
    first = served(built)
    assert covenant(built, "push") == 0
    exporting(built, {"files": "shop_release:files"})
    lake = built.project.lake()
    land(built, HEADER + row("B1", day="2026-03-01"), "2026-03")
    second = build(built.project).build_id
    run.rollback(lake, first, "a look", asked=["verdicts"], without=["verdicts"])
    assert covenant(built, "serve", "LATEST", "--reason", "once more") == 0
    run.rollback(lake, second, "looked at")
    assert covenant(built, "push") == 0
    held = kept_store.api.repos[KEPT]
    told = [json.loads(held[n]) for n in sorted(held) if n.startswith("log/")]
    assert [(e["action"], e["to"], e["in_use"]) for e in told] == [
        ("serve", second, True),
        ("rollback", second, True),
    ]


def test_a_release_exports_served_tables_only(built, kept_store, capsys) -> None:
    every = {"path": "all/{schema}/{table}.parquet", "tables": ["*"]}
    exporting(built, every)
    assert covenant(built, "push") == 0
    held = kept_store.api.repos[KEPT]
    assert [n for n in held if n.startswith("all/")] == ["all/marts/fct_daily_sales.parquet"]
    named = {**every, "tables": ["staging.stg_orders"]}
    exporting(built, named)
    assert covenant(built, "push") == 1
    assert "staging.stg_orders is not served, and with: release" in capsys.readouterr().err
    exporting(built, {**named, "with": "run"})
    build(built.project, rebuild=True)
    assert covenant(built, "push") == 0


@pytest.mark.parametrize("private", [True, False])
def test_an_export_that_fails_prints_no_value(built, kept_store, capsys, private) -> None:
    def view(d) -> None:
        d["build"].update(private=private)
        d["layers"]["marts"].update(materialized="view")

    built.edit("covenant.yaml", view).sync()
    build(built.project)
    file = built.project.lake() / f"builds/{served(built)}/warehouse.duckdb"
    assert covenant(built, "push") == 0
    file.chmod(0o644)
    with duckdb.connect(str(file)) as con:
        con.execute(f"create or replace view {TABLE} as select cast('secret-7' as int) as n")
    exporting(built, MARTS)
    assert covenant(built, "serve", "LATEST", "--reason", "x") == 1  # the file is not as it was
    release.serve(file.parents[1], served(built), action="reexport", reason="x")
    capsys.readouterr()
    assert covenant(built, "push") == 1
    said = capsys.readouterr().err
    assert f"{TABLE} of {served(built)} can't be exported (ConversionException)" in said
    assert "secret-7" not in said


def test_a_damaged_warehouse_is_named_and_no_traceback(built, kept_store, capsys) -> None:
    exporting(built, MARTS)
    file = built.project.lake() / f"builds/{served(built)}/warehouse.duckdb"
    file.chmod(0o644)
    file.write_bytes(b"no database" * 999)
    assert covenant(built, "push") == 1
    assert f"{file} can't be read (IOException)" in capsys.readouterr().err
    assert covenant(built, "diff", served(built), served(built), "--rows", TABLE) == 1
    assert "DuckDB stopped (IO Error" in capsys.readouterr().err
    built.edit("covenant.yaml", lambda d: d["build"].update(private=True))
    assert covenant(built, "diff", served(built), served(built), "--rows", TABLE) == 1
    assert "DuckDB stopped (IOException)" in capsys.readouterr().err


def test_a_run_that_failed_still_gives_the_tables_it_built(built, kept_store, monkeypatch) -> None:
    exporting(built, MARTS, EACH_RUN)
    assert covenant(built, "push") == 0
    before = dict(kept_store.api.repos[KEPT])
    land(built, HEADER + row("B1", amount="-5.00"), "2026-02")
    with pytest.raises(BuildFailed):
        build(built.project)
    assert covenant(built, "push") == 0
    now = kept_store.api.repos[KEPT]
    assert now["own/stg_orders.parquet"] != before["own/stg_orders.parquet"]
    for name in ("builds/LATEST", "marts/fct_daily_sales.parquet"):
        assert now[name] == before[name]
    # A draft changes nothing that anyone reads.
    land(built, HEADER + row("B1"), "2026-02")
    before = dict(now)
    build(built.project, draft="a look")
    assert covenant(built, "push") == 0
    assert kept_store.api.repos[KEPT]["own/stg_orders.parquet"] == before["own/stg_orders.parquet"]


def test_a_function_of_the_projects_own_gives_more_files(
    built, kept_store, monkeypatch, capsys
) -> None:
    built.write("shop_release.py", HOOK)
    monkeypatch.syspath_prepend(built.root)
    exporting(
        built,
        {"files": "shop_release:files"},
        {"files": "shop_release:files", "with": "run"},
    )
    assert covenant(built, "push") == 0
    held = kept_store.api.repos[KEPT]
    given = {n: json.loads(held[n]) for n in held if n.startswith("log/")}
    assert sorted(n.split("-")[0] for n in given) == ["log/release", "log/run"]
    assert {e.get("action", e.get("outcome")) for e in given.values()} == {"serve", "passed"}
    assert covenant(built, "push") == 0 and len(kept_store.api.commits) == 1
    # It may keep its own record, so it hears of a draft, and of a build that another replaced.
    replaced, before = served(built), set(held)
    for n, more in enumerate(({"draft": "a look"}, {}, {})):
        land(built, HEADER + row(f"B{n}", day=f"2026-03-0{n + 1}"), f"2026-0{n + 2}")
        build(built.project, **more)
    assert covenant(built, "push") == 0
    told = [json.loads(held[n]) for n in sorted(held.keys() - before) if n.startswith("log/")]
    runs = [e for e in told if "outcome" in e]
    assert [e.get("draft", False) for e in runs] == [True, False, False]
    assert [e["in_use"] for e in told if "action" in e] == [False, True]
    assert replaced not in {e["build_id"] for e in told}
    exporting(built, {"files": "shop_release:bad"})
    assert covenant(built, "serve", "LATEST", "--reason", "x") == 0
    assert covenant(built, "push") == 1
    assert "builds/LATEST is not a path that an export may write" in capsys.readouterr().err
    exporting(built, {"path": "served/{table}.parquet", "tables": ["marts.*"]})
    assert covenant(built, "push") == 1
    assert "would lie among the tables that covenant keeps" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ({"path": "marts/all.parquet", "tables": ["marts.*"]}, "lacks {table}"),
        ({"path": "marts/{tabel}.parquet", "tables": ["marts.*"]}, "a path is written with"),
        ({"path": "marts/{table}.parquet"}, "a path and its tables, or a function"),
        ({**MARTS, "files": "a:b"}, "a path and its tables, or a function"),
    ],
)
def test_an_export_that_can_not_be_carried_out_is_refused(built, kept_store, given, said) -> None:
    exporting(built, given)
    with pytest.raises(ValueError, match=said):
        built.project  # noqa: B018 - loading it is what refuses


# A store that is busy ------------------------------------------------------------------


def busy(status: int | None):
    request = httpx2.Request("POST", "https://hub.example")
    if status is None:
        return httpx2.ConnectError("reset", request=request)
    answer = httpx2.Response(status, request=request)
    return httpx2.HTTPStatusError(f"{status} said", request=request, response=answer)


@pytest.mark.parametrize("status", [None, 429, 503])
def test_a_push_goes_on_where_the_store_was_busy(built, kept_store, monkeypatch, status) -> None:
    exporting(built, MARTS)
    commit, tried = kept_store.api.create_commit, []

    def lands_and_loses_the_answer(*args, **kw):
        tried.append(1)
        done = commit(*args, **kw)
        if len(tried) == 1:
            raise busy(status)
        return done

    monkeypatch.setattr(kept_store.api, "create_commit", lands_and_loses_the_answer)
    assert covenant(built, "push") == 0
    assert len(kept_store.api.commits) == len(tried) == 1  # what landed is not sent twice


def test_a_store_that_is_busy_says_nothing_against_the_copy(
    built, kept_store, tmp_path, monkeypatch, capsys
) -> None:
    (first,) = weeks(built, 1)
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    parts = [
        f"builds/{first}/dbt/manifest.json",
        *tables_there(kept_store.api.repos[KEPT], first),
    ]
    assert len(parts) == 2
    real = kept_store.api.hf_hub_download

    def busy_once(repo, name, **kw):
        if name in parts:
            parts.remove(name)
            kept_store.api.trouble.append(busy(503))
        return real(repo, name, **kw)

    monkeypatch.setattr(kept_store.api, "hf_hub_download", busy_once)
    capsys.readouterr()
    assert covenant(built, "pull") == 0 and served(built) == first
    assert not parts and "Delete" not in capsys.readouterr().err
    # Nor does a key that is refused.
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "another"))
    monkeypatch.setattr(kept_store.api, "hf_hub_download", real)
    kept_store.api.trouble.append(busy(403))
    assert covenant(built, "pull") == 1
    said = capsys.readouterr().err
    assert "403 said" in said and "Delete" not in said


def test_a_push_looks_again_where_another_writer_was_first(built, kept_store, monkeypatch) -> None:
    exporting(built, MARTS)
    commit, tried = kept_store.api.create_commit, []

    def comes_second(*args, **kw):
        tried.append(kw["parent_commit"])
        if len(tried) == 1:
            kept_store.api.commits.append(["runs/theirs.json"])
            kept_store.api.repos[args[0]]["runs/theirs.json"] = b"{}"
            raise busy(412)
        return commit(*args, **kw)

    monkeypatch.setattr(kept_store.api, "create_commit", comes_second)
    assert covenant(built, "push") == 0
    assert len(tried) == 2 and tried[0] != tried[1]


def test_a_refused_key_is_not_tried_again(kept_store, monkeypatch, capsys, built) -> None:
    tried = []

    def refuses(*args, **kw):
        tried.append(1)
        raise busy(403)

    monkeypatch.setattr(kept_store.api, "create_commit", refuses)
    assert covenant(built, "push") == 1 and len(tried) == 1
    assert "403 said" in capsys.readouterr().err
    assert issubclass(Unsteady, RemoteError)


# Releases from before covenant ------------------------------------------------------------


def old_release(tmp_path, n: int):
    path = tmp_path / f"old-{n}.parquet"
    duckdb.sql(
        f"COPY (SELECT DATE '2026-01-01' + i::INT AS ordered_on, 1::BIGINT AS orders, "
        f"2.5::DECIMAL(18,2) AS sales FROM range({n}) t(i)) TO '{path}' (FORMAT parquet)"
    )
    return path


def test_a_release_from_before_covenant_is_compared_with_and_gone_back_to(
    shop, tmp_path, monkeypatch
) -> None:
    project, at = shop.project, datetime(2026, 1, 5, tzinfo=UTC)
    first, second = "20260105T060000-75ac64", "20260112T060000Z-75ac65"
    adopt(project, first, built_at=at, tables={TABLE: old_release(tmp_path, 60)}, reason="ours")
    adopt(
        project,
        second,
        built_at=at,
        tables={TABLE: old_release(tmp_path, 70)},
        reason="ours",
        servable={"verdicts": "pass"},
        in_use=True,
    )
    assert served(shop) == second
    with pytest.raises(ValueError, match="is there already"):
        adopt(project, first, built_at=at, tables={}, reason="x")
    wide = tmp_path / "wide.parquet"
    kind = pyarrow.decimal256(39, 2)
    pyarrow.parquet.write_table(pyarrow.table({"sales": pyarrow.array([1], kind)}), wide)
    with pytest.raises(ValueError, match="sales holds a decimal of 39 digits"):
        adopt(project, first, built_at=at, tables={TABLE: wide}, reason="x")
    with pytest.raises(ValueError, match="no contract serves marts.other"):
        adopt(project, "20260105T060000Z-75ac66", built_at=at, tables={"marts.other": tmp_path},
              reason="x")  # fmt: skip
    land(shop, shop.sample)
    with pytest.raises(BuildHeld, match=f"{TABLE} (lost|changed)") as held:
        build(project)
    build(project, accept_id=held.value.build_id, accept_shrink="the first one of covenant")
    there = pushed(shop)
    third = tmp_path / "third"
    remote.pull(there, third, KEPT, SERVED)
    for build_id in (first, second):
        remote.pull_build(there, third, KEPT, build_id)
    asked = ["verdicts"]
    assert run.previous(third, asked, lambda build_id: None) == second
    with pytest.raises(ValueError, match="verdicts .not asked for when it was built"):
        run.rollback(third, first, "x", asked=asked)
    run.rollback(third, second, "covenant's was wrong", asked=asked)
    assert release.latest_id(third / "builds") == second


@pytest.mark.parametrize("n", [0, 1])
def test_a_rollback_to_an_adopted_release_takes_the_build_back(built, tmp_path, n) -> None:
    lake, first = built.project.lake(), served(built)
    good = tmp_path / "good.parquet"
    with duckdb.connect(str(lake / f"builds/{first}/warehouse.duckdb"), read_only=True) as con:
        con.execute(f"COPY (FROM {TABLE}) TO '{good}' (FORMAT parquet)")
    shutil.rmtree(lake / "builds")
    ids, at = (
        ("20260105T060000-75ac64", "20260112T060000Z-75ac65"),
        datetime(2026, 1, 5, tzinfo=UTC),
    )
    for name in ids:
        given = {"built_at": at, "tables": {TABLE: good}, "reason": "ours"}
        adopt(built.project, name, **given, in_use=name == ids[1])
    land(built, HEADER + row("BAD", day="2026-03-01", amount="999.00"), "2026-03")
    build(built.project)
    assert release.earlier(lake / "builds") == [ids[1], ids[0]]
    assert covenant(built, "rollback", ids[n], "--reason", "999 is wrong") == 0
    with pytest.raises(BuildHeld, match="it was rolled back: 999 is wrong"):
        build(built.project)
    assert served(built) == ids[n]


# Files read at a store ------------------------------------------------------------------------


def test_files_of_a_dataset_are_fetched_at_one_state_and_checked(tmp_path) -> None:
    store, cache = HuggingFace(Api()), tmp_path / "cache"
    store.create_private("owner/lake")
    for name, body in (("orders/a.parquet", b"one"), ("orders/x/b.parquet", b"two"), ("n", b"3")):
        path = tmp_path / "body"
        path.write_bytes(body)
        store.commit("owner/lake", {name: path}, "x", store.state("owner/lake")[1])
    found = fixed.fetch(store, "owner/lake", ["orders/*"], cache)
    orders = found.under("orders")
    assert {n: p.read_bytes() for n, p in orders.items()} == {
        "a.parquet": b"one",
        "x/b.parquet": b"two",
    }
    # What was fetched is not fetched again, unless it was changed here.
    asked = []
    fetch = store.fetch
    store.fetch = lambda *args: asked.append(args[1]) or fetch(*args)
    orders["a.parquet"].write_bytes(b"changed")
    again = fixed.fetch(store, "owner/lake", ["orders/*"], cache)
    assert (
        asked == ["orders/a.parquet"] and again.under("orders")["a.parquet"].read_bytes() == b"one"
    )

    def damaged(dataset, name, state, folder):
        got = fetch(dataset, name, state, folder)
        got.write_bytes(b"other")
        return got

    store.fetch = damaged
    with pytest.raises(ValueError, match="n came with other bytes than the store lists"):
        fixed.fetch(store, "owner/lake", ["n"], cache)


def test_a_document_a_build_was_given_is_part_of_what_it_is(tmp_path) -> None:
    def pinned(**attached):
        return prepare(Staged({}, attached=attached)).pinned

    assert pinned(decisions={"a": 1}) != pinned(decisions={"a": 2})
    assert "Ada" not in json.dumps(pinned(decisions={"by": "Ada"}))
    with pytest.raises(ValueError, match="reads otherwise once written as JSON"):
        pinned(decisions={1: "a"})


def test_dbt_is_given_no_key_of_the_store(built, monkeypatch) -> None:
    seen = {}
    real = run.steps.run

    def looks(project, directory, env, **more):
        seen.update(env)
        return real(project, directory, env, **more)

    monkeypatch.setattr(run.steps, "run", looks)
    monkeypatch.setenv("HF_TOKEN", "hf_not_a_key")
    land(built, HEADER + row("9001"), "2026-02")
    build(built.project)
    assert "PATH" in seen and "HF_TOKEN" not in seen
    assert ask(built, f"select count(*) > 0 from {TABLE}") == [(True,)]


def test_an_event_names_its_build(tmp_path) -> None:
    line = {"action": "serve", "to": "b", "build_id": "b", "at": "2026-01-01"}
    (tmp_path / "builds").mkdir()
    release.append_record(tmp_path / kept.LOG, line)
    (event,) = exports.events(tmp_path, b"", b"")
    assert (event.kind, event.build_id, event.directory) == ("release", "b", tmp_path / "builds/b")
    assert not event.in_use  # LATEST names another, or none
    assert exports.events(tmp_path, (tmp_path / kept.LOG).read_bytes(), b"") == []


def test_a_copy_for_others_holds_the_whole_number(built, kept_store, tmp_path) -> None:
    big = ("HUGEINT", {"expression": "cast('9007199254740993' as hugeint)"})
    table(built, "int_big", {"order_id": "VARCHAR!", "n": big}, source="int_orders")
    built.edit("contracts/models/int_big.odcs.yaml",
               lambda d: columns(d)["n"].update(logicalType="integer"))  # fmt: skip
    built.sync()
    exporting(built, {"path": "own/{table}.parquet", "tables": ["*.int_big"], "with": "run"})
    build(built.project)
    assert covenant(built, "push") == 0
    copy = tmp_path / "copy.parquet"
    copy.write_bytes(kept_store.api.repos[KEPT]["own/int_big.parquet"])
    held = duckdb.sql(f"select distinct typeof(n), n::varchar from '{copy}'").fetchall()
    assert held == [("DECIMAL(38,0)", "9007199254740993")]
