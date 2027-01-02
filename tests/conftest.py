"""The scaffold is the fixture: what `covenant init` writes is what the tests run on."""

import hashlib
import shutil
import subprocess
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import pytest
import yaml
from huggingface_hub.errors import LocalEntryNotFoundError
from huggingface_hub.hf_api import RepoFile, RepoFolder
from models import CUPS, table

from covenant.contracts import Tables, load_tables
from covenant.generate import generate, sync
from covenant.handed_on import full, repeated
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
        """Change a file. `change` sees each column of a contract with what it takes over, and what
        is then still said by the table below is left out again."""
        path = self.root / file
        documents = self._contracts() if file.endswith(".odcs.yaml") else {}
        document = self.full(file) if documents else yaml.safe_load(path.read_text())
        change(document)
        for (path_, _, column), words in repeated({**documents, file: document}, "stg_").items():
            for word in words if path_ == file and column in columns(document) else ():
                columns(document)[column].pop(word, None)
        path.write_text(yaml.safe_dump(document, sort_keys=False))
        return self

    def full(self, file: str) -> dict[str, Any]:
        """A contract, each column with what it takes over."""
        return full(self._contracts(), "stg_").documents[file]

    def _contracts(self) -> dict[str, dict[str, Any]]:
        paths = sorted((self.root / "contracts").rglob("*.odcs.yaml"))
        return {p.relative_to(self.root).as_posix(): yaml.safe_load(p.read_text()) for p in paths}

    def write(self, file: str, text: str) -> "Shop":
        path = self.root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return self

    def generate(self) -> dict[str, str]:
        return generate(self.project, self.tables)

    def let_in(self) -> None:
        """The owner approves the code by hand as it is now (byhand.py)."""
        from covenant import byhand
        from covenant.generate import is_generated

        root = self.project.dbt_dir
        written = {p for p in root.rglob("*") if p.is_file() and is_generated(p)}
        why = {"reason": "a test of another thing", "approved_by": "Owner", "on": "2030-01-01"}
        entries = [
            {"kind": i.kind, "name": i.name, "fingerprint": i.fingerprint, **why}
            for i in byhand._Code(self.project, written).items()
        ]
        self.write("by-hand.yaml", yaml.safe_dump({"approved": entries}))
        self.write("CODEOWNERS", "/by-hand.yaml @owner\n")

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
def landed(shop: Shop) -> Shop:
    """A shop whose first file is there, and which may write models by hand."""
    from builds import land  # which needs this file

    land(shop, shop.sample)
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    return shop


@pytest.fixture
def cups(shop: Shop) -> Shop:
    """A shop with a model of a few cups (models.CUPS, and models.ROWS for its rows)."""
    table(shop, "int_cups", CUPS)
    return shop


@pytest.fixture
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fetch, "_wait", lambda source, started: None)
    monkeypatch.setattr(fetch.time, "sleep", lambda seconds: None)


def columns(contract: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The first table's columns by name, to change in place."""
    return {c["name"]: c for c in contract["schema"][0]["properties"]}


def custom(holder: dict[str, Any], key: str, value: Any) -> None:
    holder.setdefault("customProperties", []).append({"property": key, "value": value})


def keyed(*names: str) -> Edit:
    """A change that makes these columns a contract's whole primary key."""

    def change(d: dict[str, Any]) -> None:
        for column in columns(d).values():
            column.pop("primaryKey", None)
            column.pop("primaryKeyPosition", None)
        for place, name in enumerate(names, 1):
            columns(d)[name].update(primaryKey=True, primaryKeyPosition=place, required=True)

    return change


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


class Api:
    """The calls huggingface.py makes, on dictionaries: one repo to its files, now and at each
    state."""

    def __init__(self) -> None:
        self.private: Any = True
        self.repos: dict[str, dict[str, bytes]] = {}
        self.commits: list[list[str]] = []
        self.states: dict[tuple[str, str], dict[str, bytes]] = {}
        # What the next downloads fail with, and the names of all that were asked for.
        self.trouble: list[Exception] = []
        self.fetched: list[str] = []

    def whoami(self) -> dict[str, str]:
        return {"name": "owner"}

    def repo_exists(self, repo: str, repo_type: str) -> bool:
        return repo in self.repos

    def create_repo(self, repo: str, repo_type: str, private: bool) -> None:
        assert private is True
        self.repos[repo] = {}

    def repo_info(self, repo: str, repo_type: str) -> SimpleNamespace:
        state = str(len(self.commits))
        self.states[repo, state] = dict(self.repos[repo])
        return SimpleNamespace(private=self.private, sha=state)

    def list_repo_files(self, repo: str, repo_type: str, revision: str) -> list[str]:
        return sorted(self.states[repo, revision])

    def list_repo_tree(self, repo: str, repo_type: str, revision: str, recursive: bool) -> Any:
        assert recursive is True
        yield RepoFolder(path="ledger", oid="0" * 40)
        for name, body in self.states[repo, revision].items():
            sha = hashlib.sha256(body).hexdigest()
            lfs = {"oid": sha, "size": len(body), "pointerSize": 1} if len(body) > 99 else None
            git = hashlib.sha1(b"blob %d\0" % len(body) + body, usedforsecurity=False).hexdigest()
            yield RepoFile(path=name, size=len(body), oid="1" * 40 if lfs else git, lfs=lfs)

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
        self.fetched.append(name)
        if self.trouble:
            # The real client says only that the file is in no cache, and keeps why beneath.
            raise LocalEntryNotFoundError("we cannot find it locally") from self.trouble.pop()
        path = local_dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.states[repo, revision][name])
        return str(path)


@pytest.fixture(scope="session")
def built_once(template, tmp_path_factory):
    root = tmp_path_factory.mktemp("built") / "shop"
    shutil.copytree(template, root)
    shop = Shop(root)
    from builds import land

    from covenant.build import run

    land(shop, shop.sample)
    run.build(shop.project, now=datetime(2026, 2, 2, tzinfo=UTC))
    return root


@pytest.fixture
def built(built_once, tmp_path, monkeypatch):
    for name in ("COVENANT_LAKE", "COVENANT_BUILD_PIN", "COVENANT_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    shutil.copytree(built_once, tmp_path / "shop")
    return Shop(tmp_path / "shop")


@pytest.fixture
def elsewhere(built, tmp_path, monkeypatch):
    """The lake of a machine that starts empty, once it pulled what the first one pushed. It lands
    the shop's files itself."""
    from builds import KEPT, SERVED, pushed

    from covenant.lake import remote

    there = pushed(built)
    lake = tmp_path / "elsewhere"
    remote.pull(there, lake, KEPT, SERVED)
    monkeypatch.setenv("COVENANT_LAKE", str(lake))
    return there


MACRO = """
{% macro lake(table) %}
read_parquet('{{ env_var("COVENANT_STAGED") }}/' || '{{ table }}' || '/**/*.parquet')
{% endmacro %}
"""


@pytest.fixture
def typed(shop: Shop) -> Shop:
    """The shop, whose own job writes typed Parquet, one file a day."""

    def config(d):
        d["raw"] = {"dir": "base", "schema": "base", "prefix": "base_", "read": "typed",
                    "macro": "lake", "materialized": "table"}  # fmt: skip
        d["handwritten"] = "allow"
        del d["catalog"], d["products"]

    def orders(d):
        d["customProperties"] = []
        custom(d, "latestBy", "updated_at")
        for column in columns(d).values():
            column.pop("customProperties", None)

    def profile(d):
        ((_, given),) = d.items()
        del given["outputs"]["local"]["plugins"]

    shop.edit("covenant.yaml", config).edit("contracts/orders.odcs.yaml", orders)
    shop.edit("transform/dbt_project.yml", lambda d: d.pop("on-run-start"))
    shop.edit("transform/profiles.yml", profile)
    shop.edit(
        "contracts/models/int_orders.odcs.yaml",
        lambda d: d["customProperties"][1].update(value="base_orders"),
    )
    shop.write("transform/macros/lake.sql", MACRO)
    for old in (shop.root / "transform/models").rglob("*.*"):
        old.unlink()
    shop.sync()
    return shop
