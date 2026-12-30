"""The lake off this machine, where that is a folder (lake/folder.py)."""

import os
import shutil
from pathlib import Path

import pytest

from covenant.lake import fixed
from covenant.lake.folder import Folder
from covenant.lake.remote import Unsteady, pull, push
from covenant.project import Dataset

NOTES = Dataset(fixed=["notes/**/*"])


class Local(Folder):
    def __init__(self, base: Path) -> None:
        self.base = base

    def home(self, dataset: str) -> Path:
        return self.base / dataset


@pytest.fixture
def disk(tmp_path) -> Local:
    return Local(tmp_path / "disk")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_what_is_pushed_to_a_folder_comes_back(tmp_path, disk) -> None:
    here, there = tmp_path / "here", tmp_path / "there"
    _write(here / "notes/a/one.txt", "one")
    assert push(disk, here, "local/shop", NOTES) == 1
    assert push(disk, here, "local/shop", NOTES) == 0
    _write(disk.home("local/shop") / ".own/notes/two.txt", "a project's own")
    assert pull(disk, there, "local/shop", NOTES) == 1
    assert [p.name for p in there.rglob("*.txt")] == ["one.txt"]
    held = fixed.fetch(disk, "local/shop", ["notes/*"], tmp_path / "cache")
    assert held.files["notes/a/one.txt"].read_text() == "one"


def test_a_fetch_reads_a_pattern_as_a_push_does_and_refuses_one_that_nothing_fits(
    tmp_path, disk
) -> None:
    here, cache = tmp_path / "here", tmp_path / "cache"
    for name in ("notes/one.txt", "notes/a/two.txt"):
        _write(here / name, name)
    held = Dataset(fixed=["notes/**/*"])
    assert push(disk, here, "local/shop", held) == 2
    assert fixed.fetch(disk, "local/shop", held.fixed, cache).files.keys() == {
        "notes/one.txt",
        "notes/a/two.txt",
    }
    with pytest.raises(ValueError, match=r"local/shop holds no file that fits orders/\*, so"):
        fixed.fetch(disk, "local/shop", ["notes/*", "orders/*"], cache)


def test_a_folder_that_changed_meanwhile_takes_no_push(tmp_path, disk) -> None:
    disk.create_private("shop")
    _, before = disk.state("shop")
    _write(disk.home("shop") / "notes/one.txt", "another's")
    _write(tmp_path / "mine.txt", "mine")
    with pytest.raises(Unsteady, match="changed meanwhile"):
        disk.commit("shop", {"notes/one.txt": tmp_path / "mine.txt"}, "mine", before)
    assert (disk.home("shop") / "notes/one.txt").read_text() == "another's"


def test_the_build_in_use_is_named_last(tmp_path, disk, monkeypatch) -> None:
    disk.create_private("shop")
    _write(tmp_path / "file", "x")
    moved, replace = [], os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (moved.append(Path(b).name), replace(a, b)))
    files = dict.fromkeys(["builds/LATEST", "builds/b/manifest.json", "z.txt"], tmp_path / "file")
    disk.commit("shop", files, "a build", disk.state("shop")[1])
    assert moved[-1] == "LATEST" and len(moved) == 3


def test_who_started_a_run_of_github_actions_is_named(monkeypatch) -> None:
    from covenant.files import who

    monkeypatch.delenv("COVENANT_WHO", raising=False)
    monkeypatch.setenv("GITHUB_ACTOR", "octocat")
    assert who() == "octocat"
    monkeypatch.setenv("COVENANT_WHO", "an owner")
    assert who() == "an owner"


@pytest.mark.parametrize("stops_at", ["the copy", "a move"])
def test_a_commit_that_is_stopped_is_whole_or_absent(tmp_path, disk, monkeypatch, stops_at) -> None:
    """Else a new export stands beside the LATEST of the build before."""
    disk.create_private("shop")
    names = ["builds/LATEST", "builds/b/manifest.json", "marts/orders.parquet"]
    for text in ("old", "new"):
        _write(tmp_path / text, text)
    disk.commit("shop", dict.fromkeys(names, tmp_path / "old"), "one", disk.state("shop")[1])
    module, name = (os, "replace") if stops_at == "a move" else (shutil, "copyfile")
    real, done = getattr(module, name), []

    def stops(*given):
        if done:
            raise KeyboardInterrupt
        done.append(real(*given))

    after = disk.state("shop")[1]
    monkeypatch.setattr(module, name, stops)
    with pytest.raises(KeyboardInterrupt):
        disk.commit("shop", dict.fromkeys(names, tmp_path / "new"), "two", after)
    monkeypatch.setattr(module, name, real)
    _, state = disk.state("shop")
    assert disk.files("shop", state) == {*names}
    held = {(disk.home("shop") / n).read_text() for n in names}
    assert held == ({"new"} if stops_at == "a move" else {"old"})
    disk.commit("shop", dict.fromkeys(names, tmp_path / "new"), "three", state)
    assert not [p for p in disk.home("shop").iterdir() if p.name.startswith(".")]
