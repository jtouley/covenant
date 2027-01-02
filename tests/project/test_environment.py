"""Every repository runs one environment, and covenant's pyproject.toml is where it is chosen."""

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import covenant
from covenant import environment
from covenant.cli import main
from covenant.lint.base import merge_base_or_none
from covenant.project import Project
from covenant.scaffold import _template

ROOT = Path(__file__).parents[2]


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


@pytest.mark.smoke
def test_every_text_that_names_a_release_names_this_one() -> None:
    tag = f"v{covenant.__version__}"
    named = {
        "README.md": r"jtouley/covenant@(v[0-9.]+)",
        "docs/repositories.md": r'tag = "(v[^"]+)"',
        "CHANGELOG.md": r"(?s)\A# Changelog\n.*?\n## (v\S+)\n",
    }
    for file, pattern in named.items():
        assert re.findall(pattern, (ROOT / file).read_text()) == [tag], file


def _git(root: Path, *args: str) -> str:
    """As someone made up: a runner has no name or address of its own."""
    who = ("-c", "user.name=t", "-c", "user.email=t@invalid", "-c", "commit.gpgsign=false")
    return subprocess.run(
        ["git", "-C", str(root), *who, *args], capture_output=True, text=True, check=True
    ).stdout


def _number(tag: str) -> tuple[int, ...]:
    return tuple(map(int, tag.removeprefix("v").split(".")))


def _parts(changelog: str) -> list[tuple[str, str]]:
    """Each `## ` heading and what stands under it, as release.yml reads them."""
    cut = re.split(r"(?m)^## +(\S+).*$", changelog)
    return list(zip(cut[1::2], cut[2::2], strict=True))


def _bullets(text: str) -> set[str]:
    return {line.strip() for line in text.splitlines() if line.startswith(("- ", "  "))} - {""}


def _waiting_words(root: Path, ref: str | None = None) -> set[str]:
    """The bullets of the files in changes/, here or at a commit."""
    if ref is None:
        texts = [path.read_text() for path in root.glob("changes/*.md")]
    else:
        names = _git(root, "ls-tree", "--name-only", ref, "changes/").split()
        texts = [_git(root, "show", f"{ref}:{name}") for name in names if name.endswith(".md")]
    return _bullets("\n".join(texts))


def _released(changelog: str, latest: str) -> str:
    """The latest release's part and all below it."""
    found = re.search(rf"(?ms)^## {re.escape(latest)}$.*", changelog)
    return found.group().rstrip() if found else ""


def _shipped(root: Path, since: str) -> list[str]:
    """What a repository gets that differs from `since`, apart from the version's own number."""
    changed = _git(root, "diff", "--name-only", since, "--", "src", ".github/actions").split()
    now, then = (
        tomllib.loads(text)["project"] | {"version": None}
        for text in (
            (root / "pyproject.toml").read_text(),
            _git(root, "show", f"{since}:pyproject.toml"),
        )
    )
    return changed + ["[project] in pyproject.toml"] * (now != then)


def _version(root: Path, ref: str) -> str:
    return "v" + tomllib.loads(_git(root, "show", f"{ref}:pyproject.toml"))["project"]["version"]


def _this_change(root: Path, tag: str, part: str, base: str | None) -> list[str]:
    """What the change at hand owes. A push to main is its own base, so it is held to the commit
    before it, once nothing waits to be committed."""
    if base is None:
        return []
    at = _git(root, "rev-parse", base, "HEAD").split()
    if at[0] == at[1] and not _git(root, "status", "--porcelain", "--untracked-files=no"):
        base = "HEAD^"
    if _version(root, base) != tag:  # it makes the release, so its words are the release's
        lost = sorted(_waiting_words(root, base) - _bullets(part))
        return [f"## {tag} leaves out: {'; '.join(lost)}"] if lost else []
    changed = _shipped(root, base)
    if changed and not _waiting_words(root) - _waiting_words(root, base):
        said = "this change says nothing new in changes/, and ships: "
        return [said + ", ".join(changed)]
    return []


def release_problems(root: Path, base: str | None) -> list[str]:
    """What is wrong with how this checkout stands to its releases, as the tags name them.
    `base` is the commit that the change at hand started from."""
    tag = "v" + tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    tags = _git(root, "tag", "--list").split()
    latest = max((t for t in tags if re.fullmatch(r"v\d+\.\d+\.\d+", t)), key=_number)
    log = (root / "CHANGELOG.md").read_text()
    found = []
    if _released(log, latest) != _released(_git(root, "show", f"{latest}:CHANGELOG.md"), latest):
        found.append(
            f"CHANGELOG.md from ## {latest} down is not as {latest} was released: a released "
            "part stays as it is, and what is new goes in changes/"
        )
    if _number(tag) < _number(latest):
        return [*found, f"{tag} is older than {latest}: raise the version past it, or merge main"]
    parts = _parts(log)
    if [name for name, _ in parts[:1]] != [tag]:
        found.append(f"CHANGELOG.md starts with ## {tag}; what waits for a release is in changes/")
    part = dict(parts).get(tag, "")
    if tag == latest:
        if (changed := _shipped(root, latest)) and not _waiting_words(root):
            said = f"say in a file under changes/ what ships since {latest}: "
            found.append(said + ", ".join(changed))
    else:  # a release on its way: the version is raised, and its tag is not there yet
        if not part.strip():
            found.append(f"CHANGELOG.md says nothing under ## {tag}")
        if _waiting_words(root):
            found.append(
                f"{tag} has no tag yet, so no file may wait in changes/: wait for the release and "
                f"`git fetch --tags`, or move what it says under ## {tag} and delete it"
            )
    return found + _this_change(root, tag, part, base)


@pytest.mark.smoke
def test_nothing_ships_unsaid_and_no_release_is_written_over() -> None:
    """The rules of a release (docs/repositories.md#releases), on this checkout."""
    if not (ROOT / ".git").exists() or not _git(ROOT, "tag", "--list", "v*"):
        pytest.skip("no release's tag was fetched")
    assert not release_problems(ROOT, merge_base_or_none(ROOT))


_OLD = "## v1.1.0\n\n- b\n\n## v1.0.0\n\n- a\n"
_PROJECT = '[project]\nname = "x"\nversion = "1.1.0"\ndependencies = []\n'
Files = dict[str, str | None]  # None takes a file away


def _log(above: str = "", old: str = _OLD) -> str:
    return "# Changelog\n\n" + above + old


def _write(root: Path, files: Files) -> None:
    for name, content in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            (root / name).unlink()
        else:
            (root / name).write_text(content)


def _commit(root: Path, files: Files) -> None:
    _write(root, files)
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "c", "--allow-empty", "--no-verify")


def _repository(root: Path) -> None:
    """One that released v1.0.0 and v1.1.0, at its first commit."""
    _git(root, "init", "-q", "-b", "main")
    first = {"pyproject.toml": _PROJECT, "CHANGELOG.md": _log(), "README.md": ""}
    _commit(root, first | {"src/a.py": "a = 1\n", ".github/actions/a.yml": "1\n"})
    _git(root, "tag", "v1.0.0")
    _git(root, "tag", "v1.1.0")


CODE: Files = {"src/a.py": "a = 2\n"}
MORE: Files = {"src/a.py": "a = 3\n"}
SAID: Files = CODE | {"changes/c.md": "- c\n"}
_RAISE: Files = {"pyproject.toml": _PROJECT.replace("1.1.0", "1.2.0")}
RELEASE: Files = _RAISE | {"CHANGELOG.md": _log("## v1.2.0\n\n- c\n\n")}
GATHERED: Files = RELEASE | {"changes/c.md": None}


@pytest.mark.parametrize(
    ("merged", "change", "says"),
    [
        ({}, {}, ""),
        ({}, {"README.md": "x"}, ""),
        ({}, SAID, ""),
        ({}, CODE, "what ships since v1.1.0: src/a.py"),
        ({}, {".github/actions/a.yml": "2\n"}, "what ships since v1.1.0"),
        ({}, {"pyproject.toml": _PROJECT.replace("[]", '["y"]')}, "[project] in pyproject.toml"),
        (SAID, MORE, "says nothing new"),
        (SAID, MORE | {"changes/c.md": "- c\n- d\n"}, ""),
        (SAID, GATHERED, ""),
        ({}, _RAISE, "says nothing under ## v1.2.0"),
        ({}, _RAISE | {"CHANGELOG.md": _log("## v1.2.0\n\n")}, "says nothing under ## v1.2.0"),
        (SAID, RELEASE, "no file may wait in changes/"),
        (SAID, GATHERED | {"CHANGELOG.md": _log("## v1.2.0\n\n- d\n\n")}, "leaves out: - c"),
        ({}, {"CHANGELOG.md": _log(old=_OLD.replace("- b", "- b, c"))}, "as v1.1.0 was released"),
        ({}, {"CHANGELOG.md": _log(old=_OLD.replace("- a", "- z"))}, "as v1.1.0 was released"),
        ({}, {"CHANGELOG.md": _log("## Unreleased\n\n- c\n\n")}, "starts with ## v1.1.0"),
        ({}, {"pyproject.toml": _PROJECT.replace("1.1.0", "1.0.0")}, "older than v1.1.0"),
        ({}, {"pyproject.toml": _PROJECT.replace("1.1.0", "1.0.1")}, "older than v1.1.0"),
    ],
    ids=[
        "as released",
        "docs alone",
        "code, said",
        "code, unsaid",
        "an action, unsaid",
        "a dependency, unsaid",
        "more code under words that are there",
        "more code, said",
        "a release",
        "a version without a part",
        "a version with an empty part",
        "a release that leaves a file behind",
        "a release that drops what a file said",
        "a released part, added to",
        "an older part, changed",
        "a part that is no release",
        "a released version again",
        "a version between releases",
    ],
)
def test_what_a_change_may_do_to_a_release(tmp_path, merged, change, says) -> None:
    _repository(tmp_path)
    _commit(tmp_path, merged)
    _write(tmp_path, change)
    found = release_problems(tmp_path, "HEAD")
    assert says in "\n".join(found) if says else not found


@pytest.mark.parametrize(
    ("before", "pushed", "tagged", "says"),
    [
        (SAID, MORE, False, "says nothing new"),
        (SAID, MORE | {"changes/d.md": "- d\n"}, False, ""),
        (SAID, GATHERED | MORE, True, ""),
        (SAID | GATHERED, MORE, False, "says nothing new"),
        (SAID | GATHERED, MORE | {"changes/d.md": "- d\n"}, False, "no file may wait"),
    ],
    ids=[
        "unsaid",
        "said",
        "the release itself, once tagged",
        "unsaid while the version has no tag",
        "said while the version has no tag",
    ],
)
def test_a_push_to_main_is_held_to_its_own_commit(tmp_path, before, pushed, tagged, says) -> None:
    _repository(tmp_path)
    _commit(tmp_path, {k: v for k, v in before.items() if v is not None})
    _commit(tmp_path, pushed)
    if tagged:
        _git(tmp_path, "tag", "v1.2.0")
    found = release_problems(tmp_path, "HEAD")
    assert says in "\n".join(found) if says else not found


@pytest.mark.parametrize("tagged", [True, False], ids=["after the tag", "before the tag"])
def test_a_change_from_before_a_release_lands_outside_its_part(tmp_path, tagged) -> None:
    """Git merges it cleanly, and nothing runs it again first."""
    _repository(tmp_path)
    _git(tmp_path, "switch", "-qc", "other")
    _commit(tmp_path, CODE | {"changes/b.md": "- b2\n"})
    _git(tmp_path, "switch", "-q", "main")
    _commit(tmp_path, RELEASE)
    if tagged:
        _git(tmp_path, "tag", "v1.2.0")
    _git(tmp_path, "merge", "--squash", "-q", "other")
    _commit(tmp_path, {})
    assert (tmp_path / "CHANGELOG.md").read_text() == RELEASE["CHANGELOG.md"]
    found = release_problems(tmp_path, "HEAD")
    assert "no file may wait" in "\n".join(found) if not tagged else not found


def _workflow(name: str) -> dict:
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text())


def test_a_release_waits_for_a_green_main() -> None:
    jobs = _workflow("ci.yml")["jobs"]
    release, workflow = jobs["release"], _workflow("release.yml")
    assert release["uses"] == "./.github/workflows/release.yml" and release["needs"] == "result"
    assert release["if"] == "github.event_name != 'pull_request' && github.ref == 'refs/heads/main'"
    assert set(jobs["result"]["needs"]) == set(jobs) - {"result", "release"}
    assert list(workflow[True]) == ["workflow_call"]  # YAML reads `on` as true
    assert workflow["concurrency"] == {"group": "release", "cancel-in-progress": False}


def test_the_release_rules_run_whatever_a_pull_request_touches() -> None:
    """One that changes only docs skips the tests, and CHANGELOG.md is docs. `lint` always runs."""
    lint = _workflow("ci.yml")["jobs"]["lint"]
    assert "if" not in lint and lint["steps"][0]["with"]["fetch-depth"] == 0
    assert any("pytest -q -m smoke" in step.get("run", "") for step in lint["steps"])
    marks = getattr(test_nothing_ships_unsaid_and_no_release_is_written_over, "pytestmark", [])
    assert "smoke" in [mark.name for mark in marks]


@pytest.mark.parametrize(
    ("version", "notes"),
    [("1.1.0", None), ("1.2.0", "\n- c\n\n"), ("1.3.0", "")],
    ids=["released already", "a release", "a version without a part"],
)
def test_release_yml_releases_a_version_once_and_only_one_that_is_said(
    tmp_path, version, notes
) -> None:
    (tmp_path / "remote").mkdir()
    _git(tmp_path / "remote", "init", "-q")
    _commit(tmp_path / "remote", {})
    _git(tmp_path / "remote", "tag", "v1.1.0")
    log = _log("## v1.2.0\n\n- c\n\n")
    _write(tmp_path, {"pyproject.toml": _PROJECT.replace("1.1.0", version), "CHANGELOG.md": log})
    jobs = _workflow("release.yml")["jobs"]

    def step(job: str, before: str = "", **given: str) -> subprocess.CompletedProcess[str]:
        (script,) = (s["run"] for s in jobs[job]["steps"] if "run" in s)
        path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
        command = ["bash", "-eo", "pipefail", "-c", before + script]
        env = os.environ | {"PATH": path} | given
        return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True)

    output = tmp_path / "output"
    remote = {"GITHUB_SERVER_URL": str(tmp_path), "GITHUB_REPOSITORY": "remote"}
    assert step("wanted", GITHUB_OUTPUT=str(output), **remote).returncode == 0
    said = output.read_text() if output.exists() else ""
    assert said == ("" if notes is None else f"tag=v{version}\n")
    if notes is None:
        return
    built = step("build", "uv() { :; }\n", TAG=f"v{version}")
    assert built.returncode == (0 if notes else 1)
    assert (tmp_path / "release/notes.md").read_text() == notes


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
