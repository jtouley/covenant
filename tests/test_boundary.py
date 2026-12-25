"""What a repository may build for itself, and what sends it to covenant with an issue."""

import subprocess

import pytest

from covenant import lint
from covenant.lint import boundary

ALLOWED = '''
"""Reads contracts/orders.odcs.yaml with dbt, says this docstring."""
import httpx
from covenant import __version__
from covenant.lake import store
from covenant.lake.sources import AdapterType, register
from covenant.project import Project

FOLDER = ROOT / "dbt"

class Mine:
    def __init__(self):
        self.kind = store.VERSION_PATTERN

mine = Mine()
mine.kind = __version__
key = hashlib.sha256(question.encode())
answer = httpx.get(url)
'''

FOUND = [
    ("from covenant import guard", "internals", "imports covenant.guard"),
    ("import covenant.guard as g", "internals", "imports covenant.guard"),
    (
        "from covenant.build.release import _entry",
        "internals",
        "build.release._entry",
    ),
    ("from covenant.lake import store\nstore.VERSION_PATTERN = 'x'", "patches", "on store"),
    ("from covenant.build import run\nsetattr(run, 'build', None)", "patches", "on run"),
    ("list(root.glob('contracts/*.odcs.yaml'))", "contracts", "looks for contract files"),
    ("subprocess.run(['dbt', 'build'])", "dbt", "names the dbt command"),
    ("run([sys.executable, '-m', 'dbt.cli.main', 'build'])", "dbt", "names the dbt command"),
    ("from dbt.cli.main import dbtRunner", "dbt", "imports dbt.cli.main"),
    ("import httpx\nhashlib.sha256(got.content)", "downloads", "line 2 fingerprints"),
    ("from urllib import request\nhashlib.sha256()", "downloads", "line 2 fingerprints"),
]


@pytest.fixture
def shared(shop):
    subprocess.run(["git", "init", "-q", str(shop.root)], check=True)
    return shop


def test_using_covenant_and_a_projects_own_code_is_no_finding(shared, capsys) -> None:
    shared.write("shop/adapter.py", ALLOWED)
    assert lint.run(shared.root, ["boundary"]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(("code", "kind", "said"), FOUND, ids=[c for c, *_ in FOUND])
def test_building_onto_covenant_is_refused_and_sent_to_an_issue(
    shared, capsys, code, kind, said
) -> None:
    shared.write("tests/test_shop.py", code)  # a test may
    assert lint.run(shared.root, ["boundary"]) == 0
    shared.write("shop/own.py", code)
    assert lint.run(shared.root, ["boundary"]) == 1
    out = capsys.readouterr().out
    assert f"shop/own.py: {kind}: " in out and said in out and boundary.ISSUES in out


def test_an_own_rule_type_waits_for_its_issue_and_the_excuse_goes_with_it(shared, capsys) -> None:
    file = "transform/macros/own.sql"
    shared.write(file, "{% test is_prime(model, column_name) %}\nselect 1\n{% endtest %}\n")
    assert lint.run(shared.root, ["boundary"]) == 1
    assert "defines the generic test is_prime" in capsys.readouterr().out
    entry = {"issue": 7, "reason": "no contract rule for primes", "kinds": ["rules"]}
    shared.edit("covenant.yaml", lambda d: d.update(workarounds={file: entry}))
    assert lint.run(shared.root, ["boundary"]) == 0
    assert "issues/7: transform/macros/own.sql: no contract rule" in capsys.readouterr().out
    (shared.root / file).unlink()
    assert lint.run(shared.root, ["boundary"]) == 1
    assert "which it no longer does" in capsys.readouterr().out


@pytest.mark.parametrize("missing", ["issue", "reason", "kinds"])
def test_a_workaround_names_its_issue_its_reason_and_what_it_does(shared, missing) -> None:
    entry = {"issue": 7, "reason": "no contract rule for primes", "kinds": ["rules"]}
    del entry[missing]
    shared.edit("covenant.yaml", lambda d: d.update(workarounds={"a.py": entry}))
    with pytest.raises(ValueError, match=rf"^covenant.yaml: workarounds.a.py.{missing}: Field"):
        _ = shared.project


def test_every_public_module_is_there() -> None:
    from importlib import import_module

    for name in boundary.PUBLIC:
        import_module(name)
