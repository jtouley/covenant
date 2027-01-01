"""The sprawl ratchet and jscpd's install: what each finds, and that neither fails open.

From wine-registry's tests of the scripts these gates came from.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from covenant.lint import copies, sprawl

FAST_ONLY = '[tool.check_sprawl]\nchecks = ["test-imports", "fixture-dupes"]\n'
IMPORTS_A = "from tests.test_a import X\n"


@pytest.fixture
def scratch(tmp_path):
    """Writes files in a repository that has one test module, tests/test_a.py. It is a folder below
    tmp_path, so that `..` from it holds nothing of another test's."""
    root = tmp_path / "repository"

    def write(name, text):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    write("pyproject.toml", FAST_ONLY)
    write("tests/__init__.py", "")
    write("tests/test_a.py", "X = 1\n")
    write.root = root
    return write


def baseline(root: Path) -> dict:
    return json.loads((root / ".sprawl-baseline.json").read_text())


def said(monkeypatch, stdout: str, code: int) -> None:
    """Whatever tool a check starts prints this and ends with this code."""
    done = subprocess.CompletedProcess([], code, stdout, "")
    monkeypatch.setattr(sprawl.subprocess, "run", lambda *a, **k: done)


def test_every_way_to_import_a_test_module_is_found_and_a_function_named_test_is_not(scratch):
    scratch("tests/test_b.py", "from . import test_a\nfrom pkg.health import test_connection\n")
    scratch("tests/test_c.py", "from .test_a import X\n")
    scratch("tests/test_d.py", 'import importlib\nm = importlib.import_module("tests.test_a")\n')
    scratch("tests/b_helpers.py", IMPORTS_A)
    scratch("tests/sub/__init__.py", "")
    scratch("tests/sub/test_e.py", "from ..test_a import X\n")
    scratch("tests/test_f.py", 'import tests.test_f\nsys.modules["tests.test_f"]\n')  # itself
    names = ("test_b", "test_c", "test_d", "b_helpers", "sub/test_e")
    want = {f"tests/{name}.py -> test_a" for name in names}
    assert sprawl._test_imports(sprawl.Tree(scratch.root)) == want


def test_only_the_file_itself_is_let_off_not_one_whose_name_ends_the_same(scratch):
    scratch("tests/test_app.py", "X = 1\n")
    scratch("tests/smoke_test_app.py", "import test_app\n")
    scratch("tests/sub/__init__.py", "")
    scratch("tests/sub/test_app.py", "import test_app\n")
    assert sprawl._test_imports(sprawl.Tree(scratch.root)) == {
        "tests/smoke_test_app.py -> test_app",
        "tests/sub/test_app.py -> test_app",
    }


def test_a_fixture_is_known_by_the_name_tests_ask_for(scratch):
    scratch("tests/conftest.py", "import pytest\n@pytest.fixture\ndef lake(): ...\n")
    scratch("tests/test_b.py", 'import pytest\n@pytest.fixture(name="lake")\ndef _own(): ...\n')
    scratch("tests/test_c.py", "import pytest\n@pytest.fixture(scope='module')\ndef pond(): ...\n")
    scratch("tests/test_d.py", "def lake(): ...\ndef pond(): ...\ndef _own(): ...\n")
    want = {"lake @ tests/conftest.py", "lake @ tests/test_b.py"}
    assert sprawl._fixture_dupes(sprawl.Tree(scratch.root)) == want


@pytest.mark.parametrize(
    "output",
    [
        "ERROR collecting tests/test_broken.py\n",
        "==== 1 error in 0.52s ====\n",
        "Fixture name: f, location: tests/conftest.py:3\n2 errors in 3.10s\n",
    ],
)
def test_a_collection_error_fails_even_when_pytest_ends_with_0(scratch, monkeypatch, output):
    said(monkeypatch, output, 0)
    with pytest.raises(ValueError, match="dead-fixtures failed"):
        sprawl._dead_fixtures(sprawl.Tree(scratch.root))


def test_dead_fixtures_are_read_from_what_pytest_says(scratch, monkeypatch):
    said(monkeypatch, "Fixture name: spare, location: tests/conftest.py:12\n", 11)
    assert sprawl._dead_fixtures(sprawl.Tree(scratch.root)) == {"tests/conftest.py::spare"}


def test_a_second_dead_line_of_one_file_does_not_hide_behind_the_first(scratch, monkeypatch):
    line = "tests/test_a.py:{n}: unreachable code after 'raise' (100% confidence)\n"
    other = "tests/test_a.py:12: unused variable 'v' (60% confidence)\n"
    kinds = 'dead_code_kinds = ["function", "unreachable"]\n'
    scratch("pyproject.toml", FAST_ONLY + kinds + '[tool.vulture]\npaths = ["tests"]\n')
    said(monkeypatch, line.format(n=4) + line.format(n=9) + other, 3)
    assert sprawl._dead_code(sprawl.Tree(scratch.root)) == {
        "tests/test_a.py: unreachable code after 'raise'",
        "tests/test_a.py: unreachable code after 'raise' #2",
    }


@pytest.mark.parametrize(
    ("settings", "said"),
    [
        ('dead_code_kinds = ["function"]\n', r"Add \[tool.vulture\] with paths"),
        (
            'dead_code_kinds = ["functions"]\n[tool.vulture]\npaths = ["tests"]\n',
            "vulture finds no functions, so nothing would count; the kinds are attribute",
        ),
    ],
)
def test_dead_code_that_would_find_nothing_is_refused(scratch, settings, said):
    scratch("pyproject.toml", FAST_ONLY + settings)
    with pytest.raises(ValueError, match=said):
        sprawl._dead_code(sprawl.Tree(scratch.root))


def test_a_missing_jscpd_file_is_named_with_what_to_do(scratch, capsys):
    (scratch.root / ".jscpd.json").unlink(missing_ok=True)
    for run in (copies.run, lambda root: copies.update(root, accept_new=True)):
        with pytest.raises(ValueError, match=r"no \.jscpd\.json, which says .* Write one"):
            run(scratch.root)
    scratch(".jscpd.json", "{}")
    assert copies.run(scratch.root) == 1
    assert "no .jscpd-baseline.json: `covenant lint --accept-new copies`" in capsys.readouterr().out


def test_a_fix_shrinks_the_baseline_and_only_accept_new_grows_it(scratch, capsys):
    root = scratch.root
    scratch(".sprawl-baseline.json", json.dumps({"test-imports": ["tests/test_gone.py -> test_a"]}))
    assert sprawl.run(root) == 1  # fixed, and still listed
    scratch("tests/test_b.py", IMPORTS_A)
    sprawl.update(root, accept_new=False)
    assert baseline(root)["test-imports"] == []
    assert "test-imports: - tests/test_gone.py -> test_a" in capsys.readouterr().out
    assert sprawl.run(root) == 1  # the new import
    sprawl.update(root, accept_new=True)
    assert "+ tests/test_b.py -> test_a  NEW DEBT ACCEPTED" in capsys.readouterr().out
    assert baseline(root)["test-imports"] == ["tests/test_b.py -> test_a"]
    assert sprawl.run(root) == 0


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("pyproject.toml", FAST_ONLY + "\n[tool.vulture]\nmin_confidence = 100\n"),
        (".jscpd.json", '{"minTokens": 100000}'),
    ],
)
def test_changed_settings_fail_until_they_are_accepted(scratch, capsys, name, text):
    root = scratch.root
    sprawl.update(root, accept_new=True)
    assert sprawl.run(root) == 0
    scratch(name, text)
    scratch("tests/test_b.py", IMPORTS_A)
    capsys.readouterr()
    assert sprawl.run(root) == 1
    out = capsys.readouterr().out
    assert "+ tests/test_b.py -> test_a" in out and "are not the ones" in out  # both, not the first
    sprawl.update(root, accept_new=False)
    assert sprawl.run(root) == 1
    sprawl.update(root, accept_new=True)
    assert sprawl.run(root) == 0


def test_taking_the_settings_out_of_the_baseline_does_not_get_round_it(scratch):
    root = scratch.root
    sprawl.update(root, accept_new=True)
    recorded = baseline(root)
    del recorded[sprawl.SETTINGS_KEY]
    scratch(".sprawl-baseline.json", json.dumps(recorded))
    scratch(".jscpd.json", '{"minTokens": 100000}')  # loosened in the same change
    assert sprawl.run(root) == 1
    sprawl.update(root, accept_new=False)
    assert sprawl.SETTINGS_KEY not in baseline(root)
    assert sprawl.run(root) == 1


@pytest.mark.parametrize("text", ["[]", "{"])
def test_a_baseline_that_is_no_object_is_refused_by_name(scratch, text):
    scratch(".sprawl-baseline.json", text)
    with pytest.raises(ValueError, match=r"^\.sprawl-baseline\.json "):
        sprawl.run(scratch.root)


def test_a_check_that_does_not_exist_is_an_error(scratch):
    scratch("pyproject.toml", '[tool.check_sprawl]\nchecks = ["test-imports", "dead-cod"]\n')
    with pytest.raises(ValueError, match="no check is named"):
        sprawl.run(scratch.root)


# --- root tests -------------------------------------------------------------------------------

PLACED = '[tool.check_sprawl]\nchecks = ["test-imports", "root-tests"]\n'


def test_a_new_test_module_in_the_root_fails_in_either_name_and_a_nested_one_passes(
    scratch, capsys
):
    root = scratch.root
    (root / "tests/test_a.py").unlink()
    scratch("pyproject.toml", PLACED)
    sprawl.write_empty_baseline(root)
    assert baseline(root)["root-tests"] == []
    for name in ("conftest.py", "helpers.py", "help_test_data.py", "feature/test_nested.py"):
        scratch(f"tests/{name}", "X = 1\n")
    scratch("tests/feature/deeper/nested_test.py", "from helpers import X\n")
    assert sprawl.run(root) == 0
    scratch("tests/test_new.py", "from helpers import X\n")  # a helper, not a test module
    scratch("tests/new_test.py", "def (:\n")  # where it stands counts, whether it parses or not
    assert sprawl.run(root) == 1
    out = capsys.readouterr().out
    assert "root-tests: 2 new (move it into a folder of its feature under the tests root)" in out
    assert "  + tests/new_test.py\n  + tests/test_new.py\n" in out
    assert "test-imports:" not in out
    sprawl.update(root, accept_new=False)
    assert baseline(root)["root-tests"] == []  # --fix adds nothing


def test_the_root_exceptions_of_a_project_only_shrink(scratch, capsys):
    root = scratch.root
    scratch("tests/b_test.py", "X = 1\n")
    sprawl.update(root, accept_new=True)  # before the check is asked for
    assert "root-tests" not in baseline(root)
    scratch("pyproject.toml", PLACED)
    assert sprawl.run(root) == 1
    sprawl.update(root, accept_new=True)  # adoption records what is there
    assert baseline(root)["root-tests"] == ["tests/b_test.py", "tests/test_a.py"]
    assert sprawl.run(root) == 0
    (root / "tests/b_test.py").unlink()
    capsys.readouterr()
    assert sprawl.run(root) == 1
    out = capsys.readouterr().out
    assert "root-tests: 1 fixed and still in .sprawl-baseline.json; run --fix" in out
    assert "  - tests/b_test.py" in out
    sprawl.update(root, accept_new=False)
    assert baseline(root)["root-tests"] == ["tests/test_a.py"]
    assert sprawl.run(root) == 0


def test_the_tests_root_is_the_one_the_settings_name(scratch):
    scratch("pyproject.toml", PLACED + 'tests = "checks"\n')
    scratch("checks/test_b.py", "X = 1\n")
    assert sprawl._root_tests(sprawl.Tree(scratch.root)) == {"checks/test_b.py"}


@pytest.mark.parametrize(
    "named",
    ['"test"', '"tests/test_a.py"', '["tests"]', '"."', '".."', '"tests/.."', '""'],
)
def test_a_tests_root_that_is_no_folder_of_the_repository_is_refused(scratch, named):
    scratch("pyproject.toml", PLACED + f"tests = {named}\n")
    beside = scratch.root.parent / "beside.py"
    beside.write_bytes(
        b"\xf6"
    )  # reading it would fail, so the refusal comes before any file is read
    with pytest.raises(
        ValueError, match=r"\[tool.check_sprawl\] tests = .*root-tests needs a folder"
    ):
        sprawl.run(scratch.root)
    beside.unlink()
    scratch("pyproject.toml", FAST_ONLY + f"tests = {named}\n")  # not asked for: as before
    sprawl.update(scratch.root, accept_new=True)
    assert sprawl.run(scratch.root) == 0


def test_an_absolute_tests_root_is_refused(scratch):
    scratch("pyproject.toml", PLACED + f'tests = "{scratch.root / "tests"}"\n')
    with pytest.raises(ValueError, match="root-tests needs a folder"):
        sprawl.run(scratch.root)


def test_root_tests_without_a_tests_folder_is_refused(scratch):
    scratch("pyproject.toml", PLACED)
    shutil.rmtree(scratch.root / "tests")
    with pytest.raises(ValueError, match="tests = 'tests': root-tests needs a folder"):
        sprawl.run(scratch.root)


@pytest.mark.parametrize("named", ["tests", "tests/", "./tests", "src/tests"])
def test_a_tests_root_is_accepted_however_its_folder_is_written(scratch, named):
    folder = Path(named).as_posix()
    scratch(f"{folder}/b_test.py", "X = 1\n")
    scratch("pyproject.toml", PLACED + f'tests = "{named}"\n')
    found = sprawl._root_tests(sprawl.Tree(scratch.root))
    assert f"{folder}/b_test.py" in found


def test_a_tests_root_with_no_test_file_is_refused_where_there_are_some_elsewhere(scratch):
    root = scratch.root
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    scratch("docs/conf.py", "X = 1\n")
    scratch("pyproject.toml", PLACED + 'tests = "docs"\n')
    with pytest.raises(
        ValueError, match="'docs': root-tests finds no test file there, .*tests/test_a"
    ):
        sprawl.run(root)
    (root / "tests/test_a.py").unlink()  # a new project has none anywhere
    assert sprawl._root_tests(sprawl.Tree(root)) == set()


@pytest.mark.parametrize("settings", ["", FAST_ONLY], ids=["no settings", "other checks"])
def test_where_root_tests_are_not_asked_for_nothing_changes(scratch, settings):
    scratch("pyproject.toml", settings)
    assert "root-tests" not in sprawl.Tree(scratch.root).checks()
    sprawl.write_empty_baseline(scratch.root)
    assert "root-tests" not in baseline(scratch.root)
    if settings:
        assert sprawl.run(scratch.root) == 0  # with tests/test_a.py in the root


# --- jscpd ------------------------------------------------------------------------------------


@pytest.fixture
def npm(tmp_path, monkeypatch):
    """A made-up npm that installs an empty jscpd, and counts how often."""
    calls = []

    def install(command, cwd, **_):
        calls.append(command)
        if npm.fails:
            return subprocess.CompletedProcess(command, 1, "", "no such version")
        program = Path(cwd) / "node_modules/.bin/jscpd"
        program.parent.mkdir(parents=True)
        program.touch()
        return subprocess.CompletedProcess(command, 0, "", "")

    npm = type("Npm", (), {"calls": calls, "fails": False})
    locked = tmp_path / "locked"
    locked.mkdir()
    for name in ("package.json", "package-lock.json"):
        (locked / name).write_text("{}")
    npm.lock = locked / "package-lock.json"
    monkeypatch.setattr(copies, "LOCKED", locked)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(copies.shutil, "which", lambda name: name)
    monkeypatch.setattr(copies.subprocess, "run", install)
    return npm


def test_jscpd_is_installed_again_only_when_its_lock_file_changes(npm):
    assert copies._installed() == copies._installed()
    assert len(npm.calls) == 1 and npm.calls[0][1] == "ci"
    npm.lock.write_text('{"changed": true}')
    copies._installed()
    assert len(npm.calls) == 2


def test_a_failed_install_says_what_npm_said_and_leaves_nothing(npm, tmp_path):
    npm.fails = True
    with pytest.raises(ValueError, match="no such version"):
        copies._installed()
    assert list((tmp_path / "cache/covenant").iterdir()) == []


def test_without_npm_it_says_to_install_node(npm, monkeypatch):
    monkeypatch.setattr(copies.shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="needs Node 18"):
        copies._installed()


def test_jscpd_and_all_it_needs_are_pinned_by_hash():
    lock = json.loads((copies.LOCKED / "package-lock.json").read_text())
    asked = json.loads((copies.LOCKED / "package.json").read_text())
    [version] = {**asked.get("dependencies", {}), **asked.get("devDependencies", {})}.values()
    assert version == lock["packages"]["node_modules/jscpd"]["version"]
    packages = {name: p for name, p in lock["packages"].items() if name}
    assert all(p["integrity"].startswith("sha512-") for p in packages.values())


def test_a_copy_gone_from_the_code_or_found_less_often_fails(tmp_path, monkeypatch, capsys):
    known, found = {"a": 2, "b": 1}, {"a": 2, "b": 1}

    def jscpd(root, path, *more):
        if "--update-baseline" in more:
            path.write_text(json.dumps({"version": 2, "fingerprints": found}))
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(copies, "_jscpd", jscpd)
    (tmp_path / copies.CONFIG).write_text("{}")
    (tmp_path / copies.BASELINE).write_text(json.dumps({"version": 2, "fingerprints": known}))
    assert copies.run(tmp_path) == 0
    found["a"] = 1
    assert copies.run(tmp_path) == 1
    del found["b"]
    assert copies.run(tmp_path) == 1
    assert "2 fixed clone(s)" in capsys.readouterr().out


def test_a_jscpd_that_fails_is_never_a_pass(tmp_path, monkeypatch):
    (tmp_path / copies.CONFIG).write_text("{}")
    (tmp_path / copies.BASELINE).write_text('{"version": 2, "fingerprints": {}}')
    done = {"code": 1}

    def jscpd(root, path, *more):
        code = done["code"] if "--update-baseline" in more else 0
        return subprocess.CompletedProcess([], code, "", "crashed")

    monkeypatch.setattr(copies, "_jscpd", jscpd)
    with pytest.raises(ValueError, match="crashed"):
        copies.run(tmp_path)
