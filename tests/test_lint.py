"""The code gates: each seen to fail on what it is for, and to pass once that is mended."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml

from covenant import lint
from covenant.lint import base, copies, sprawl

REPOSITORY = Path(__file__).parents[1]
TANGLED = "def tangled(a):\n" + "".join(
    f"{'    ' * depth}if a > {depth}:\n" for depth in range(1, 7)
)
TANGLED += "    " * 7 + "return a\n    return None\n"
PYPROJECT = """
[tool.pytest.ini_options]
pythonpath = ["src"]
[tool.complexipy]
paths = ["."]
[tool.vulture]
paths = ["src", "tests"]
ignore_decorators = ["@pytest.fixture*"]
"""


class Repo:
    """A Git repository with one commit on main and the change under test on a branch."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def git(self, *args: str) -> None:
        author = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", "-C", str(self.root), *author, *args], check=True)

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "x")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    for name in (base.BASE_ENV, "GITHUB_BASE_REF"):
        monkeypatch.delenv(name, raising=False)
    made = Repo(tmp_path)
    made.git("init", "-q", "-b", "main")
    made.write("pyproject.toml", PYPROJECT)
    made.write("src/old.py", TANGLED)
    made.write("tests/test_old.py", "from old import tangled\n\nprint(tangled)\n")
    made.write(copies.CONFIG, '{"path": ["src"], "format": ["python"], "minTokens": 40}')
    made.write(copies.BASELINE, '{"version": 2, "fingerprints": {}}')
    sprawl.write_empty_baseline(tmp_path)
    made.commit()
    made.git("update-ref", "refs/remotes/origin/main", "HEAD")
    return made


def test_a_new_tangled_function_fails_and_an_old_one_is_let_be(repo, capfd) -> None:
    assert lint.run(repo.root, ["complexity"]) == 0
    repo.write("src/new.py", TANGLED)
    repo.commit()
    assert lint.run(repo.root, ["complexity"]) != 0
    assert "new.py" in capfd.readouterr().out


def test_a_push_to_main_is_compared_with_the_commit_before_it(repo, monkeypatch) -> None:
    before = subprocess.check_output(["git", "-C", str(repo.root), "rev-parse", "HEAD"], text=True)
    repo.write("src/new.py", TANGLED)
    repo.commit()
    repo.git("update-ref", "refs/remotes/origin/main", "HEAD")
    assert lint.run(repo.root, ["complexity"]) == 0  # main against itself shows nothing
    monkeypatch.setenv(base.BASE_ENV, before.strip())
    assert lint.run(repo.root, ["complexity"]) != 0


@pytest.mark.parametrize("name", [base.BASE_ENV, "GITHUB_BASE_REF"])
def test_a_base_that_is_not_there_fails(repo, monkeypatch, name) -> None:
    monkeypatch.setenv(name, "gone")
    with pytest.raises(ValueError, match="no merge base with"):
        lint.run(repo.root, ["complexity"])


def test_a_checkout_with_no_origin_compares_with_its_last_commit(repo) -> None:
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    assert base.merge_base_or_none(repo.root) is None
    assert lint.run(repo.root, ["complexity"]) == 0


SPRAWL = [
    ("tests/test_new.py", "import test_old\n\nprint(test_old)\n", "tests/test_new.py -> test_old"),
    ("tests/helper.py", 'import importlib\n\nimportlib.import_module("test_old")\n', "-> test_old"),
    ("src/new.py", "def unused():\n    return 1\n", "unused function 'unused'"),
]


@pytest.mark.parametrize(("name", "text", "said"), SPRAWL, ids=[s for *_, s in SPRAWL])
def test_new_sprawl_fails(repo, capsys, name, text, said) -> None:
    assert lint.run(repo.root, ["sprawl"]) == 0
    repo.write(name, text)
    assert lint.run(repo.root, ["sprawl"]) == 1
    assert said in capsys.readouterr().out


def test_one_fixture_name_in_two_files_fails(repo, capsys) -> None:
    given = "import pytest\n\n\n@pytest.fixture{}\ndef {}():\n    return 1\n"
    repo.write("tests/conftest.py", given.format("", "thing"))
    assert lint.run(repo.root, ["sprawl"]) == 0
    repo.write("tests/test_new.py", given.format('(name="thing")', "_made"))
    assert lint.run(repo.root, ["sprawl"]) == 1
    assert "thing @ tests/test_new.py" in capsys.readouterr().out


def test_the_baseline_only_grows_on_purpose_and_shrinks_with_the_fix(repo, capsys) -> None:
    repo.write("src/new.py", "def unused():\n    return 1\n")
    sprawl.update(repo.root, accept_new=False)
    assert lint.run(repo.root, ["sprawl"]) == 1
    sprawl.update(repo.root, accept_new=True)
    assert "NEW DEBT ACCEPTED" in capsys.readouterr().out
    assert lint.run(repo.root, ["sprawl"]) == 0
    (repo.root / "src/new.py").unlink()
    assert lint.run(repo.root, ["sprawl"]) == 1  # fixed and still listed
    sprawl.update(repo.root, accept_new=False)
    assert lint.run(repo.root, ["sprawl"]) == 0


def test_a_loosened_setting_is_not_silent(repo, capsys) -> None:
    repo.write("pyproject.toml", PYPROJECT + "min_confidence = 100\n")
    assert lint.run(repo.root, ["sprawl"]) == 1
    sprawl.update(repo.root, accept_new=False)  # only accept_new records settings
    assert lint.run(repo.root, ["sprawl"]) == 1
    assert "the settings of" in capsys.readouterr().out


def test_a_fixture_nothing_uses_fails(repo, capsys) -> None:
    repo.write(
        "tests/conftest.py", "import pytest\n\n\n@pytest.fixture\ndef idle():\n    return 1\n"
    )
    repo.write("tests/test_old.py", "def test_nothing():\n    pass\n")
    assert lint.run(repo.root, ["dead-fixtures"]) == 1
    assert "tests/conftest.py::idle" in capsys.readouterr().out
    repo.write("tests/test_old.py", "import nowhere\n")
    with pytest.raises(ValueError, match="dead-fixtures failed"):  # it would look dead too
        lint.run(repo.root, ["dead-fixtures"])


BLOCK = "\n".join(f"    total_{i} = first[{i}] * second[{i}] + third[{i}]" for i in range(8))
COPY = "def {}(first, second, third):\n" + BLOCK + "\n    return total_0 + total_7\n"


def test_a_copied_block_fails_until_it_is_baselined_or_gone(repo, capsys) -> None:
    repo.write("src/one.py", COPY.format("one"))
    assert lint.run(repo.root, ["copies"]) == 0
    repo.write("src/two.py", COPY.format("two"))
    assert lint.run(repo.root, ["copies"]) == 1
    copies.update(repo.root, accept_new=False)
    assert lint.run(repo.root, ["copies"]) == 1
    copies.update(repo.root, accept_new=True)
    assert lint.run(repo.root, ["copies"]) == 0
    (repo.root / "src/two.py").unlink()
    assert lint.run(repo.root, ["copies"]) == 1
    copies.update(repo.root, accept_new=False)
    assert lint.run(repo.root, ["copies"]) == 0


def test_a_broken_workflow_fails(repo, capfd) -> None:
    assert lint.run(repo.root, ["workflows"]) == 0
    flow = {
        "on": "push",
        "jobs": {"a": {"runs-on": "ubuntu-latest", "steps": [{"run": "echo $GITHUB_REF"}]}},
    }
    repo.write(".github/workflows/ci.yml", yaml.safe_dump(flow))
    assert lint.run(repo.root, ["workflows"]) != 0
    assert "SC2086" in capfd.readouterr().out  # shellcheck ran


UNSAFE = [
    ({"uses": "actions/checkout@v7"}, "unpinned-uses"),
    ({"run": "echo '${{ github.event.issue.title }}'"}, "template-injection"),
]


@pytest.mark.parametrize(("step", "said"), UNSAFE, ids=[said for _, said in UNSAFE])
def test_an_unsafe_workflow_fails(repo, capfd, step, said) -> None:
    job = {"runs-on": "ubuntu-latest", "steps": [step]}
    flow = {"on": "issues", "permissions": {}, "jobs": {"a": job}}
    repo.write(".github/workflows/ci.yml", yaml.safe_dump(flow))
    assert lint.run(repo.root, ["workflows"]) != 0
    assert said in capfd.readouterr().out


def test_the_files_scorecard_looks_for_are_asked_of_every_repository(repo, capsys) -> None:
    assert lint.run(repo.root, ["openssf"]) == 0  # not on GitHub
    repo.write(".github/workflows/ci.yml", "on: push\n")
    assert lint.run(repo.root, ["openssf"]) == 1
    said = capsys.readouterr().out
    assert all(part in said for part in ("SECURITY.md", "dependabot", "CodeQL", "Scorecard itself"))
    template = REPOSITORY / "src/covenant/template"
    repo.write("SECURITY.md", (template / "SECURITY.md").read_text())
    repo.write(".github/dependabot.yml", (template / "dependabot.yml").read_text())
    for name in ("codeql.yml", "scorecard.yml"):
        repo.write(f".github/workflows/{name}", (template / name).read_text())
    assert lint.run(repo.root, ["openssf"]) == 0


@pytest.mark.parametrize("name", ["codeql.yml", "scorecard.yml"])
def test_a_new_project_gets_covenants_own_workflow(name) -> None:
    ours = REPOSITORY / ".github/workflows" / name
    assert ours.read_text() == (REPOSITORY / "src/covenant/template" / name).read_text()


def test_every_gate_runs_and_the_failed_ones_are_named(repo, capsys) -> None:
    repo.write("src/new.py", TANGLED.replace("tangled", "other"))
    assert lint.run(repo.root, ["complexity", "workflows", "contracts", "versions"]) == 1
    said = capsys.readouterr().out
    assert "FAIL complexity" in said and "ok   contracts" in said
    assert "1 of 4 gates failed: complexity" in said
    with pytest.raises(ValueError, match="no gate is named complexty"):
        lint.run(repo.root, ["complexty"])


def test_a_project_of_contracts_alone_has_no_python_to_judge(shop, capsys) -> None:
    subprocess.run(["git", "init", "-q", str(shop.root)], check=True)
    for gate in ("types", "complexity", "sprawl", "copies"):
        assert lint.run(shop.root, [gate]) == 0
        assert "no Python" in capsys.readouterr().out
    assert lint.run(shop.root, ["contracts"]) == 0


def uses(path: Path) -> list[str]:
    return re.findall(r"uses: (\S+)", path.read_text())


def test_every_action_is_pinned_to_a_commit() -> None:
    files = [
        *(REPOSITORY / ".github").rglob("*.yml"),
        REPOSITORY / "src/covenant/template/workflow.yml",
    ]
    named = [use for path in files for use in uses(path) if not use.startswith(("./", "jtouley/"))]
    assert len(named) > 5
    assert [use for use in named if not re.search(r"@[0-9a-f]{40}$", use)] == []


def test_a_new_project_gets_the_hooks_covenant_itself_runs() -> None:
    ours, theirs = (
        yaml.safe_load(path.read_text())["repos"]
        for path in (
            REPOSITORY / ".pre-commit-config.yaml",
            REPOSITORY / "src/covenant/template/pre-commit-config.yaml",
        )
    )
    del ours[1]["hooks"][0]["exclude"]  # covenant's own lake package is code
    assert ours == theirs
