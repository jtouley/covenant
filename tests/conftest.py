"""The scaffold is the fixture: what `covenant init` writes is what the tests run on."""

import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from covenant.contracts import Tables, load_tables
from covenant.generate import generate, sync
from covenant.lake import fetch
from covenant.project import Project
from covenant.scaffold import scaffold

Edit = Callable[[dict[str, Any]], None]


class Shop:
    """A scaffolded project the test may change."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def project(self) -> Project:
        return Project.load(self.root)

    @property
    def tables(self) -> Tables:
        return load_tables(self.project)

    @property
    def sample(self) -> bytes:
        return (self.root / "sample/2026-01.csv").read_bytes()

    def edit(self, file: str, change: Edit) -> "Shop":
        path = self.root / file
        document = yaml.safe_load(path.read_text())
        change(document)
        path.write_text(yaml.safe_dump(document, sort_keys=False))
        return self

    def write(self, file: str, text: str) -> "Shop":
        path = self.root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return self

    def generate(self) -> dict[str, str]:
        return generate(self.project, self.tables)

    def sync(self) -> list[str]:
        project = self.project
        tables = load_tables(project)
        return sync(project, tables, generate(project, tables), write=True)


@pytest.fixture(scope="session")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("template")
    scaffold(root, "shop")
    (root / "uv.lock").write_text("")  # what `uv sync` writes in a real one
    return root


@pytest.fixture
def shop(template: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Shop]:
    for name in ("COVENANT_LAKE", "COVENANT_BUILD_PIN", "COVENANT_PROJECT", "COVENANT_USER_AGENT"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "shop"
    shutil.copytree(template, root)
    yield Shop(root)


@pytest.fixture
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "_wait", lambda source, started: None)
    monkeypatch.setattr(fetch.time, "sleep", lambda seconds: None)


def columns(contract: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The first table's columns by name, to change in place."""
    return {c["name"]: c for c in contract["schema"][0]["properties"]}


def custom(holder: dict[str, Any], key: str, value: Any) -> None:
    holder.setdefault("customProperties", []).append({"property": key, "value": value})


Answer = bytes | int | httpx.Response


def client(answers: dict[str, Answer], seen: list[httpx.Request] | None = None) -> httpx.Client:
    """Answers by the end of the URL without its query, or by the whole URL; 404 for others."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        url = str(request.url)
        found = answers.get(url, answers.get(request.url.path, 404))
        if isinstance(found, httpx.Response):
            return found
        if isinstance(found, int):
            return httpx.Response(found)
        return httpx.Response(200, stream=httpx.ByteStream(found))

    return httpx.Client(transport=httpx.MockTransport(handler))


def git(root: Path, *args: str) -> str:
    """git as a made-up author, whatever this machine is set up with."""
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")
    done = subprocess.run(
        ["git", "-C", str(root), *who, *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()
