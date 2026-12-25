"""The lake off this machine, against a made-up Hugging Face: private or nothing. No network.

From QuantFlux's test_backup.py, with a push from another machine in between from wine-registry's.
"""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest

from covenant.cli import main
from covenant.lake import huggingface, remote
from covenant.lake.huggingface import HuggingFace
from covenant.lake.remote import NotPrivate, RemoteError, pull, push
from covenant.project import Dataset, Remote

ORDERS = Dataset(sources=["shop-orders"])
RECORDS = Dataset(files=["eval/**/*", "builds/serving_log.jsonl"])
REPO = "owner/shop-lake-orders"


class Api:
    """The calls huggingface.py makes, on dictionaries: one repo to its files."""

    def __init__(self, private: bool = True) -> None:
        self.private = private
        self.repos: dict[str, dict[str, bytes]] = {}
        self.commits: list[list[str]] = []

    def whoami(self) -> dict[str, str]:
        return {"name": "owner"}

    def repo_exists(self, repo: str, repo_type: str) -> bool:
        return repo in self.repos

    def create_repo(self, repo: str, repo_type: str, private: bool) -> None:
        assert private is True
        self.repos[repo] = {}

    def repo_info(self, repo: str, repo_type: str) -> SimpleNamespace:
        return SimpleNamespace(private=self.private, sha=str(len(self.commits)))

    def list_repo_files(self, repo: str, repo_type: str, revision: str) -> list[str]:
        return sorted(self.repos[repo])

    def create_commit(
        self, repo: str, operations: list[Any], parent_commit: str, **more: Any
    ) -> SimpleNamespace:
        if parent_commit != str(len(self.commits)):
            raise httpx2.HTTPError("412: the branch moved on\nand more lines")
        self.commits.append([op.path_in_repo for op in operations])
        for op in operations:
            self.repos[repo][op.path_in_repo] = Path(op.path_or_fileobj).read_bytes()
        return SimpleNamespace(oid=str(len(self.commits)))

    def hf_hub_download(
        self, repo: str, name: str, repo_type: str, revision: str, local_dir: Path
    ) -> str:
        path = local_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.repos[repo][name])
        return str(path)


@pytest.fixture
def api() -> Api:
    return Api()


@pytest.fixture
def store(api: Api) -> HuggingFace:
    return HuggingFace(api)  # type: ignore[arg-type]


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _load(lake: Path, source: str, body: str) -> str:
    """One made-up accepted load; the name of its raw file."""
    sha = hashlib.sha256(body.encode()).hexdigest()
    _write(lake / "raw" / sha, body)
    _write(
        lake / "manifests" / source / f"{body}.json", json.dumps({"raw_sha256": sha, "pages": []})
    )
    _write(lake / "landing" / source / f"{body}.json", json.dumps({"fetches": [{"sha256": sha}]}))
    return f"raw/{sha}"


def test_what_is_pushed_comes_back_whole_and_only_the_new_is_sent(tmp_path, api, store) -> None:
    lake = tmp_path / "lake"
    raw = _load(lake, "shop-orders", "one")
    other = _load(lake, "elsewhere", "filing")
    _write(lake / "rejected" / "shop-orders.jsonl", "a\n")
    assert push(store, lake, REPO, ORDERS) == 4
    held = api.repos[REPO]
    assert raw in held and other not in held  # another source's bytes stay out
    assert api.commits[0] == [raw]  # the bytes went before the manifest that names them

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
    assert pull(store, fresh, "owner/none", ORDERS) == 0


def test_a_public_dataset_gets_and_gives_nothing(tmp_path, api, store) -> None:
    lake = tmp_path / "lake"
    _load(lake, "shop-orders", "one")
    api.private = False
    api.repos[REPO] = {"raw/" + "0" * 64: b"x"}
    for move in (push, pull):
        with pytest.raises(NotPrivate, match="is not private"):
            move(store, lake, REPO, ORDERS)
    assert api.commits == [] and not (lake / "raw" / ("0" * 64)).exists()


def test_nothing_is_overwritten_or_lost(tmp_path, api, store) -> None:
    lake = tmp_path / "lake"
    log = lake / "builds" / "serving_log.jsonl"
    _write(log, "first\n")
    _write(lake / "eval" / "trials" / "s" / "a.json", "{}")
    assert push(store, lake, REPO, RECORDS) == 2
    api.repos[REPO]["builds/serving_log.jsonl"] = b"first\nsecond\n"
    with pytest.raises(ValueError, match=r"lines of builds/serving_log.jsonl"):
        push(store, lake, REPO, RECORDS)
    assert pull(store, lake, REPO, RECORDS) == 0  # its own copy stays as it is
    assert log.read_text() == "first\n"

    lost = tmp_path / "lost"
    _load(lost, "shop-orders", "one")
    next((lost / "raw").iterdir()).unlink()
    with pytest.raises(ValueError, match="raw files are missing here"):
        push(store, lost, "owner/other", ORDERS)


def test_a_load_set_aside_on_one_machine_is_set_aside_on_all(tmp_path, api, store) -> None:
    one, two = tmp_path / "one", tmp_path / "two"
    _load(one, "shop-orders", "body")
    log = "rejected/shop-orders.jsonl"
    _write(one / log, "first\n")
    push(store, one, REPO, ORDERS)
    pull(store, two, REPO, ORDERS)
    with (one / log).open("a") as more:
        more.write("second\n")
    push(store, one, REPO, ORDERS)
    assert pull(store, two, REPO, ORDERS) == 1
    assert (two / log).read_text() == "first\nsecond\n"
    _write(two / log, "first\nsecond\nthird\n")
    assert pull(store, two, REPO, ORDERS) == 0  # what it alone knows stays
    _write(two / log, "first\nanother\n")
    with pytest.raises(ValueError, match="disagree on rejected/shop-orders.jsonl"):
        pull(store, two, REPO, ORDERS)


def test_a_push_from_another_machine_in_between_is_found(tmp_path, api, store, monkeypatch) -> None:
    lake = tmp_path / "lake"
    _load(lake, "shop-orders", "one")
    state = store.state
    monkeypatch.setattr(store, "state", lambda name: (state(name)[0], "an earlier state"))
    with pytest.raises(RemoteError, match="412: the branch moved on$"):
        push(store, lake, REPO, ORDERS)
    assert api.repos[REPO] == {}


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


def test_the_config_names_each_source_once() -> None:
    twice = {"a": {"sources": ["shop-orders"]}, "b": {"sources": ["shop-orders"]}}
    with pytest.raises(ValueError, match="one dataset only"):
        Remote.model_validate({"store": "huggingface", "datasets": twice})
    with pytest.raises(ValueError, match="one of the two"):
        Dataset()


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
