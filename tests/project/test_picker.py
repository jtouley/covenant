"""`covenant test` leaves a test out only where nothing leads from it to what changed. The
repository here is made up, with the ways in which CI runs of covenant failed: a test of another
folder, a macro, a test that reads the repository, a name in a string."""

import os
import re
import subprocess
from pathlib import Path

import pytest
from conftest import git

from covenant import picker
from covenant.cli import main

PYPROJECT = """[project]
name = "x"
version = "1"
[tool.pytest.ini_options]
pythonpath = ["src"]
"""
FILES = {
    "pyproject.toml": PYPROJECT,
    "uv.lock": '[[package]]\nname = "x"\nversion = "1"\nsource = { editable = "." }\n',
    "src/x/__init__.py": "",
    "src/x/__main__.py": "from . import cli\n",
    "src/x/cli.py": "def main():\n    from x import deep\n",
    "src/x/deep.py": "",
    "src/x/alone.py": "",
    "src/x/loaded.py": "",
    "src/x/unused.py": "",
    "src/x/profiles.yml": "module: x.loaded\n",
    "src/x/macros/round.sql": "select 1\n",
    "src/x/skills/SKILL.md": "words\n",
    "src/x/skills/run.py": "",
    "docs/guide.md": "words\n",
    "tests/conftest.py": "",
    "tests/helper.py": "from x import deep\n",
    "tests/a/test_alone.py": "from x import alone, loaded\n\ndef test_alone():\n    pass\n",
    "tests/a/test_helper.py": "import helper\n",
    "tests/b/test_string.py": 'PATCH = "x.alone.thing"\n',
    "tests/b/test_module.py": 'RUN = ["python", "-m", "x"]\n',
    "tests/b/test_reads.py": "from pathlib import Path\nROOT = Path(__file__).parent\n",
    "tests/b/test_pages.py": 'PAGES = "*.md"\n',
}
TESTS = {name for name in FILES if "/test_" in name}
READS = "tests/b/test_reads.py"
DEEP = {"tests/a/test_helper.py", "tests/b/test_module.py", READS}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    for name, text in FILES.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "x")
    git(tmp_path, "checkout", "-q", "-b", "work")
    return tmp_path


def change(root: Path, name: str, text: str = "\n# changed\n") -> None:
    with (root / name).open("a") as file:
        file.write(text)


@pytest.mark.parametrize(
    "changed, chosen",
    [
        ("src/x/alone.py", {"tests/a/test_alone.py", "tests/b/test_string.py", READS}),
        ("src/x/deep.py", DEEP),
        ("src/x/cli.py", DEEP - {"tests/a/test_helper.py"}),
        ("tests/helper.py", {"tests/a/test_helper.py", READS}),
        ("tests/a/test_alone.py", {"tests/a/test_alone.py", READS}),
        ("docs/guide.md", {"tests/b/test_pages.py", READS}),
    ],
)
def test_the_tests_that_lead_to_a_change_are_chosen(project, changed, chosen) -> None:
    change(project, changed)
    run, left = picker.pick(project, "main", [changed])
    assert (set(run), set(left)) == (chosen, TESTS - chosen)


@pytest.mark.parametrize(
    "changed",
    [
        "src/x/macros/round.sql",
        "src/x/skills/SKILL.md",  # a document beside code is packaged data
        "src/x/loaded.py",  # named by a data file, which loads it
        "src/x/unused.py",
        "tests/conftest.py",
        "tests/data.json",
        "pyproject.toml",
        "uv.lock",
        ".github/workflows/ci.yml",
        "src/x/gone.py",
    ],
)
def test_every_test_runs_where_it_cant_be_told(project, changed) -> None:
    if not changed.endswith("gone.py"):
        (project / changed).parent.mkdir(parents=True, exist_ok=True)
        change(project, changed, "\n[more]\n" if changed[-4:] in ("toml", "lock") else "\n")
    with pytest.raises(picker.Every):
        picker.pick(project, "main", [changed])


def test_a_new_version_of_the_project_alone_is_no_change_of_what_runs(project) -> None:
    for name in ("pyproject.toml", "uv.lock"):
        (project / name).write_text(FILES[name].replace('version = "1"', 'version = "2"'))
    assert picker.pick(project, "main", ["pyproject.toml", "uv.lock"])[0] == [READS]


def test_the_command_says_what_it_chose_and_why(project, capsys) -> None:
    change(project, "src/x/alone.py")
    assert main(["--root", str(project), "test", "--list"]) == 0
    assert "3 of 6 test files, for 1 files changed" in capsys.readouterr().out
    (project / "new.cfg").write_text("")  # not in Git yet
    assert main(["--root", str(project), "test", "--list"]) == 0
    assert "every test, because new.cfg changed" in capsys.readouterr().out
    assert main(["--root", str(project), "test", "--list", "--base", "nowhere"]) == 0
    assert "every test, because no commit here is named nowhere" in capsys.readouterr().out


def test_pytest_runs_what_was_chosen_and_fails_as_it_does(project, capfd) -> None:
    change(
        project,
        "tests/a/test_alone.py",
        "\ndef test_new():\n    import os\n    assert 'GIT_DIR' in os.environ\n",
    )
    change(project, "tests/b/test_string.py", "raise RuntimeError('left out')\n")
    git(project, "commit", "-q", "-am", "x")
    git(project, "branch", "-q", "-f", "main")
    change(project, "tests/a/test_alone.py")
    command = ["covenant", "--root", str(project), "test"]
    # What Git tells a hook would point the tests' own git at this repository.
    hook = os.environ | {"GIT_DIR": str(project / ".git")}
    done = subprocess.run(command, capture_output=True, text=True, check=False, env=hook)
    assert done.returncode == 1 and "test_new" in done.stdout and "left out" not in done.stdout


# Which builds are held for the rows they lose or change, and what is excused.
COMPARISON = ["build/rows.py", "build/release.py", "taken_out.py"]


@pytest.mark.parametrize("module", COMPARISON)
def test_a_change_to_what_a_build_may_lose_runs_the_cases_on_it(module) -> None:
    """In this repository: the cases are the tests marked smoke, wherever they stand (#155)."""
    repository = Path(__file__).parents[2]
    cases = {
        path.relative_to(repository).as_posix()
        for path in (repository / "tests").rglob("test_*.py")
        if re.search(r"^@pytest\.mark\.smoke$", path.read_text(), re.M)
    }
    assert cases
    try:
        chosen, _ = picker.pick(repository, "HEAD", [f"src/covenant/{module}"])
    except picker.Every:
        return  # every test, the cases among them
    assert cases <= set(chosen)
