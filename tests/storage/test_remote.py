"""The lake off this machine, against a made-up Hugging Face: private or nothing. No network.

From QuantFlux's test_backup.py, with a push from another machine in between from wine-registry's.
"""

import hashlib
import json
import sys
import traceback
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from conftest import Api
from huggingface_hub import HfApi, set_client_factory
from huggingface_hub.utils import _http

from covenant.build import kept
from covenant.cli import main
from covenant.lake import huggingface, remote
from covenant.lake.huggingface import HuggingFace
from covenant.lake.remote import AnotherLedger, NotPrivate, RemoteError, pull, push
from covenant.project import Dataset, Remote

ORDERS = Dataset(sources=["shop-orders"])
RECORDS = Dataset(files=["eval/**/*", "builds/serving_log.jsonl"])
LEDGER = Dataset(fixed=["ledger/**/*.json"])
REPO = "owner/shop-lake-orders"


@pytest.fixture
def api() -> Api:
    return Api()


@pytest.fixture
def store(api: Api) -> HuggingFace:
    return HuggingFace(api)  # type: ignore[arg-type]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _raw(lake: Path, body: str) -> str:
    sha = hashlib.sha256(body.encode()).hexdigest()
    _write(lake / "raw" / sha, body)
    return sha


def _landing(lake: Path, load: str, accepted: bool, *raw: str) -> Path:
    path = lake / "landing/shop-orders" / f"{load}.json"
    fetches = [{"sha256": sha} for sha in raw]
    _write(path, json.dumps({"fetches": fetches, "manifest": load if accepted else None}))
    return path


def _load(lake: Path, source: str, body: str) -> str:
    """One made-up accepted load; the name of its raw file."""
    sha = _raw(lake, body)
    _write(
        lake / "manifests" / source / f"{body}.json", json.dumps({"raw_sha256": sha, "pages": []})
    )
    if source == "shop-orders":
        _landing(lake, body, True, sha)
    return f"raw/{sha}"


def _decision(second: int, version: str) -> str:
    return json.dumps({"at": f"2026-12-20T06:00:{second:02}+00:00", "version": version}) + "\n"


def test_what_is_pushed_comes_back_whole_and_only_the_new_is_sent(tmp_path, api, store) -> None:
    lake = tmp_path / "lake"
    raw = _load(lake, "shop-orders", "one")
    other = _load(lake, "elsewhere", "filing")
    _write(lake / "rejected" / "shop-orders.jsonl", "a\n")
    assert push(store, lake, REPO, ORDERS) == 4
    held = api.repos[REPO]
    assert raw in held and other not in held  # another source's bytes stay out
    # The bytes went first, then what is set aside, then the manifests that name either.
    manifest, landing = (f"{kind}/shop-orders/one.json" for kind in ("manifests", "landing"))
    assert api.commits == [[raw], ["rejected/shop-orders.jsonl"], [landing, manifest]]

    second = _load(lake, "shop-orders", "two")
    before = len(api.commits)
    push(store, lake, REPO, ORDERS)
    sent = [name for commit in api.commits[before:] for name in commit]
    assert second in sent and raw not in sent

    fresh = tmp_path / "fresh"
    assert pull(store, fresh, REPO, ORDERS) == len(held)
    for name, body in held.items():
        assert (fresh / name).read_bytes() == body
    assert sorted(p.name for p in fresh.iterdir()) == ["landing", "manifests", "raw", "rejected"]
    assert pull(store, fresh, REPO, ORDERS) == 0


def test_a_dataset_that_is_not_there_is_refused_until_a_push_makes_it(tmp_path, store) -> None:
    lake = tmp_path / "lake"
    with pytest.raises(RemoteError, match=f"{REPO} is not there, or your key may not read it"):
        pull(store, lake, REPO, ORDERS)
    assert push(store, lake, REPO, ORDERS) == 0  # with nothing to keep yet, it makes it too
    assert pull(store, lake, REPO, ORDERS) == 0


@pytest.mark.parametrize("private", [False, None, "false", 1])
def test_a_dataset_not_said_to_be_private_gets_and_gives_nothing(
    tmp_path, api, store, private
) -> None:
    lake = tmp_path / "lake"
    _load(lake, "shop-orders", "one")
    api.private = private
    api.repos[REPO] = {"raw/" + "0" * 64: b"x"}
    for move in (push, pull):
        with pytest.raises(NotPrivate, match="is not private"):
            move(store, lake, REPO, ORDERS)
    assert api.commits == [] and not (lake / "raw" / ("0" * 64)).exists()


@pytest.mark.parametrize("move", [push, pull])
def test_a_dataset_made_public_meanwhile_gets_and_gives_no_more(
    tmp_path, api, store, monkeypatch, move
) -> None:
    monkeypatch.setattr(remote, "PER_COMMIT", 1)
    full, lake = tmp_path / "full", tmp_path / "lake"
    for body in ("one", "two"):
        _load(full, "shop-orders", body)
    raw = [name for name in remote.kept(full, ORDERS)[0] if name.startswith("raw/")]
    if move is pull:
        push(store, full, REPO, ORDERS)
        lake.mkdir()
    before, state, asked = len(api.commits), store.state, []

    def made_public(name):
        asked.append(name)
        return (len(asked) <= 2, state(name)[1])

    monkeypatch.setattr(store, "state", made_public)
    with pytest.raises(NotPrivate, match=r"private any more; the pu.* stopped after 1 file"):
        move(store, full if move is push else lake, REPO, ORDERS)
    if move is push:
        (sent,) = api.commits[before:]
        assert sent[0] in raw
    else:
        assert len(list((lake / "raw").iterdir())) == 1 and not (lake / "manifests").exists()


def test_a_push_says_when_the_dataset_was_public_at_its_end(
    tmp_path, api, store, monkeypatch
) -> None:
    lake = tmp_path / "lake"
    _write(lake / "rejected" / "shop-orders.jsonl", "a\n")
    commit = store.commit

    def then_public(*given):
        api.private = False
        return commit(*given)

    monkeypatch.setattr(store, "commit", then_public)
    with pytest.raises(NotPrivate, match="stopped after 1 file"):
        push(store, lake, REPO, ORDERS)


def test_a_pull_says_when_the_dataset_was_public_at_its_end(
    tmp_path, api, store, monkeypatch
) -> None:
    full, lake = tmp_path / "full", tmp_path / "lake"
    _load(full, "shop-orders", "one")
    push(store, full, REPO, ORDERS)
    fetch = store.fetch

    def public_at_the_last(*given):
        if given[1].startswith("manifests/"):
            api.private = False
        return fetch(*given)

    monkeypatch.setattr(store, "fetch", public_at_the_last)
    with pytest.raises(NotPrivate, match="the pull stopped after [1-9] file"):
        pull(store, lake, REPO, ORDERS)
    # With nothing to take, nothing was read of it, so there is nothing to ask again about.
    api.private, asked = True, []
    monkeypatch.setattr(store, "fetch", fetch)
    state = store.state
    monkeypatch.setattr(store, "state", lambda name: asked.append(name) or state(name))
    assert pull(store, lake, REPO, ORDERS) == 0 and asked == [REPO]


def test_a_key_with_a_stray_character_is_not_printed(api, store, monkeypatch) -> None:
    def refused(**_: object) -> None:
        raise httpx2.LocalProtocolError("Illegal header value b'Bearer hf_madeUp\\n'")

    monkeypatch.setattr(api, "whoami", refused)
    with pytest.raises(RemoteError, match="stray space or line end in HF_TOKEN") as caught:
        store.owner()
    assert "hf_madeUp" not in "".join(traceback.format_exception(caught.value))


@pytest.fixture
def hub(monkeypatch):
    """The real client on answers of ours, each a status or None for a dropped line; it waits for
    nothing. What it was asked is in `asked`."""
    asked, answers = [], {}

    def answer(request: httpx2.Request) -> httpx2.Response:
        asked.append(f"{request.method} {request.url.path}")
        found = next((a for path, a in answers.items() if path in str(request.url)), 404)
        if found is None:
            raise httpx2.ConnectError("reset", request=request)
        if isinstance(found, int):
            return httpx2.Response(found, request=request)
        return httpx2.Response(200, json=found, request=request)

    monkeypatch.setattr(_http.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(remote, "WAITS_S", (0, 0))
    before = _http._GLOBAL_CLIENT_FACTORY
    set_client_factory(lambda: httpx2.Client(transport=httpx2.MockTransport(answer)))
    api = HfApi(token="hf_madeUp", endpoint="http://hub.invalid")  # noqa: S106
    yield SimpleNamespace(store=HuggingFace(api), asked=asked, answers=answers)
    set_client_factory(before)


@pytest.mark.parametrize(("status", "again"), [(None, 3), (429, 3), (500, 3), (503, 3), (403, 1)])
def test_a_download_is_tried_again_as_any_other_request(
    hub, tmp_path, monkeypatch, status, again
) -> None:
    hub.answers["resolve"] = status
    tried = []

    def fetch():
        tried.append(1)
        return hub.store.fetch("o/d", "a.parquet", "0" * 40, tmp_path)

    with pytest.raises(RemoteError, match="reset" if status is None else str(status)):
        remote.steadily(fetch)
    assert len(tried) == again


def test_an_upload_that_fails_prints_no_address_that_is_signed(
    hub, tmp_path, monkeypatch, caplog
) -> None:
    monkeypatch.setattr("huggingface_hub._commit_api.is_xet_available", lambda: False)
    (tmp_path / "a.parquet").write_bytes(b"PAR1" * 9)
    sha = hashlib.sha256(b"PAR1" * 9).hexdigest()
    signed = "http://store.invalid/a?X-Amz-Signature=madeUp&X-Amz-Expires=900"
    to = {"oid": sha, "size": 36, "actions": {"upload": {"href": signed, "header": {}}}}
    hub.answers |= {
        "preupload": {"files": [{"path": "a.parquet", "uploadMode": "lfs", "shouldIgnore": False}]},
        "batch": {"objects": [to]},
        "store.invalid": 503,
    }
    with pytest.raises(remote.Unsteady, match="503 .* 'http://store.invalid/a'") as caught:
        hub.store.commit("o/d", {"a.parquet": tmp_path / "a.parquet"}, "x", "0" * 40)
    assert "PUT /a" in hub.asked and "store.invalid/a" in caplog.text
    said = caplog.text + "".join(traceback.format_exception(caught.value))
    assert "madeUp" not in said


def test_a_store_that_answers_private_in_words_is_not_believed(store, monkeypatch) -> None:
    monkeypatch.setattr(store, "state", lambda name: ("false", "0"))
    with pytest.raises(NotPrivate):
        remote.private_state(store, REPO)


def test_a_log_there_keeps_the_lines_of_every_machine(tmp_path, api, store) -> None:
    lake = tmp_path / "lake"
    log = "builds/serving_log.jsonl"
    first, second, third = (_decision(n, f"build-{n}") for n in (1, 2, 3))
    _write(lake / log, first)
    _write(lake / "eval" / "trials" / "s" / "a.json", "{}")
    assert push(store, lake, REPO, RECORDS) == 2
    api.repos[REPO][log] = (first + second).encode()
    _write(lake / log, first + third)  # as long, with another line
    push(store, lake, REPO, RECORDS)
    assert api.repos[REPO][log].decode() == first + second + third
    commits = len(api.commits)
    assert pull(store, lake, REPO, RECORDS) == 0  # its own copy stays as it is
    assert (lake / log).read_text() == first + third
    _write(lake / log, first)
    push(store, lake, REPO, RECORDS)  # what it lacks is no reason to take a line away
    assert api.repos[REPO][log].decode() == first + second + third
    assert log not in [name for commit in api.commits[commits:] for name in commit]


def test_a_damaged_or_missing_raw_file_is_never_sent(tmp_path, api, store) -> None:
    lake = tmp_path / "lake"
    raw = _load(lake, "shop-orders", "one")
    for spoil, said in (
        (lambda path: path.write_text("on"), "holds other bytes than its name says"),
        (lambda path: path.unlink(), "is missing from the lake"),
    ):
        spoil(lake / raw)
        with pytest.raises(ValueError, match=f"nothing was sent: {raw} {said}"):
            push(store, lake, REPO, ORDERS)
    assert api.repos[REPO] == {}


def test_a_damaged_raw_file_there_is_not_taken_in_nor_its_manifest(tmp_path, api, store) -> None:
    raw = _load(tmp_path / "one", "shop-orders", "one")
    push(store, tmp_path / "one", REPO, ORDERS)
    api.repos[REPO][raw] = b"on"
    with pytest.raises(ValueError, match=f"other bytes under {raw} than its name says. Delete"):
        pull(store, tmp_path / "two", REPO, ORDERS)
    assert not (tmp_path / "two" / raw).exists() and not (tmp_path / "two/manifests").exists()


def test_every_page_and_the_bytes_of_a_refused_load_are_kept(tmp_path, api, store) -> None:
    lake = tmp_path / "lake"
    pages = [_raw(lake, body) for body in ("page 1", "page 2")]
    held = {"raw_sha256": pages[0], "pages": [{"raw_sha256": sha} for sha in pages]}
    _write(lake / "manifests/shop-orders/paged.json", json.dumps(held))
    refused = _raw(lake, "refused")
    _landing(lake, "refused", False, refused)
    push(store, lake, REPO, ORDERS)
    assert {f"raw/{sha}" for sha in (*pages, refused)} <= api.repos[REPO].keys()


def test_all_files_are_sent_however_many_commits_that_takes(
    tmp_path, api, store, monkeypatch
) -> None:
    monkeypatch.setattr(remote, "PER_COMMIT", 2)
    for n in range(5):
        _load(tmp_path / "lake", "shop-orders", f"load {n}")
    assert push(store, tmp_path / "lake", REPO, ORDERS) == len(api.repos[REPO]) == 15


def test_a_day_of_a_ledger_goes_whole_or_not_at_all(tmp_path, api, store, monkeypatch) -> None:
    monkeypatch.setattr(remote, "PER_COMMIT", 1)
    names = [f"ledger/one/{name}.json" for name in ("intent", "order", "proposal")]
    for name in names:
        _write(tmp_path / name, "{}")
    assert push(store, tmp_path, REPO, LEDGER) == 3
    assert api.commits == [names]
    assert push(store, tmp_path, REPO, LEDGER) == 0 and len(api.commits) == 1


@pytest.mark.parametrize("other", ["missing", "changed"])
@pytest.mark.parametrize("size", [1, 200])  # kept in Git, and outside it
def test_two_ledgers_never_become_one(tmp_path, api, store, other, size) -> None:
    here, there, fresh = (tmp_path / name for name in ("here", "there", "fresh"))
    _write(here / "ledger/one/1.json", "a" * size)
    push(store, here, REPO, LEDGER)
    held = dict(api.repos[REPO])
    if other == "changed":
        _write(there / "ledger/one/1.json", "b" * size)
    _write(there / "ledger/one/2.json", "c")
    with pytest.raises(AnotherLedger, match=r"holds 1 file\(s\) under fixed: that this lake lacks"):
        push(store, there, REPO, LEDGER)
    assert api.repos[REPO] == held
    assert pull(store, fresh, REPO, LEDGER) == 1
    _write(fresh / "ledger/one/2.json", "c")
    assert push(store, fresh, REPO, LEDGER) == 1


def test_a_ledger_another_machine_went_on_with_meanwhile_is_left_alone(
    tmp_path, api, store, monkeypatch
) -> None:
    _write(tmp_path / "ledger/one/1.json", "{}")
    listed = api.list_repo_tree

    def meanwhile(*args: Any, **more: Any) -> Any:
        found = list(listed(*args, **more))
        api.commits.append(["somebody else's"])
        return found

    monkeypatch.setattr(api, "list_repo_tree", meanwhile)
    with pytest.raises(RemoteError, match="412"):
        push(store, tmp_path, REPO, LEDGER)
    assert api.repos[REPO] == {}


def test_an_accepted_load_stays_accepted_whoever_pushes_last(tmp_path, api, store) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    raw = _raw(one, "few")
    record = _landing(one, "few", False, raw)
    push(store, one, REPO, ORDERS)
    pull(store, two, REPO, ORDERS)
    refused = record.read_text()
    accepted = _landing(one, "few", True, raw).read_text()
    push(store, one, REPO, ORDERS)
    name = "landing/shop-orders/few.json"
    assert api.repos[REPO][name].decode() == accepted != refused
    assert push(store, two, REPO, ORDERS) == 0
    assert api.repos[REPO][name].decode() == accepted
    assert pull(store, two, REPO, ORDERS) == 1
    assert (two / name).read_text() == accepted


def test_a_load_set_aside_on_one_machine_is_set_aside_on_all(tmp_path, api, store) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    _load(one, "shop-orders", "body")
    log = "rejected/shop-orders.jsonl"
    first, second, third, fourth = (_decision(n, f"load-{n}") for n in (1, 2, 3, 4))
    _write(one / log, first)
    push(store, one, REPO, ORDERS)
    pull(store, two, REPO, ORDERS)
    _write(one / log, first + second)
    push(store, one, REPO, ORDERS)
    assert pull(store, two, REPO, ORDERS) == 1
    assert (two / log).read_text() == first + second
    _write(two / log, first + second + third)
    assert pull(store, two, REPO, ORDERS) == 0  # what it alone knows stays
    # Each has decided something the other does not know: both keep both, by the time.
    _write(one / log, first + second + fourth)
    push(store, one, REPO, ORDERS)
    assert pull(store, two, REPO, ORDERS) == 1
    push(store, two, REPO, ORDERS)
    pull(store, one, REPO, ORDERS)
    whole = first + second + third + fourth
    assert (one / log).read_text() == (two / log).read_text() == whole
    assert api.repos[REPO][log].decode() == whole


def test_a_pull_that_breaks_off_leaves_no_manifest_without_its_decision(
    tmp_path, api, store, monkeypatch
) -> None:
    one, two, log = tmp_path / "one", tmp_path / "two", "rejected/shop-orders.jsonl"
    _load(one, "shop-orders", "one")
    _write(two / log, _decision(1, "older"))
    _write(one / log, _decision(2, "one"))
    push(store, one, REPO, ORDERS)
    fetch = store.fetch

    def until_the_manifests(dataset, name, state, folder):
        if name.startswith("manifests/"):
            raise RemoteError("connection lost")
        return fetch(dataset, name, state, folder)

    monkeypatch.setattr(store, "fetch", until_the_manifests)
    with pytest.raises(RemoteError, match="connection lost"):
        pull(store, two, REPO, ORDERS)
    assert (two / log).read_text() == _decision(1, "older") + _decision(2, "one")


def test_a_pull_reads_the_state_it_asked_about(tmp_path, api, store, monkeypatch) -> None:
    lake, name = tmp_path / "lake", "eval/a.json"
    _write(lake / name, "old")
    push(store, lake, REPO, RECORDS)
    files = store.files

    def then_another_push(dataset, state):
        found = files(dataset, state)
        api.repos[REPO][name] = b"new"
        api.commits.append([name])
        return found

    monkeypatch.setattr(store, "files", then_another_push)
    pull(store, tmp_path / "two", REPO, RECORDS)
    assert (tmp_path / "two" / name).read_text() == "old"


@pytest.mark.parametrize("call", ["list_repo_files", "create_commit"])
def test_a_push_from_another_machine_in_between_is_found(
    tmp_path, api, store, monkeypatch, call
) -> None:
    """Before the first commit, or between two of one push."""
    lake = tmp_path / "lake"
    _load(lake, "shop-orders", "one")
    does = getattr(api, call)

    def then_another_push(*args, **more):
        done = does(*args, **more)
        api.commits.append(["from another machine"])
        return done

    monkeypatch.setattr(api, call, then_another_push)
    with pytest.raises(RemoteError, match="412: the branch moved on$"):
        push(store, lake, REPO, ORDERS)
    assert not [name for name in api.repos[REPO] if name.startswith("manifests/")]


@pytest.mark.parametrize(
    "name",
    [
        "../outside",
        "raw/../../outside",
        "/etc/passwd",
        "raw/short",
        "manifests/elsewhere/a.json",
        "eval/trials/s/a.json",
        "builds/LATEST",
        "README.md",
    ],
)
def test_a_file_that_does_not_belong_is_not_pulled(tmp_path, api, store, name) -> None:
    api.repos[REPO] = {name: b"x"}
    assert pull(store, tmp_path / "lake", REPO, ORDERS) == 0


@pytest.mark.parametrize(
    ("pattern", "said"),
    [
        ("raw/*", "reaches the files of sources"),
        ("**/*", "reaches the files of sources"),
        ("*/shop-orders/*.json", "reaches the files of sources"),
        ("[l]anding/**/*", "reaches the files of sources"),
        ("builds/../raw/*", "is not a path inside the lake"),
        ("/etc/*", "is not a path inside the lake"),
    ],
)
def test_files_of_a_source_go_by_its_terms_and_not_by_a_pattern(shop, pattern, said) -> None:
    for kind in ("files", "fixed"):
        held = {"store": "huggingface", "datasets": {"all": {kind: ["eval/**/*", pattern]}}}
        shop.edit("covenant.yaml", lambda d, held=held: d.update(remote=held))
        with pytest.raises(ValueError, match=said):
            remote.configured(shop.project)


@pytest.mark.parametrize("kind", ["files", "fixed"])
def test_files_of_ones_own_never_lie_among_the_tables_of_builds(shop, kind) -> None:
    for pattern, is_refused in (("served/*", True), ("incr*/x/*", True), ("eval/served/*", False)):
        held = {"store": "huggingface", "datasets": {"all": {"served": True, kind: [pattern]}}}
        shop.edit("covenant.yaml", lambda d, held=held: d.update(remote=held))
        with pytest.raises(ValueError, match="nothing else") if is_refused else nullcontext():
            remote.configured(shop.project)
    held["datasets"]["all"] = {kind: ["served/*"]}  # where no tables are kept
    shop.edit("covenant.yaml", lambda d: d.update(remote=held))
    assert remote.configured(shop.project)


def test_a_push_refuses_a_dataset_with_other_files_among_the_tables(tmp_path, api, store) -> None:
    api.repos[REPO] = {"served/orders.parquet": b"x", "served.md": b"x"}
    with pytest.raises(ValueError, match="holds 1 file.* such as served/orders.parquet"):
        push(store, tmp_path / "lake", REPO, Dataset(served=True))
    assert not api.commits


def _made(lake, build_id: str, at: str) -> None:
    folder = lake / "builds" / build_id
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text(json.dumps({"built_at": at}))


@pytest.mark.parametrize("root", kept.ROOTS)
def test_a_table_has_one_name_here_and_one_there(tmp_path, root) -> None:
    """The day is the one in UTC, whatever zone the machine was in."""
    _made(tmp_path, "b-1", "2026-03-01T23:30:00-05:00")
    here = f"builds/b-1/{root}/marts.a.parquet"
    there = f"{root}/marts/a/build_date=2026-03-02/build=b-1/data.parquet"
    assert kept.names_there(tmp_path, [here]) == [there] and kept.name_here(there) == here
    assert kept.is_name(there) and kept.build_of(there) == "b-1" and not kept.is_name(here)
    for other in ("builds/b-1/manifest.json", "builds/LATEST"):
        assert kept.names_there(tmp_path, [other]) == [other] == [kept.name_here(other)]
        assert kept.is_name(other)
    end = "build_date=2026-03-02/build=b-1/data.parquet"
    for out in ("marts/..", "../a", "marts/.", "../../raw/a", "marts.a", "marts/a/b", "a.b/c"):
        name = f"{root}/{out}/{end}"
        assert kept.name_here(name) == name and not kept.is_name(name)
    for out in (end.replace("b-1", ".."), end.replace("2026-03-02", ".."), end[11:]):
        assert not kept.is_name(f"{root}/marts/a/{out}")


def test_a_build_keeps_the_day_that_the_dataset_has_for_it() -> None:
    """The same inputs built again elsewhere, on a later day, are the build that is there."""
    name = "served/marts/{}/build_date={}/build={}/data.parquet".format
    there = {name("a", "2026-03-01", "b-1"), "builds/b-1/manifest.json"}
    ours = {name("a", "2026-03-09", "b-1"), name("a", "2026-03-09", "b-2"), "builds/LATEST"}
    assert kept.as_kept(ours, there) == {
        name("a", "2026-03-01", "b-1"), name("a", "2026-03-09", "b-2"), "builds/LATEST",
    }  # fmt: skip


def test_a_source_whose_terms_bar_a_copy_is_not_sent(shop) -> None:
    held = {"store": "huggingface", "datasets": {"all": {"sources": ["shop-orders"]}}}
    shop.edit("covenant.yaml", lambda d: d.update(remote=held))
    assert remote.configured(shop.project)
    terms = {
        "read_on": "2026-12-20",
        "may_store": False,
        "basis": ["https://example.com/terms: no"],
    }
    shop.edit("catalog/shop-orders.yaml", lambda d: d.update(terms=terms))
    with pytest.raises(ValueError, match="do not allow a stored copy"):
        remote.configured(shop.project)


def test_the_config_names_each_source_once() -> None:
    twice = {"a": {"sources": ["shop-orders"]}, "b": {"sources": ["shop-orders"]}}
    with pytest.raises(ValueError, match="one dataset only"):
        Remote.model_validate({"store": "huggingface", "datasets": twice})
    for both in ({}, {"sources": ["a"], "files": ["b"]}, {"sources": ["a"], "fixed": ["b"]}):
        with pytest.raises(ValueError, match="one of the two"):
            Dataset(**both)


def test_push_and_pull_are_commands_that_read_the_config(shop, api, monkeypatch, capsys) -> None:
    monkeypatch.setattr(huggingface, "HfApi", lambda: api)
    run = lambda *args: main(["--root", str(shop.root), *args])  # noqa: E731
    assert run("push") == 1 and "has no remote:" in capsys.readouterr().err

    def keep(sources: list[str]) -> None:
        held = {"store": "huggingface", "datasets": {"shop-lake": {"sources": sources}}}
        shop.edit("covenant.yaml", lambda d: d.update(remote=held))

    keep(["shop-orders", "gone"])
    assert run("check") == 1 and "no source gone" in capsys.readouterr().err
    keep(["shop-orders"])
    # Nobody has pushed yet.
    assert run("pull") == 1 and "covenant push makes the dataset" in capsys.readouterr().err
    assert run("pull", "--if-there") == 0 and "not there yet" in capsys.readouterr().out
    lake = shop.project.lake()
    _load(lake, "shop-orders", "one")
    _load(lake, "elsewhere", "two")
    assert run("push") == 0
    said = capsys.readouterr().out
    assert "shop-lake: push 3 file(s)" in said and "lists them: elsewhere" in said
    assert run("pull", "shop-lake") == 0 and "pull 0" in capsys.readouterr().out
    assert run("pull", "nowhere") == 1 and "no dataset is named" in capsys.readouterr().err


def test_a_project_may_bring_a_store_of_its_own() -> None:
    held = {"a": {"files": ["x"]}}
    own = Remote.model_validate({"store": f"{__name__}:Api", "datasets": held})
    assert isinstance(remote.open_store(own), Api)
    for store in ("nowhere.at_all:Api", f"{__name__}:Apy"):
        wrong = Remote.model_validate({"store": store, "datasets": held})
        with pytest.raises(ValueError, match=f"covenant.yaml, remote: {store} can't be loaded"):
            remote.open_store(wrong)


def test_without_the_extra_it_says_which_to_install(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "httpx2", None)
    monkeypatch.delitem(sys.modules, "covenant.lake.huggingface")
    own = Remote.model_validate({"store": "huggingface", "datasets": {"a": {"files": ["x"]}}})
    with pytest.raises(RemoteError, match="install the extra first"):
        remote.open_store(own)
