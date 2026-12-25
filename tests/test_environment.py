"""Every repository runs one environment, and covenant's pyproject.toml is where it is chosen."""

import json
import shutil
import tomllib
from pathlib import Path

import pytest

from covenant import environment
from covenant.cli import main
from covenant.project import Project

ROOT = Path(__file__).parents[1]


def test_duckdb_is_never_older_than_2_0_1() -> None:
    held = environment.pins()["duckdb"]
    assert tuple(map(int, held.split("."))) >= (2, 0, 1)


def test_engines_and_tools_are_each_held_at_one_version() -> None:
    assert {"dbt-core", "dbt-duckdb", "duckdb", "pyarrow", "ruff", "pytest"} <= set(
        environment.pins()
    )


def test_a_new_project_is_in_the_shared_environment(shop) -> None:
    assert environment.problems(shop.root) == []
    ours = tomllib.loads((ROOT / "pyproject.toml").read_text())
    theirs = tomllib.loads((shop.root / "pyproject.toml").read_text())
    assert theirs["project"]["requires-python"] == ours["project"]["requires-python"]
    for key in ("required-version", "exclude-dependencies", "build-constraint-dependencies"):
        assert theirs["tool"]["uv"][key] == ours["tool"]["uv"][key]
    action = (ROOT / ".github/actions/setup/action.yml").read_text()
    assert f'python-version: "{environment.python()}"' in action


def test_what_builds_a_package_is_held_at_one_version_too() -> None:
    """uv.lock holds a package without a wheel, and not what its setup code runs with."""
    ours = tomllib.loads((ROOT / "pyproject.toml").read_text())
    held = dict(line.split("==") for line in ours["tool"]["uv"]["build-constraint-dependencies"])
    assert {"hatchling", "setuptools"} <= held.keys()
    packages = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    built = {p["name"] for p in packages if "registry" in p["source"] and not p.get("wheels")}
    assert built == {"actionlint-py"}  # another one needs its build requirements held as well


def test_another_version_fails_the_check(shop, monkeypatch, capsys) -> None:
    real = environment.installed
    monkeypatch.setattr(
        environment, "installed", lambda name: "1.5.6" if name == "duckdb" else real(name)
    )
    assert main(["--root", str(shop.root), "check"]) == 1
    assert "duckdb is 1.5.6" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("change", "says"),
    [
        (lambda root: (root / ".python-version").write_text("3.12\n"), "says 3.12"),
        (lambda root: (root / ".python-version").unlink(), "says nothing"),
        (lambda root: (root / "uv.lock").unlink(), "no uv.lock"),
    ],
)
def test_a_missing_or_different_file_is_named(shop, change, says) -> None:
    change(shop.root)
    (problem,) = environment.problems(shop.root)
    assert says in problem


def test_an_installed_package_finds_its_checkout_or_the_copies_in_its_wheel(
    shop, tmp_path, monkeypatch
) -> None:
    code = shop.root / "src/shop_code"
    code.mkdir(parents=True)
    (code / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(code.parent))
    assert Project.of_package("shop_code").root == shop.root

    installed = tmp_path / "site-packages"
    shutil.copytree(shop.root, installed / "shop_wheel")
    (installed / "shop_wheel/__init__.py").write_text("")
    record = installed / "shop_wheel-1.dist-info"
    record.mkdir()
    (record / "METADATA").write_text("Metadata-Version: 2.1\nName: shop-wheel\nVersion: 1\n")
    monkeypatch.syspath_prepend(str(installed))
    found = Project.of_package("shop_wheel", "shop-wheel")
    assert (found.root, found.checkout) == ((installed / "shop_wheel").resolve(), None)
    (record / "direct_url.json").write_text(json.dumps({"url": shop.root.as_uri()}))
    assert Project.of_package("shop_wheel", "shop-wheel").checkout == shop.root
