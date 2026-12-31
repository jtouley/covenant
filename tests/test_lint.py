"""The code gates: each seen to fail on what it is for, and to pass once that is mended."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from conftest import git

from covenant import lint, roads, skills_sync
from covenant.cli import main
from covenant.lint import base, copies, sprawl

REPOSITORY = Path(__file__).parents[1]


def _nested(depth: int) -> str:
    """A function of cognitive complexity 1 + 2 + ... + depth."""
    lines = [f"{'    ' * level}if a > {level}:\n" for level in range(1, depth + 1)]
    return f"def tangled(a):\n{''.join(lines)}{'    ' * (depth + 1)}return a\n    return None\n"


TANGLED = _nested(6)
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


def test_the_limit_is_15(repo) -> None:
    at_the_limit = _nested(5)
    repo.write("src/new.py", at_the_limit)
    assert lint.run(repo.root, ["complexity"]) == 0
    repo.write("src/new.py", at_the_limit.replace("return None", "return None if a else 1"))
    assert lint.run(repo.root, ["complexity"]) != 0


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


@pytest.mark.parametrize(
    "ref",
    [
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/master",
        "refs/heads/main",
        "refs/heads/master",
    ],
)
def test_without_origin_main_another_main_line_is_the_base(repo, ref) -> None:
    repo.git("checkout", "-q", "-b", "work")
    repo.git("branch", "-D", "main")
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    repo.git("update-ref", ref, "HEAD")
    repo.write("src/new.py", TANGLED)
    repo.commit()
    assert lint.run(repo.root, ["complexity"]) != 0


def test_no_base_among_earlier_commits_is_refused_and_no_commit_is_skipped(repo, capsys) -> None:
    repo.git("checkout", "-q", "-b", "work")
    repo.git("branch", "-D", "main")
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    with pytest.raises(ValueError, match="no commit to compare with.*Set COVENANT_BASE"):
        lint.run(repo.root, ["complexity"])
    repo.write("covenant.yaml", "")
    repo.git("checkout", "-q", "--orphan", "first")
    assert lint.run(repo.root, ["versions", "workflows"]) == 0
    said = capsys.readouterr().out
    assert "skipped versions: no earlier commit to compare with" in said
    assert "skipped workflows: no .github/workflows" in said


def test_what_an_ignore_comment_or_a_baseline_lets_through_is_said(repo, capsys) -> None:
    repo.write("src/new.py", TANGLED.replace("(a):", "(a):  # complexipy: ignore"))
    repo.write("src/more.py", "def unused():\n    return 1\n")
    sprawl.update(repo.root, accept_new=True)
    capsys.readouterr()
    assert lint.run(repo.root, ["complexity", "sprawl"]) == 0
    said = capsys.readouterr().out
    assert "ok   complexity\n     note: not judged, for this change adds an ignore comment" in said
    assert "src/new.py" in said
    assert (
        "note: this change adds 1 to .sprawl-baseline.json, such as dead-code: src/more.py" in said
    )


def test_an_option_is_for_the_gates_named(repo, capsys) -> None:
    unformatted, unused = "import os\nx  =  1\n", "def unused():\n    return 1\n"
    repo.write("src/loose.py", unformatted)
    repo.write("src/more.py", unused)
    baseline = (repo.root / ".sprawl-baseline.json").read_text()
    for fix, accept_new in ((True, False), (False, True)):
        with pytest.raises(ValueError, match="does nothing for openssf; it is for "):
            lint.prepare(repo.root, ["openssf"], fix, accept_new)
    lint.prepare(repo.root, ["copies"], fix=True, accept_new=False)
    lint.prepare(repo.root, ["copies"], fix=False, accept_new=True)
    assert (repo.root / "src/loose.py").read_text() == unformatted
    assert (repo.root / ".sprawl-baseline.json").read_text() == baseline
    lint.prepare(repo.root, ["ruff", "sprawl"], fix=True, accept_new=True)  # the fixes go first
    assert "import os" not in (repo.root / "src/loose.py").read_text()
    accepted = (repo.root / ".sprawl-baseline.json").read_text()
    assert "unused function 'unused'" in accepted and "import 'os'" not in accepted


def test_a_stale_lock_fails(repo) -> None:
    project = '[project]\nname = "shop"\nversion = "{}"\nrequires-python = ">=3.13"\n'
    repo.write("pyproject.toml", project.format("1.0"))
    subprocess.run(["uv", "lock", "--quiet"], cwd=repo.root, check=True)
    assert lint.run(repo.root, ["lock"]) == 0
    repo.write("pyproject.toml", project.format("1.1"))
    assert lint.run(repo.root, ["lock"]) != 0


def test_a_contract_changed_without_its_bump_fails(shop, monkeypatch, capfd) -> None:
    monkeypatch.delenv("GITHUB_BASE_REF", raising=False)
    git(shop.root, "init", "-q", "-b", "main")
    git(shop.root, "add", ".")
    git(shop.root, "commit", "-q", "-m", "base")
    commands = (["lint", "versions"], ["versions", "--base", "main"])
    assert [main(["--root", str(shop.root), *c]) for c in commands] == [0, 0]
    shop.edit("contracts/orders.odcs.yaml", lambda d: d["description"].update(usage="Other words."))
    assert [main(["--root", str(shop.root), *c]) for c in commands] == [1, 1]
    assert capfd.readouterr().err.count("bump it to 1.0.1 or higher") == 2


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
    # Switched off, or emptied, is as good as gone.
    for name, said in (
        (".github/workflows/codeql.yml", "CodeQL"),
        (".github/workflows/scorecard.yml", "Scorecard itself"),
        (".github/dependabot.yml", "dependabot"),
        ("SECURITY.md", "SECURITY.md"),
    ):
        path = repo.root / name
        text = path.read_text()
        path.write_text("".join(f"# {x}" for x in text.splitlines(True)) if ".y" in name else "\n")
        assert lint.run(repo.root, ["openssf"]) == 1
        assert said in capsys.readouterr().out
        path.write_text(text)


def test_a_repository_on_github_without_a_workflow_is_asked_too(repo) -> None:
    repo.git("remote", "add", "origin", "https://github.com/example/shop")
    assert lint.run(repo.root, ["openssf"]) == 1


@pytest.mark.parametrize("name", ["codeql.yml", "scorecard.yml"])
def test_a_new_project_gets_covenants_own_workflow(name) -> None:
    ours = REPOSITORY / ".github/workflows" / name
    assert ours.read_text() == (REPOSITORY / "src/covenant/template" / name).read_text()


def test_every_gate_runs_and_the_failed_ones_are_named(repo, capsys) -> None:
    repo.write("src/new.py", TANGLED.replace("tangled", "other"))
    assert lint.run(repo.root, ["complexity", "workflows", "contracts", "versions"]) == 1
    said = capsys.readouterr().out
    assert "FAIL complexity" in said and "skipped contracts: no covenant.yaml" in said
    assert "1 of 4 gates failed: complexity" in said
    with pytest.raises(ValueError, match="no gate is named complexty"):
        lint.run(repo.root, ["complexty"])


def test_a_project_of_contracts_alone_has_no_python_to_judge(shop, capsys) -> None:
    subprocess.run(["git", "init", "-q", str(shop.root)], check=True)
    for gate in ("types", "complexity", "sprawl", "copies"):
        assert lint.run(shop.root, [gate]) == 0
        assert "no Python" in capsys.readouterr().out
    assert lint.run(shop.root, ["contracts"]) == 0


def test_a_new_projects_first_test_passes_the_gates_and_ci_runs_it(shop, capsys) -> None:
    subprocess.run(["git", "init", "-q", str(shop.root)], check=True)
    shop.write("tests/test_sample.py", "def test_nothing() -> None:\n    pass\n")
    assert lint.run(shop.root, ["types"]) == 0
    assert "leaves no file to check" in capsys.readouterr().out
    shop.write("shop/own.py", "x: int = 'text'\n")
    assert lint.run(shop.root, ["types"]) != 0
    flow = yaml.safe_load((shop.root / ".github/workflows/covenant.yml").read_text())
    (step,) = [s for s in flow["jobs"]["build"]["steps"] if "pytest" in s.get("run", "")]
    assert "tests/**/test_*.py" in step["if"]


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


TEMPLATE_HOOKS = "src/covenant/template/pre-commit-config.yaml"


def hooks(path: Path) -> list[dict]:
    return [hook for repo in yaml.safe_load(path.read_text())["repos"] for hook in repo["hooks"]]


def test_a_new_project_gets_the_hooks_covenant_itself_runs() -> None:
    ours, theirs = (
        hooks(REPOSITORY / name) for name in (".pre-commit-config.yaml", TEMPLATE_HOOKS)
    )
    # What each leaves alone differs: covenant's skills are elsewhere, and its lake package is code.
    without = lambda held: [{k: v for k, v in h.items() if k != "exclude"} for h in held]  # noqa: E731
    assert without(ours) == without(theirs)


def test_the_guards_read_a_projects_own_skills_and_the_copied_ones_stay_as_they_are() -> None:
    assert "exclude" not in yaml.safe_load((REPOSITORY / TEMPLATE_HOOKS).read_text())
    skipping = {h["id"]: h["exclude"] for h in hooks(REPOSITORY / TEMPLATE_HOOKS) if "exclude" in h}
    assert not {"no-data-files", "detect-private-key", "check-added-large-files"} & set(skipping)
    assert {"trailing-whitespace", "end-of-file-fixer", "mixed-line-ending"} <= set(skipping)
    for pattern in skipping.values():
        assert all(re.search(pattern, name) for name in skills_sync.files())
        assert not re.search(pattern, ".claude/skills/mine/SKILL.md")


def copied(shop, *folders: str) -> None:
    """The shop's project once more, complete in a folder of its own, under Git."""
    git(shop.root, "init", "-q")
    whole = shop.root.with_name("whole")
    shutil.copytree(shop.root, whole, ignore=shutil.ignore_patterns(".git"))
    for folder in folders:
        shutil.copytree(whole, shop.root / folder)


def wrong(shop, folder: str) -> None:
    def odd(d):
        d["schema"][0]["nonsense"] = True

    path = shop.root / folder / "contracts/orders.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    odd(document)
    path.write_text(yaml.safe_dump(document, sort_keys=False))


def test_a_project_complete_in_its_own_folder_is_judged_there(shop, capsys) -> None:
    copied(shop, "second")
    assert lint.run(shop.root, ["contracts"]) == 0
    wrong(shop, "second")
    assert lint.run(shop.root, ["contracts"]) == 1
    said = capsys.readouterr().out
    assert "second/covenant.yaml:\n" in said and "nonsense" in said
    alone = ["--root", str(shop.root), "--config", str(shop.root / "second/covenant.yaml")]
    assert main([*alone, "lint", "contracts"]) == 1


def test_projects_are_judged_where_the_root_has_none(shop, capsys) -> None:
    copied(shop, "a", "b")
    for left in ("covenant.yaml", "contracts", "transform"):
        path = shop.root / left
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    assert base.configs(shop.root) == [shop.root / f"{name}/covenant.yaml" for name in "ab"]
    (shop.root / "b/covenant.yaml").write_text("name: [\n")
    for gate in ("contracts", "sql", "versions"):
        assert lint.run(shop.root, [gate]) == 1
        assert "b/covenant.yaml:\n" in capsys.readouterr().out
    shutil.rmtree(shop.root / "b")
    wrong(shop, "a")
    assert lint.run(shop.root, ["contracts"]) == 1


def test_a_config_whose_paths_can_be_read_from_two_folders_is_refused(shop) -> None:
    copied(shop, "second")
    config = shop.root / "second/covenant.yaml"
    assert base.root_of(shop.root, config) == shop.root / "second"
    (shop.root / "covenant.yaml").unlink()
    both = rf"second/covenant.yaml: .* two folders, {shop.root}/second .* and {shop.root} "
    with pytest.raises(ValueError, match=both):
        base.root_of(shop.root, config)
    for folder in (shop.root, shop.root / "second"):
        (folder / "transform").rename(folder / "elsewhere")
        (folder / "contracts").rename(folder / "others")
    with pytest.raises(ValueError, match="neither .*/second nor .* has the dbt project"):
        base.root_of(shop.root, config)


def test_the_words_are_put_in_every_project(shop, monkeypatch) -> None:
    copied(shop, "second")
    seen = []
    monkeypatch.setattr(roads, "fix", lambda root, config: seen.append((root, config)))
    lint.prepare(shop.root, ["contracts"], fix=True, accept_new=False)
    second = shop.root / "second"
    assert seen == [(root, root / "covenant.yaml") for root in (shop.root, second)]


def test_every_dbt_project_of_a_repository_is_judged(shop, capsys) -> None:
    """A second covenant.yaml is found in Git, so nobody has to name it."""
    git(shop.root, "init", "-q")
    second = yaml.safe_load((shop.root / "covenant.yaml").read_text())
    second |= {"name": "second", "dbt": "second", "contracts": []}
    shop.write("second/covenant.yaml", yaml.safe_dump(second, sort_keys=False))
    project = (shop.root / "transform/dbt_project.yml").read_text()
    shop.write("second/dbt_project.yml", project)
    stacked = "with x as (\n    select 1 as a\n), y as (select a from x)\n\nselect a from y\n"
    shop.write("second/models/intermediate/int_x.sql", stacked)
    assert base.configs(shop.root) == [
        shop.root / "covenant.yaml",
        shop.root / "second/covenant.yaml",
    ]
    assert lint.run(shop.root, ["sql"]) == 1
    said = capsys.readouterr().out
    assert "second/covenant.yaml:\n" in said and "FAIL stacked: int_x stacks 2 queries" in said
    alone = ["--root", str(shop.root), "--config", str(shop.root / "covenant.yaml"), "lint"]
    assert main([*alone, "sql"]) == 0
    assert main(alone) == 1
    assert "--config goes with these gates" in capsys.readouterr().err


@pytest.mark.parametrize(
    "expression",
    [
        "float(rule.comparison.values[0])",
        "sql(given)",
        "float(doc['where'][column.name])",
        "repr(doc['fixed'])",
        "repr(doc.get('multipleOf'))",
        "repr(doc['mustBeBetween'][0])",
        "literal(column.enum[0].value)",
        "f'CAST({rule.threshold} AS DOUBLE)'",
        "f'{given}::DECIMAL(38,2)'",
        "'cast(%s as float)' % given",
        "literal(v) for v in doc['missingValues']",
    ],
)
def test_numbers_gate_stops_local_bypasses(tmp_path, capsys, expression):
    folder = tmp_path / "src/covenant"
    folder.mkdir(parents=True)
    (folder / "other.py").write_text(
        "from covenant.sqltext import literal as sql\n"
        "def render(rule, column, doc):\n"
        "    given = doc['maximum']\n"
        f"    return ({expression})\n"
    )
    assert lint.GATES["numbers"](tmp_path) == 1
    assert "other.py:4:" in capsys.readouterr().out


def test_numbers_gate_allows_observations_and_prepared_sql(tmp_path):
    folder = tmp_path / "src/covenant"
    folder.mkdir(parents=True)
    (folder / "thresholds.py").write_text("text = repr(limit)")
    (folder / "other.py").write_text(
        "def render(rule, row, name):\n"
        "    return float(row[0]), literal(name), rule.comparison.condition\n"
    )
    assert lint.GATES["numbers"](tmp_path) == 0
