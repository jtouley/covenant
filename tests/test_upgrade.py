"""From v0.4.0 to this version, with a build that v0.4.0 itself made: its code comes out of its tag
and runs in a process of its own. The first build here has to be compared with that one."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from builds import HEADER, KEPT, land, row, served
from conftest import Api, Shop, custom

from covenant.build import kept, release
from covenant.build.run import BuildHeld, build
from covenant.cli import main
from covenant.lake import remote
from covenant.lake.huggingface import HuggingFace
from covenant.lake.ingest import Refused

ROOT = Path(__file__).parents[1]
OLD = "v0.4.0"
MART = "contracts/models/fct_daily_sales.odcs.yaml"
TABLE = "marts.fct_daily_sales"
# What a machine does with v0.4.0: make a shop, build it and push what it serves.
MADE_BY = """
import sys
from pathlib import Path
import test_build as shared
from conftest import Shop
from covenant.build import run
from covenant.scaffold import scaffold

at = Path(sys.argv[1])
scaffold(at / "shop", "shop")
(at / "shop/uv.lock").write_text("")
shop = Shop(at / "shop")
shared.land(shop, shop.sample)
run.build(shop.project)
for name, body in shared.pushed(shop).api.repos[shared.KEPT].items():
    path = at / "dataset" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
"""


@pytest.fixture(scope="module")
def made_once(tmp_path_factory) -> Path:
    git = ["git", "-C", str(ROOT)]
    if (
        not (ROOT / ".git").exists()
        or not subprocess.run([*git, "tag", "--list", OLD], capture_output=True, check=True).stdout
    ):
        pytest.skip(f"the tag {OLD} was not fetched")
    at = tmp_path_factory.mktemp("old")
    code = at / "code"
    code.mkdir()
    kept_then = subprocess.run(
        [*git, "archive", OLD, "src", "tests"], capture_output=True, check=True
    )
    subprocess.run(["tar", "-x", "-C", str(code)], input=kept_then.stdout, check=True)
    # Its lines are not this version's: coverage would look for them once the folder is gone.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COVENANT_", "COV"))}
    env["PYTHONPATH"] = os.pathsep.join([str(code / "src"), str(code / "tests")])
    subprocess.run([sys.executable, "-c", MADE_BY, str(at)], env=env, check=True, cwd=at)
    shutil.rmtree(code)
    return at


@pytest.fixture
def there(monkeypatch) -> HuggingFace:
    there = HuggingFace(Api())
    monkeypatch.setattr(remote, "open_store", lambda config: there)
    return there


@pytest.fixture
def old(made_once, there, tmp_path, monkeypatch) -> Shop:
    """The shop and its lake as v0.4.0 left them, with the one step that this version asks for, and
    a dataset that holds what v0.4.0 pushed."""
    for name in ("COVENANT_LAKE", "COVENANT_BUILD_PIN", "COVENANT_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    shutil.copytree(made_once / "shop", tmp_path / "shop")
    files = [path for path in (made_once / "dataset").rglob("*") if path.is_file()]
    there.api.repos[KEPT] = {
        path.relative_to(made_once / "dataset").as_posix(): path.read_bytes() for path in files
    }
    shop = Shop(tmp_path / "shop")
    config = {"store": "huggingface", "datasets": {"shop-lake-served": {"served": True}}}
    shop.edit("covenant.yaml", lambda d: d.update(remote=config))
    assert covenant(shop, "generate") == 0
    return shop


def covenant(shop: Shop, *args: str) -> int:
    return main(["--root", str(shop.root), *args])


def land_a_third(shop: Shop) -> None:
    """Two thirds of the rows are gone, which the owner took where the lake has them."""
    lines = shop.sample.splitlines(keepends=True)
    try:
        land(shop, b"".join(lines[: len(lines) // 3]))
    except Refused as refused:
        load = re.findall(r"landed as load ([\w.-]+)", str(refused))
        why = ("--accept-drop", "a restated file")
        assert covenant(shop, "ingest", "shop-orders", "--reparse", *load, *why) == 0


@pytest.mark.parametrize("starts_empty", [True, False], ids=["a hosted job", "the machine"])
def test_the_first_build_is_compared_with_the_last_one_of_the_old_version(
    old, there, tmp_path, monkeypatch, starts_empty
) -> None:
    before = there.api.repos[KEPT]["builds/LATEST"].decode().strip()
    assert f"builds/{before}/served.duckdb" in there.api.repos[KEPT]
    if starts_empty:
        monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "job"))
        assert covenant(old, "pull") == 0
    assert served(old) == before
    land_a_third(old)
    with pytest.raises(BuildHeld, match=f"LATEST stays on {before}.* lost 11 of 18 rows"):
        build(old.project)
    # The publisher sends the whole file again, with a day that is new.
    land(old, old.sample)
    land(old, HEADER + row("W1", day="2026-03-01"), "2026-03")
    second = build(old.project).build_id
    last = release.serving_log(old.project.lake() / "builds")[-1]
    assert (last["action"], last["from"], last["to"]) == ("serve", before, second)
    assert covenant(old, "push") == 0
    assert there.api.repos[KEPT]["builds/LATEST"].decode().strip() == second
    # Any machine goes back over the change of version.
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "another"))
    assert covenant(old, "pull", "--build", "previous") == 0 and served(old) == second
    assert covenant(old, "rollback", "previous", "--reason", "a bad week") == 0
    assert served(old) == before and covenant(old, "push") == 0
    assert f"served/{TABLE}/build={before}/data.parquet" in there.api.repos[KEPT]


def test_a_table_that_is_never_copied_now_stays_where_the_old_version_put_it(
    old, there, tmp_path, monkeypatch, capsys
) -> None:
    def change(d) -> None:
        custom(d["schema"][0], "keepNoCopy", "a person may ask for their rows to be deleted")

    old.edit(MART, change)
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "job"))
    before = there.api.repos[KEPT]["builds/LATEST"].decode().strip()
    assert covenant(old, "pull") == 0 and served(old) == before
    assert not kept.held(tmp_path / f"job/builds/{before}/served.duckdb")
    assert covenant(old, "push") == 0
    said = capsys.readouterr().err
    assert f"such as builds/{before}/served.duckdb. Its contract says keepNoCopy now" in said
    assert not [name for name in there.api.repos[KEPT] if name.endswith(".parquet")]
