"""A server that takes up the newest served build while it runs (lake/follow.py): against a made-up
Hugging Face, with builds that dbt made once."""

import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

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
    """What a publisher's dataset held after each of four pushes: a build, a newer one, the first
    again once the second was rolled back, and a third."""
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
    land(shop, shop.sample + MORE + MORE.replace(b"9001,2026-03-01", b"9002,2026-03-02"))
    third = run.build(shop.project).build_id
    held.append(dict(pushed(shop, there).api.repos[KEPT]))
    return (first, second, third), held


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
def ids(published) -> tuple[str, str, str]:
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


def here(lake) -> set[str]:
    return {path.name for path in (lake / "builds").iterdir() if path.is_dir()}


@pytest.fixture
def days_pass(monkeypatch):
    """What nobody needs any more has been so for a day."""
    return lambda: monkeypatch.setattr(remote, "LEFT_FOR_S", -1)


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
    assert (again := following.look()).problem == state.problem and again.refusal is None
    assert len(publisher.api.fetched) == fetched
    publisher.pushes(1)  # mended there
    assert following.look().build_id == ids[1]


def gone_public(publisher) -> None:
    publisher.api.private = False


def out_of_reach(publisher) -> None:
    publisher.api.trouble = [httpx2.ConnectError("no route")] * 20


def nothing_served(publisher) -> None:
    del publisher.api.repos[KEPT]["builds/LATEST"]


def log_of_another(publisher) -> None:
    held = publisher.api.repos[KEPT]
    held["builds/LATEST"] = publisher.held[0]["builds/LATEST"]


def another_folder(publisher) -> None:
    """The dataset says of itself which folder of a lake it means."""
    held, folder = publisher.api.repos[KEPT], "../elsewhere"
    line = json.loads(held["builds/serving_log.jsonl"].splitlines()[-1]) | {"to": folder}
    held["builds/serving_log.jsonl"] += json.dumps(line).encode() + b"\n"
    held["builds/LATEST"] = folder.encode()


@pytest.mark.parametrize(
    ("trouble", "said"),
    [
        (another_folder, "builds/LATEST in owner/shop-lake-served names no build"),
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
    server, publisher, following, ids, monkeypatch, days_pass
) -> None:
    """Two in one lake, of which one has the newer code."""
    other, tables = Following(server.project), following._tables
    monkeypatch.setattr(following, "_tables", server.edit(MART, with_a_note).tables)
    days_pass()
    for n, build_id in ((1, ids[1]), (3, ids[2])):
        publisher.pushes(n)
        assert other.look().build_id == build_id
        other.look()  # which clears up
        state = following.state()
        assert state.build_id == ids[0] and "has no note" in state.problem
        assert count(following) == 18
    monkeypatch.setattr(following, "_tables", tables)
    assert following.build()[0].build_id == ids[2]
    other.look()
    assert here(following._lake) == {ids[1], ids[2]}


def test_a_file_that_a_server_gave_out_stays_for_a_day(
    publisher, following, ids, days_pass
) -> None:
    """A query may open it late, or put what does not fit into memory beside it."""
    file = following.build()[1]
    for n in (1, 3, 3):
        publisher.pushes(n)
        following.look()
    with duckdb.connect(str(file), read_only=True) as late:
        assert late.execute(COUNT).fetchone() == (18,)
    days_pass()
    following.look()
    assert here(following._lake) == {ids[1], ids[2]}


@pytest.mark.parametrize("cleared", [False, True])
def test_a_build_that_a_person_pulls_stays(
    server, publisher, following, ids, days_pass, monkeypatch, cleared
) -> None:
    monkeypatch.setattr(remote, "open_store", lambda config: HuggingFace(publisher.api))
    if cleared:
        days_pass()
    for n in (1, 3, 3):
        publisher.pushes(n)
        following.look()
    assert (ids[0] in here(following._lake)) is not cleared
    assert main(["--root", str(server.root), "pull", "--build", ids[0]]) == 0
    days_pass()
    following.look()
    assert here(following._lake) == {*ids}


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


# A look in a process of its own, which is killed as it is about to call something, or once it did.
KILLED = """
import os, signal, sys
from pathlib import Path
from covenant.build import kept
from covenant.lake import follow, remote
from covenant.lake.folder import Folder
from covenant.project import Project

root, there, module, name, when, arg = sys.argv[1:]
class There(Folder):
    def home(self, dataset): return Path(there)
follow.open_store = lambda config: There()
remote.LEFT_FOR_S = -1
module = {"kept": kept, "remote": remote, "os": os}[module]
called = getattr(module, name)
def killed(*args, **more):
    meant = arg in str(args)
    if meant and when == "before": os.kill(os.getpid(), signal.SIGKILL)
    made = called(*args, **more)
    if meant: os.kill(os.getpid(), signal.SIGKILL)
    return made
setattr(module, name, killed)
follow.Following(Project.load(root)).look()
"""


def look_killed(server, publisher, tmp_path, *where) -> None:
    there = tmp_path / "there"
    shutil.rmtree(there, ignore_errors=True)
    for name, content in publisher.api.repos[KEPT].items():
        (there / name).parent.mkdir(parents=True, exist_ok=True)
        (there / name).write_bytes(content)
    done = subprocess.run(
        [sys.executable, "-c", KILLED, server.root, there, *where], capture_output=True, text=True
    )
    assert done.returncode == -signal.SIGKILL, done.stderr


@pytest.mark.parametrize(
    ("where", "then"),
    [
        (("kept", "take", "after", ""), 0),  # nothing is in its place yet
        (("remote", "_grow", "before", ""), 0),  # the build is, and nothing names it
        (("os", "replace", "after", "builds/LATEST"), 1),
    ],
)
def test_a_look_that_is_killed_is_finished_by_the_next(
    server, publisher, following, ids, tmp_path, days_pass, where, then
) -> None:
    publisher.pushes(1)
    look_killed(server, publisher, tmp_path, *where)
    assert following.build()[0].build_id == ids[then] and count(following) == 18 + then
    assert following.look().problem is None
    assert following.build()[0].build_id == ids[1] and count(following) == 19
    assert not [*following._lake.glob(".follow-*")]
    publisher.pushes(3)
    following.look()
    days_pass()
    following.look()
    assert here(following._lake) == {ids[1], ids[2]}


def test_a_cleaning_up_that_is_killed_is_finished_by_the_next(
    server, publisher, following, ids, tmp_path
) -> None:
    for n in (1, 3):
        publisher.pushes(n)
        following.look()
    look_killed(server, publisher, tmp_path, "os", "unlink", "after", "served.duckdb")
    assert here(following._lake) == {ids[1], ids[2]}
    assert [*following._lake.glob(".follow-*")]
    following.look()
    assert not [*following._lake.glob(".follow-*")]


def test_only_what_earlier_looks_brought_is_taken_away(tmp_path) -> None:
    builds, log = tmp_path / "builds", tmp_path / "builds" / remote.FOLLOWED

    def line(day: int, action: str, name: str, before: str | None = None) -> None:
        at = f"{datetime.now(UTC) - timedelta(days=day, minutes=1):%FT%TZ}"
        entry = {"at": at, "action": action, "build_id": name}
        append_record(log, entry | ({"before": before} if action == "use" else {}))

    brought = ("gone", "late", "read", "old", "now", "never", "tried", "own", "asked")
    for name in (*brought, "pulled"):
        (builds / name).mkdir(parents=True)
        (builds / name / "manifest.json").touch()
        (builds / name / ("warehouse.duckdb" if name == "own" else "served.duckdb")).touch()
        if name not in ("pulled", "tried"):
            line(9, "bring", name)
    line(8, "keep", "asked")
    with log.open("a") as file:
        file.write('{"at": "2026-')  # a full disk
    line(5, "use", "gone")
    line(4, "use", "read", "gone")
    line(3, "use", "late", "read")
    line(2, "use", "old", "late")
    line(0, "use", "now", "old")
    line(0, "bring", "tried")
    (builds / "LATEST").write_text("now")
    for name in (".pull-killed", ".pull-now", ".follow-killed"):
        (tmp_path / name).mkdir()
    os.utime(tmp_path / ".pull-killed", (0, 0))
    whole = here(tmp_path)
    with run.one_at_a_time(tmp_path):
        remote.tidy(tmp_path)  # a look is under way
    assert here(tmp_path) == whole and (tmp_path / ".follow-killed").is_dir()
    with remote.lease(builds / "read"):
        remote.tidy(tmp_path)
    assert here(tmp_path) == whole - {"gone", "never"}
    assert {p.name for p in tmp_path.iterdir()} == {"builds", ".pull-now"}
    remote.tidy(tmp_path)
    assert here(tmp_path) == whole - {"gone", "never", "read"}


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


def test_a_refusal_under_the_contracts_is_told_through_an_outage(
    server, publisher, following, ids, monkeypatch
) -> None:
    tables = following._tables
    monkeypatch.setattr(following, "_tables", server.edit(MART, with_a_note).tables)
    publisher.pushes(1)
    refused = following.look()
    assert "has no note" in refused.refusal and refused.problem == refused.refusal
    out_of_reach(publisher)
    out = following.look()
    assert "no route" in out.problem and out.refusal == refused.refusal
    publisher.api.trouble = []
    monkeypatch.setattr(following, "_tables", tables)
    taken = following.look()
    assert (taken.build_id, taken.problem, taken.refusal) == (ids[1], None, None)
    out_of_reach(publisher)
    assert following.look().refusal is None


def test_a_build_gone_back_to_here_is_told_by_the_server_that_runs(
    server, publisher, following, ids
) -> None:
    publisher.pushes(1)
    assert following.look().problem is None
    run.rollback(server.project.lake(), ids[0], "looked wrong here", server.tables)
    state = following.look()
    assert state.build_id == ids[0] and "served a build of its own" in state.problem
    assert state.problem == Following(server.project).look().problem


def test_latest_is_on_the_disk_before_it_moves(publisher, following, monkeypatch) -> None:
    """As where a build moves it: else a power cut may leave an empty one."""
    synced, sync = set(), os.fsync
    monkeypatch.setattr(os, "fsync", lambda file: synced.add(os.fstat(file).st_ino) or sync(file))
    publisher.pushes(1)
    following.look()
    assert (following._lake / "builds/LATEST").stat().st_ino in synced


def test_a_reader_gets_a_table_of_every_build_from_one_folder(published, tmp_path) -> None:
    ids, held = published
    for name, content in held[3].items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(content)
    table = f"'{tmp_path}/served/marts/fct_daily_sales/*/*/*.parquet'"
    rows = f"from read_parquet({table}, hive_partitioning = true)"
    with duckdb.connect() as con:
        found = con.execute(f"select build, count(*) {rows} group by all").fetchall()
        one = con.execute(f"select count(*) {rows} where build = '{ids[1]}'").fetchone()
        later = con.execute(f"select count(*) {rows} where build_date > '2999-01-01'").fetchone()
    assert dict(found) == {ids[0]: 18, ids[1]: 19, ids[2]: 20} and one == (19,) and later == (0,)
