"""What is kept of earlier builds and who may read it: going back on a machine that starts empty,
exports for a project's own readers, releases from before covenant, and files read at a store. With
real dbt."""

import json
from datetime import UTC, datetime

import duckdb
import httpx2
import pytest
from builds import HEADER, KEPT, SERVED, ask, land, pushed, row, served
from conftest import Api, Shop, custom

from covenant.build import kept, release, run
from covenant.build.adopt import adopt
from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.build.staged import Staged, prepare
from covenant.cli import main
from covenant.lake import exports, fixed, remote
from covenant.lake.huggingface import HuggingFace
from covenant.lake.remote import RemoteError, Unsteady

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


def test_a_table_that_is_never_copied_is_still_guarded_by_its_rows(
    built, kept_store, tmp_path, monkeypatch
) -> None:
    built.edit(MART, lambda d: custom(d["schema"][0], "keepNoCopy", "a person may ask for it"))
    built.sync()
    build(built.project)
    assert covenant(built, "push") == 0
    assert not [n for n in kept_store.api.repos[KEPT] if n.endswith(".parquet")]
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "empty"))
    assert covenant(built, "pull") == 0
    land(built, b"".join(built.sample.splitlines(keepends=True)[:55]))
    with pytest.raises(BuildHeld, match=f"{TABLE} lost"):
        build(built.project)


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


def test_a_private_build_prints_no_value(built, capfd) -> None:
    land(built, HEADER + row("B1", amount="secret-7"), "2026-02")
    assert covenant(built, "build") == 1
    assert "secret-7" in "".join(capfd.readouterr())
    built.edit("covenant.yaml", lambda d: d["build"].update(private=True))
    assert covenant(built, "build") == 1
    said = "".join(capfd.readouterr())
    assert "secret-7" not in said and "amount" in said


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
