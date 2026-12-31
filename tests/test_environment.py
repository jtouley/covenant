"""Every repository runs one environment, and covenant's pyproject.toml is where it is chosen."""

import json
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

import covenant
from covenant import environment
from covenant.cli import main
from covenant.project import Project
from covenant.scaffold import _template

ROOT = Path(__file__).parents[1]


def test_duckdb_is_never_older_than_2_0_1() -> None:
    held = environment.pins()["duckdb"]
    assert tuple(map(int, held.split("."))) >= (2, 0, 1)


def test_engines_and_tools_are_each_held_at_one_version() -> None:
    assert {"dbt-core", "dbt-duckdb", "duckdb", "pyarrow", "ruff", "pytest", "sqlfluff"} <= set(
        environment.pins()
    )


def test_pins_parses_extras_and_markers_and_skips_ranges(monkeypatch) -> None:
    reqs = [
        "duckdb==2.0.1",
        "sqlfluff[rs]==4.6.1; extra == 'dev'",
        "httpx>=0.28,<1",
        "wild==1.2.*",
        "wrong-os==9.9.9; sys_platform == 'nonexistent'",
        "wrong-os-dev==9.9.9; extra == 'dev' and sys_platform == 'nonexistent'",
        "Exact_Name===3.4.5",
    ]
    monkeypatch.setattr(environment.metadata, "requires", lambda name: reqs)
    assert environment.pins() == {
        "duckdb": "2.0.1",
        "sqlfluff": "4.6.1",
        "exact-name": "3.4.5",
    }


def test_a_new_project_is_in_the_shared_environment(shop) -> None:
    assert environment.problems(shop.root) == []
    ours = tomllib.loads((ROOT / "pyproject.toml").read_text())
    theirs = tomllib.loads((shop.root / "pyproject.toml").read_text())
    assert theirs["project"]["requires-python"] == ours["project"]["requires-python"]
    for key in ("required-version", "exclude-dependencies", "build-constraint-dependencies"):
        assert theirs["tool"]["uv"][key] == ours["tool"]["uv"][key]
    action = (ROOT / ".github/actions/setup/action.yml").read_text()
    assert f'python-version: "{environment.python()}"' in action


def test_every_text_that_names_a_release_names_this_one() -> None:
    tag = f"v{covenant.__version__}"
    named = {
        "README.md": r"jtouley/covenant@(v[0-9.]+)",
        "docs/repositories.md": r'tag = "(v[^"]+)"',
        "CHANGELOG.md": r"(?s)\A# Changelog\n.*?\n## (\S+)\n",
    }
    for file, pattern in named.items():
        assert re.findall(pattern, (ROOT / file).read_text()) == [tag], file


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True
    ).stdout


def test_what_ships_changes_only_with_its_version() -> None:
    """Else CI releases nothing (.github/workflows/release.yml), and no repository gets it."""
    tag = f"v{covenant.__version__}"
    if not (ROOT / ".git").exists() or not _git("tag", "--list", tag):
        pytest.skip("this version is not released yet, or its tag was not fetched")
    changed = _git("diff", "--name-only", tag, "--", "src", ".github/actions").split()
    now, then = (ROOT / "pyproject.toml").read_text(), _git("show", f"{tag}:pyproject.toml")
    if tomllib.loads(now)["project"] != tomllib.loads(then)["project"]:
        changed.append("[project] in pyproject.toml")
    assert not changed, f"raise the version, as {tag} is released without: {', '.join(changed)}"


SHA = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    ("asked", "pin", "actions"),
    [
        ("{tag}", 'tag = "{tag}"', f"{SHA} # {{tag}}"),
        ("main", f'rev = "{SHA}"', SHA),
        (None, 'tag = "{tag}"', "main"),
    ],
    ids=["a release", "another commit", "a wheel"],
)
def test_a_new_project_names_the_covenant_that_made_it(monkeypatch, asked, pin, actions) -> None:
    tag = f"v{covenant.__version__}"
    source = {"commit_id": SHA, "requested_revision": (asked or "").format(tag=tag)}
    record = json.dumps({"vcs_info": source} if asked else {"url": "file:///a.whl"})
    installed = SimpleNamespace(version=covenant.__version__, read_text=lambda name: record)
    monkeypatch.setattr(environment.metadata, "distribution", lambda name: installed)
    made = _template("shop")
    source = tomllib.loads(made["pyproject.toml"])["tool"]["uv"]["sources"]["odcs-covenant"]
    key, _, value = pin.format(tag=tag).partition(" = ")
    assert source == {"git": "https://github.com/jtouley/covenant", key: value.strip('"')}
    flow = made[".github/workflows/covenant.yml"]
    used = re.findall(r"uses: jtouley/covenant/\S+?@(.*)", flow)
    assert set(used) == {actions.format(tag=tag)} and len(used) == 3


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
