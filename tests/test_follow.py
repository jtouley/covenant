"""A server that takes up the newest served build while it runs (lake/follow.py): against a made-up
Hugging Face, with builds that dbt made once."""

import json
import os
import resource
import shutil
import signal
import threading
import time
from contextlib import contextmanager

import duckdb
import httpx2
import pytest
from builds import KEPT, copy_there, land, pushed, served
from conftest import Api, Shop, columns

from covenant.build import kept, run
from covenant.cli import main
from covenant.files import append_record
from covenant.lake import follow, remote
from covenant.lake.follow import Following
from covenant.lake.huggingface import HuggingFace

MART = "contracts/models/fct_daily_sales.odcs.yaml"
MORE = b"9001,2026-03-01,placed,5.00,2026-03-01 10:00:00\n"
COUNT = "select count(*) from marts.fct_daily_sales"


@pytest.fixture(scope="module")
def published(built_once, tmp_path_factory):
    """What a publisher's dataset held after each of three pushes: a build, a newer one, and the
    first again once the second was rolled back."""
    root = tmp_path_factory.mktemp("published") / "shop"
    shutil.copytree(built_once, root)
    shop, first = Shop(root), served(Shop(root))
    there = pushed(shop)
    held = [dict(there.api.repos[KEPT])]
    land(shop, shop.sample + MORE)
    second = run.build(shop.project).build_id
    held.append(dict(pushed(shop, there).api.repos[KEPT]))
    run.rollback(shop.project.lake(), first, "the new file was wrong", shop.tables)
    held.append(dict(pushed(shop, there).api.repos[KEPT]))
    return (first, second), held


class Publisher:
    """The dataset, and what the publisher puts there next. Nothing else may write to it."""

    def __init__(self, held) -> None:
        self.held, self.api = held, Api()
        self.api.create_commit = lambda *args, **more: pytest.fail("a server sent something")
        self.pushes(0)

    def pushes(self, n: int) -> None:
        self.api.repos[KEPT] = dict(self.held[n])
        self.api.commits.append([])

    def tables_fetched(self) -> int:
        return sum(name.endswith(".parquet") for name in self.api.fetched)


@pytest.fixture
def publisher(published, monkeypatch) -> Publisher:
    made = Publisher(published[1])
    monkeypatch.setattr(follow, "open_store", lambda config: HuggingFace(made.api))
    monkeypatch.setattr(remote.time, "sleep", lambda seconds: None)
    return made


@pytest.fixture
def ids(published) -> tuple[str, str]:
    return published[0]


@pytest.fixture
def server(shop, tmp_path, publisher) -> Shop:
    """The code of a server, whose lake is empty."""
    datasets = {"shop-lake-served": {"served": True}}
    config = {"store": "huggingface", "owner": "owner", "datasets": datasets}
    return shop.edit("covenant.yaml", lambda d: d.update(remote=config))


@pytest.fixture
def following(server) -> Following:
    """It answers from the first build, and looks only when it is told to."""
    made = Following(server.project)
    made.build()
    return made


def count(following: Following) -> int:
    with duckdb.connect(str(following.build()[1]), read_only=True) as con:
        return con.execute(COUNT).fetchone()[0]


def until(done) -> None:
    for _ in range(1000):
        if done():
            return
        threading.Event().wait(0.01)
    pytest.fail("it never came")


def test_a_newer_build_is_taken_up_and_a_query_under_way_ends_on_the_old_one(
    publisher, following, ids
) -> None:
    before = count(following)
    with duckdb.connect(str(following.build()[1]), read_only=True) as under_way:
        publisher.pushes(1)
        state = following.look()
        assert (state.build_id, state.problem) == (ids[1], None)
        assert count(following) == before + 1
        assert under_way.execute(COUNT).fetchone() == (before,)


def test_no_answer_waits_for_a_look(server, publisher, ids, monkeypatch) -> None:
    Following(server.project).look()
    publisher.pushes(1)
    asked, go_on, take = threading.Event(), threading.Event(), follow.take_newer

    def slowly(*args, **more):
        asked.set()
        assert go_on.wait(10)
        take(*args, **more)

    monkeypatch.setattr(follow, "take_newer", slowly)
    following = Following(server.project)
    assert following.build()[0].build_id == ids[0]
    assert asked.wait(10)
    assert following.build()[0].build_id == ids[0]
    go_on.set()
    until(lambda: following.build()[0].build_id == ids[1])


def test_the_dataset_is_asked_once_in_a_while(following, publisher, monkeypatch) -> None:
    asked = []
    monkeypatch.setattr(following, "_look", lambda: asked.append(1))
    following.build()
    assert not asked
    monkeypatch.setattr(following, "_due", 0.0)
    following.build()
    until(lambda: asked)


def test_a_rollback_by_the_publisher_is_followed(publisher, following, ids) -> None:
    for n in (1, 2):
        publisher.pushes(n)
        following.look()
    assert following.build()[0].build_id == ids[0]
    assert publisher.tables_fetched() == 2  # the first build was still here
    log = following._lake / "builds/serving_log.jsonl"
    assert log.read_bytes() == publisher.held[2]["builds/serving_log.jsonl"]


def test_an_older_copy_of_the_dataset_is_not_followed(publisher, following, ids) -> None:
    publisher.pushes(1)
    following.look()
    publisher.pushes(0)
    state = following.look()
    assert state.build_id == ids[1]
    assert "that dataset is the older one; nothing was taken" in state.problem


def test_a_lake_that_served_a_build_of_its_own_keeps_it(server, following, publisher, ids) -> None:
    log = server.project.lake() / "builds/serving_log.jsonl"
    append_record(log, {"at": "2026-04-01", "action": "serve", "to": ids[0], "from": ids[0]})
    publisher.pushes(1)
    state = following.look()
    assert state.build_id == ids[0] and "served a build of its own" in state.problem


def cut_short(publisher, tmp_path) -> None:
    held = publisher.api.repos[KEPT]
    for name in [name for name in held if name.endswith(".parquet")]:
        held[name] = held[name][:-40]


def other_rows(publisher, tmp_path) -> None:
    copy_there(publisher, tmp_path, "select * replace (orders + 1 as orders)")


def other_manifest(publisher, tmp_path) -> None:
    held = publisher.api.repos[KEPT]
    name = f"builds/{held['builds/LATEST'].decode().strip()}/manifest.json"
    manifest = json.loads(held[name])
    manifest["pinned"]["engines"]["duckdb"] = "0"
    held[name] = json.dumps(manifest).encode()


@pytest.mark.parametrize(
    ("harm", "said"),
    [
        (cut_short, "can't be read"),
        (other_rows, "holds other rows of marts.fct_daily_sales"),
        (other_manifest, "the manifest was changed after it was written"),
    ],
)
def test_a_damaged_build_is_refused_and_fetched_only_once(
    publisher, following, ids, tmp_path, harm, said
) -> None:
    publisher.pushes(1)
    harm(publisher, tmp_path)
    state = following.look()
    assert state.build_id == ids[0] and said in state.problem
    assert not (following._lake / "builds" / ids[1]).exists()
    fetched = len(publisher.api.fetched)
    assert following.look() == state.__class__(ids[0], state.built_at, *_told(following))
    assert len(publisher.api.fetched) == fetched
    publisher.pushes(1)  # mended there
    assert following.look().build_id == ids[1]


def _told(following):
    state = following.state()
    return state.looked_at, state.problem


def gone_public(publisher) -> None:
    publisher.api.private = False


def out_of_reach(publisher) -> None:
    publisher.api.trouble = [httpx2.ConnectError("no route")] * 20


def nothing_served(publisher) -> None:
    del publisher.api.repos[KEPT]["builds/LATEST"]


def log_of_another(publisher) -> None:
    held = publisher.api.repos[KEPT]
    held["builds/LATEST"] = publisher.held[0]["builds/LATEST"]


@pytest.mark.parametrize(
    ("trouble", "said"),
    [
        (gone_public, "is not private"),
        (out_of_reach, "no route"),
        (nothing_served, "names no build in use yet"),
        (log_of_another, "which build is in use can't be told"),
    ],
)
def test_a_look_that_fails_leaves_the_build_in_use_and_says_so(
    publisher, following, ids, trouble, said
) -> None:
    publisher.pushes(1)
    trouble(publisher)
    state = following.look()
    assert state.build_id == ids[0] and said in state.problem
    assert state.looked_at is not None and count(following) > 0


def test_a_dataset_made_public_during_the_fetch_moves_nothing(
    publisher, following, ids, monkeypatch
) -> None:
    publisher.pushes(1)
    fetch = publisher.api.hf_hub_download

    def then_public(repo, name, *args, **more):
        publisher.api.private = not name.endswith(".parquet") and publisher.api.private
        return fetch(repo, name, *args, **more)

    monkeypatch.setattr(publisher.api, "hf_hub_download", then_public)
    state = following.look()
    assert state.build_id == ids[0] and "is not private any more" in state.problem


def with_a_note(d) -> None:
    d["schema"][0]["properties"].append(
        {"name": "note", "physicalType": "VARCHAR", "logicalType": "string", "description": "It."}
    )


def of_another_type(d) -> None:
    columns(d)["orders"].update(physicalType="INTEGER")


def of_another_major_version(d) -> None:
    d.update(version="2.0.0")


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (with_a_note, "marts.fct_daily_sales has no note"),
        (of_another_type, "orders is BIGINT in marts.fct_daily_sales, not INTEGER"),
        (of_another_major_version, "made under version 1.0.0 of its contract, not 2.0.0"),
    ],
)
def test_a_build_that_lacks_what_the_code_needs_is_refused_before_its_tables_come(
    server, publisher, change, said
) -> None:
    server.edit(MART, change)
    with pytest.raises(ValueError, match=said):
        Following(server.project).build()
    assert publisher.tables_fetched() == 0


def test_a_server_stays_on_its_build_when_another_ones_code_goes_on(
    server, publisher, following, ids, monkeypatch
) -> None:
    """Two in one lake, of which one has the newer code."""
    publisher.pushes(1)
    other = Following(server.project)
    monkeypatch.setattr(following, "_tables", server.edit(MART, with_a_note).tables)
    assert other.look().build_id == ids[1]
    state = following.state()
    assert state.build_id == ids[0] and "has no note" in state.problem
    assert following.build()[1].is_file()


def test_two_servers_in_one_lake_bring_a_build_once(server, publisher, following, ids) -> None:
    other = Following(server.project)
    before = publisher.tables_fetched()
    publisher.pushes(1)
    with run.one_at_a_time(server.project.lake()):
        state = other.look()
        assert state.build_id == ids[0] and "is running" in state.problem
        assert other._due < time.monotonic() + follow.AGAIN_S  # not in an hour
    looks = [threading.Thread(target=one.look) for one in (following, other)]
    for look in looks:
        look.start()
    for look in looks:
        look.join()
    assert publisher.tables_fetched() == before + 1
    assert {one.build()[0].build_id for one in (following, other)} == {ids[1]}


def test_a_look_that_was_stopped_halfway_is_finished_by_the_next(
    server, publisher, following, ids, monkeypatch
) -> None:
    publisher.pushes(1)
    replace = os.replace

    def stopped(source, target):
        if target == server.project.lake() / "builds/LATEST":
            raise KeyboardInterrupt
        replace(source, target)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", stopped)
        with pytest.raises(KeyboardInterrupt):
            following.look()
    assert following.build()[0].build_id == ids[0]
    fetched = publisher.tables_fetched()
    assert following.look().build_id == ids[1]
    assert publisher.tables_fetched() == fetched


def test_only_what_earlier_looks_brought_is_taken_away(tmp_path) -> None:
    builds = tmp_path / "builds"
    for name, file in (("a", "served"), ("b", "served"), ("own", "warehouse"), ("asked", "served")):
        (builds / name).mkdir(parents=True)
        (builds / name / f"{file}.duckdb").touch()
    for name in ("a", "b", "c", "own"):
        append_record(builds / remote.FOLLOWED, {"build_id": name})
    for name in (".pull-killed", ".pull-now"):
        (tmp_path / name).mkdir()
    os.utime(tmp_path / ".pull-killed", (0, 0))
    remote._tidy(tmp_path, {"b", "c"})
    assert {p.name for p in builds.iterdir() if p.is_dir()} == {"b", "own", "asked"}
    assert [p.name for p in tmp_path.glob(".pull-*")] == [".pull-now"]


def test_an_empty_lake_says_why_it_has_no_answer(server, publisher) -> None:
    publisher.api.private = False
    following = Following(server.project)
    for _ in range(2):
        with pytest.raises(ValueError, match="is not private"):
            following.build()
    assert following.state().build_id is None
    publisher.api.private = True
    with pytest.raises(ValueError, match="is not private"):
        following.build()  # asked again in a minute, not for each answer
    assert following.look().problem is None


def test_newer_code_waits_for_the_build_that_goes_with_it(server, publisher, ids) -> None:
    lake = server.project.lake()
    Following(server.project).look()
    manifest = lake / "builds" / ids[0] / "manifest.json"
    held = json.loads(manifest.read_text())
    held["contracts"]["fct_daily_sales"] = "0.9.0"  # what is here was made under an older contract
    manifest.chmod(0o644)
    manifest.write_text(json.dumps(held))
    following = Following(server.project)
    with pytest.raises(ValueError, match="made under version 0.9.0"):
        following.build()
    publisher.pushes(1)
    assert Following(server.project).build()[0].build_id == ids[1]


def test_a_project_that_keeps_no_builds_has_none_to_follow(server) -> None:
    datasets = {"shop-lake-orders": {"files": ["eval/*"]}}
    server.edit("covenant.yaml", lambda d: d["remote"].update(datasets=datasets))
    with pytest.raises(ValueError, match="no dataset under remote: has served: true"):
        Following(server.project)


def test_pull_newer_looks_once(server, publisher, following, ids, capsys) -> None:
    publisher.pushes(1)
    pull = ["--root", str(server.root), "pull"]
    assert main([*pull, "--newer"]) == 0
    assert capsys.readouterr().out == f"In use here: {ids[1]}\n"
    publisher.api.private = False
    assert main([*pull, "--newer"]) == 1
    assert "Nothing newer was taken: owner/shop-lake-served is not" in capsys.readouterr().err
    assert main([*pull, "--newer", "shop-lake-served"]) == 1
    assert "so it takes no name" in capsys.readouterr().err


@contextmanager
def files_up_to(size: int):
    """No file may grow past `size`, as on a disk that is nearly full."""
    before = resource.getrlimit(resource.RLIMIT_FSIZE)
    ignored = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (size, before[1]))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, before)
        signal.signal(signal.SIGXFSZ, ignored)


def no_room(monkeypatch, size: int) -> None:
    """There is room for what is fetched, and not for the DuckDB file that is made of it."""
    take = kept.take

    def tight(*args):
        with files_up_to(size):
            take(*args)

    monkeypatch.setattr(kept, "take", tight)


@pytest.mark.parametrize("size", [8_192, 100_000, 400_000])
def test_a_disk_that_fills_up_never_leaves_an_empty_build(
    publisher, following, ids, monkeypatch, size
) -> None:
    publisher.pushes(1)
    with monkeypatch.context() as patched:
        no_room(patched, size)
        state = following.look()
    assert state.build_id == ids[0] and state.problem
    assert not (following._lake / "builds" / ids[1]).exists()
    assert count(following) == 18


def test_trouble_of_this_machine_is_no_damage_and_is_tried_again(
    publisher, following, ids, monkeypatch
) -> None:
    publisher.pushes(1)
    take = kept.take
    with monkeypatch.context() as patched:
        no_room(patched, 8_192)
        full = following.look().problem
        patched.setattr(kept, "take", lambda directory, limit: take(directory, "1MB"))
        small = following.look().problem
    for said in (full, small):
        assert "could not be put together on this machine" in said
        assert "damaged" not in said and "Delete" not in said
    assert "IOException" in full
    assert following.look().build_id == ids[1]
