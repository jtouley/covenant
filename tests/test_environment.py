"""Every repository runs one environment, and covenant's pyproject.toml is where it is chosen."""

import tomllib
from pathlib import Path

import pytest

from covenant import environment
from covenant.cli import main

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
    for key in ("required-version", "exclude-dependencies"):
        assert theirs["tool"]["uv"][key] == ours["tool"]["uv"][key]
    action = (ROOT / ".github/actions/setup/action.yml").read_text()
    assert f'python-version: "{environment.python()}"' in action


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
