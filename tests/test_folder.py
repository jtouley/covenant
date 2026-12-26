"""The lake off this machine, where that is a folder (lake/folder.py)."""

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


def test_a_folder_that_changed_meanwhile_takes_no_push(tmp_path, disk) -> None:
    disk.create_private("shop")
    _, before = disk.state("shop")
    _write(disk.home("shop") / "notes/one.txt", "another's")
    _write(tmp_path / "mine.txt", "mine")
    with pytest.raises(Unsteady, match="changed meanwhile"):
        disk.commit("shop", {"notes/one.txt": tmp_path / "mine.txt"}, "mine", before)
    assert (disk.home("shop") / "notes/one.txt").read_text() == "another's"


def test_the_build_in_use_is_named_last(tmp_path, disk, monkeypatch) -> None:
    import os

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
