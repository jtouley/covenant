"""Ratchet on test and code sprawl: what was there is listed in a baseline, anything new fails.

Checks (a key has no line number, so editing a file does not churn the baseline):

test-imports    a module under the tests root imports a test_*.py module. Shared setup belongs in
                conftest.py or a helper module.
fixture-dupes   one fixture name is defined in more than one file (a copy, or a shadow of conftest).
dead-code       vulture, configured in [tool.vulture]. Repeated findings in one file are numbered,
                so a second cannot hide behind a baselined first.
dead-fixtures   pytest --dead-fixtures: fixtures nothing requests. It collects the whole suite, so
                CI's test job runs it and the commit hook does not.
root-tests      a test module lies directly in the tests root instead of in a folder of its feature.
                It looks in one root, `tests`, a folder of the repository that holds its test
                files, for the two file names pytest collects by default,
                test_*.py and *_test.py: not a custom python_files, nor a further test root.
                conftest.py and helper modules may stay. Off until `checks` names it.

The baseline only shrinks. A key in it that no longer occurs fails, so a fix drops it in the same
change. It also holds a digest of the settings that decide what counts, so a loosened one is never
silent. `covenant lint --fix` drops fixed keys; only `--accept-new` adds one, or records settings.

Settings, all optional, in [tool.check_sprawl]:

    tests = "tests"                       the tests root
    baseline = ".sprawl-baseline.json"
    checks = [...]                        those to run (default: all but root-tests)
    pytest_args = []                      more arguments for pytest --dead-fixtures
    dead_code_report = []                 only findings under these path prefixes count
    dead_code_kinds = []                  only these vulture kinds count (KINDS), "function" for one
                                          vulture calls an "unused function"

From health-data-registry's and wine-registry's check_sprawl.py, whose baselines read as they are.
"""

import ast
import fnmatch
import hashlib
import json
import re
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from covenant.lint.base import json_object, note_accepted
from covenant.skills_sync import TARGET as SKILLS
from covenant.versions import listed

SETTINGS_KEY = "_settings_sha256"
JSCPD = ".jscpd.json"
VULTURE_LINE = re.compile(r"^(?P<file>[^:]+):\d+: (?P<what>.+?) \(\d+% confidence")
COLLECTION_ERROR = re.compile(r"^ERROR collecting|^(=+ )?.*\b\d+ errors? in [\d.]+s", re.MULTILINE)
# What vulture calls what it finds, without its "unused ".
KINDS = (
    *("attribute", "class", "function", "import", "method", "property", "variable"),
    *("redundant", "unreachable", "unsatisfiable"),
)
# The two file names pytest collects by default.
TEST_FILES = ("test_*.py", "*_test.py")
FIXTURE_LINE = re.compile(r"^Fixture name: (?P<name>\w+), location: (?P<file>[^:]+):\d+")


def _tools(root: Path) -> dict[str, Any]:
    path = root / "pyproject.toml"
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path} is not valid TOML: {exc}") from None
    return dict(document.get("tool", {}))


def _strings(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"check_sprawl: expected a list of strings, got {value!r}")
    return list(value)


def _check_tests_root(root: Path, settings: dict[str, Any]) -> None:
    """root-tests passes where it finds nothing, so what it looks in has to be a folder here. This
    is asked before a file is read: `..` would read all that lies around the repository."""
    named = settings.get("tests", "tests")
    path = Path(named) if isinstance(named, str) else Path()
    if not path.parts or path.is_absolute() or ".." in path.parts or not (root / path).is_dir():
        raise ValueError(
            f"[tool.check_sprawl] tests = {named!r}: root-tests needs a folder of this repository "
            'to look in, and this is none. Name it from the top, as in tests = "tests", or leave '
            "root-tests out of checks"
        )


class Tree:
    """The repository's tests, parsed, and its settings."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.tools = _tools(root)
        self.settings: dict[str, Any] = self.tools.get("check_sprawl", {})
        if "root-tests" in _strings(self.settings.get("checks")):
            _check_tests_root(root, self.settings)
        self.tests = root / str(self.settings.get("tests", "tests"))
        self.parsed = {
            path: tree
            for path in sorted(self.tests.rglob("*.py"))
            if ".venv" not in path.parts and (tree := _parse(path)) is not None
        }
        self.baseline = root / str(self.settings.get("baseline", ".sprawl-baseline.json"))

    def name(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def module(self, path: Path) -> list[str]:
        return list(path.relative_to(self.root).with_suffix("").parts)

    def checks(self) -> list[str]:
        default = [name for name in CHECKS if name not in OPT_IN]
        names = _strings(self.settings.get("checks", default))
        if unknown := set(names) - set(CHECKS):
            raise ValueError(f"[tool.check_sprawl] checks: no check is named {sorted(unknown)}")
        return names

    def digest(self) -> str:
        """A digest of everything that decides what counts."""
        jscpd = self.root / JSCPD
        counts = {
            "check_sprawl": self.settings,
            "vulture": self.tools.get("vulture", {}),
            "jscpd": json_object(jscpd.read_text("utf-8"), JSCPD) if jscpd.is_file() else None,
        }
        text = json.dumps(counts, sort_keys=True, default=str)
        return hashlib.sha256(text.encode()).hexdigest()


def _parse(path: Path) -> ast.Module | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except SyntaxError:
        return None  # ruff says so


# ---------------------------------------------------------------- the checks


def _test_modules(tree: Tree) -> dict[str, set[Path]]:
    """Every dotted name a test_*.py module can be imported as (sys.path may sit at any level
    above it), with the files it can name."""
    found: dict[str, set[Path]] = defaultdict(set)
    for path in tree.parsed:
        if path.name.startswith("test_"):
            parts = tree.module(path)
            for i in range(len(parts)):
                found[".".join(parts[i:])].add(path)
    return found


def _imported(module: list[str], node: ast.AST) -> list[str]:
    """Dotted names an import could resolve to: the module, and for `from` each module.name."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        package = module[: len(module) - node.level] if node.level else []
        base = ".".join([*package, *([node.module] if node.module else [])])
        return [base, *(f"{base}.{alias.name}".lstrip(".") for alias in node.names)]
    if isinstance(node, ast.Call) and node.args:
        named = ast.unparse(node.func).split(".")[-1] == "import_module"
        arg = node.args[0]
        if named and isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return [arg.value]
    return []


def _test_imports(tree: Tree) -> set[str]:
    """A name only counts when it is a real test module other than the file itself, so
    `from pkg.health import test_connection` (a function) is no finding."""
    modules = _test_modules(tree)
    return {
        f"{tree.name(path)} -> {name.split('.')[-1]}"
        for path, parsed in tree.parsed.items()
        for node in ast.walk(parsed)
        for name in _imported(tree.module(path), node)
        if modules.get(name, set()) - {path}
    }


def _fixture_name(node: ast.AST) -> str | None:
    """The name tests ask for a fixture by: the function's, unless the decorator gives another."""
    if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return None
    for given in node.decorator_list:
        call = given if isinstance(given, ast.Call) else ast.Call(given, [], [])
        if ast.unparse(call.func).split(".")[-1] == "fixture":
            named = next((k.value for k in call.keywords if k.arg == "name"), None)
            return str(named.value) if isinstance(named, ast.Constant) else node.name
    return None


def _fixture_dupes(tree: Tree) -> set[str]:
    where: dict[str, set[str]] = defaultdict(set)
    for path, parsed in tree.parsed.items():
        for node in ast.walk(parsed):
            if name := _fixture_name(node):
                where[name].add(tree.name(path))
    return {f"{name} @ {f}" for name, files in where.items() if len(files) > 1 for f in files}


def _python(tree: Tree, *command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", *command], capture_output=True, text=True, cwd=tree.root, check=False
    )


def _dead_code(tree: Tree) -> set[str]:
    if not tree.tools.get("vulture", {}).get("paths"):
        raise ValueError(
            "pyproject.toml says nowhere what vulture reads for dead code. Add [tool.vulture] with "
            'paths = ["src", "tests"], or leave dead-code out of [tool.check_sprawl] checks'
        )
    kinds = tuple(_strings(tree.settings.get("dead_code_kinds")))
    if unknown := [kind for kind in kinds if kind.split(" ")[0] not in KINDS]:
        raise ValueError(
            f"[tool.check_sprawl] dead_code_kinds: vulture finds no {', '.join(unknown)}, so "
            f"nothing would count; the kinds are {', '.join(KINDS)}"
        )
    done = _python(tree, "vulture")
    if done.returncode not in (0, 3):  # 3: it found some
        raise ValueError(f"vulture failed ({done.returncode}): {done.stderr or done.stdout}")
    # vulture still reads every path it is given, so code only tests use counts as used.
    under = tuple(_strings(tree.settings.get("dead_code_report"))) or ("",)
    seen: Counter[str] = Counter()
    found = set()
    for match in filter(None, map(VULTURE_LINE.match, done.stdout.splitlines())):
        kind = match["what"].removeprefix("unused ")
        if match["file"].startswith(under) and kind.startswith(kinds or ("",)):
            key = f"{match['file']}: {match['what']}"
            seen[key] += 1
            found.add(key if seen[key] == 1 else f"{key} #{seen[key]}")
    return found


def _dead_fixtures(tree: Tree) -> set[str]:
    more = _strings(tree.settings.get("pytest_args"))
    done = _python(tree, "pytest", "--dead-fixtures", "-p", "no:cacheprovider", "-q", *more)
    # 0: none, 11: some, and either even when collection failed. A test module that does not import
    # makes every fixture only it uses look dead, so the output is read for that too.
    if done.returncode not in (0, 11) or COLLECTION_ERROR.search(done.stdout):
        said = f"{done.stdout[-4000:]}{done.stderr[-2000:]}"
        raise ValueError(f"pytest --dead-fixtures failed ({done.returncode}): {said}")
    found = filter(None, map(FIXTURE_LINE.match, done.stdout.splitlines()))
    return {f"{match['file']}::{match['name']}" for match in found}


def _is_test_file(name: str) -> bool:
    return any(fnmatch.fnmatchcase(Path(name).name, pattern) for pattern in TEST_FILES)


def _check_not_elsewhere(tree: Tree) -> None:
    """A root with no test file in it, in a repository that has some, is the wrong root."""
    if any(_is_test_file(path.name) for path in tree.tests.rglob("*.py")):
        return
    found = listed(tree.root, "ls-files", "--cached", "--others", "--exclude-standard", "*.py")
    for name in found:
        theirs = name.startswith(SKILLS) or ".venv" in Path(name).parts
        if _is_test_file(name) and not theirs and (tree.root / name).is_file():
            raise ValueError(
                f"[tool.check_sprawl] tests = {tree.name(tree.tests)!r}: root-tests finds no test "
                f"file there, and there is one at {name}. Name the folder that holds the tests"
            )


def _root_tests(tree: Tree) -> set[str]:
    """By file name alone, so a module that does not parse counts too."""
    _check_not_elsewhere(tree)
    return {
        tree.name(path)
        for pattern in TEST_FILES
        for path in tree.tests.glob(pattern)
        if path.is_file()
    }


CHECKS: dict[str, Callable[[Tree], set[str]]] = {
    "test-imports": _test_imports,
    "fixture-dupes": _fixture_dupes,
    "dead-code": _dead_code,
    "dead-fixtures": _dead_fixtures,
    "root-tests": _root_tests,
}
# A rule about where files stand, which a project takes on by naming it.
OPT_IN = ("root-tests",)
# dead-fixtures collects the whole suite, so it is a gate of its own, on the same baseline.
SLOW = ("dead-fixtures",)
FAST = tuple(name for name in CHECKS if name not in SLOW)
HINTS = {
    "test-imports": "move the shared names into conftest.py or a helper module under tests/",
    "fixture-dupes": "reuse or extend the existing fixture instead of a copy",
    "dead-code": "delete it; if something calls it by name, add it to [tool.vulture] ignore_names",
    "dead-fixtures": "delete the fixture, and any doc that tells people to use it",
    "root-tests": "move it into a folder of its feature under the tests root",
}


# -------------------------------------------------------------- the baseline


def _read(tree: Tree) -> dict[str, Any]:
    if not tree.baseline.is_file():
        return {}
    return json_object(tree.baseline.read_text(encoding="utf-8"), tree.baseline.name)


def _listed(text: str) -> Counter[str]:
    """Every finding a baseline holds, with the check it is for."""
    held = json_object(text, "the baseline")
    return Counter(f"{name}: {key}" for name in CHECKS for key in _strings(held.get(name)))


def _judge(tree: Tree, names: list[str]) -> int:
    baseline, failed = _read(tree), False
    for name in names:
        found, known = CHECKS[name](tree), set(_strings(baseline.get(name)))
        new, fixed = sorted(found - known), sorted(known - found)
        if new:
            print(f"{name}: {len(new)} new ({HINTS[name]})")
            print("\n".join(f"  + {k}" for k in new))
        if fixed:
            print(f"{name}: {len(fixed)} fixed and still in {tree.baseline.name}; run --fix")
            print("\n".join(f"  - {k}" for k in fixed))
        failed = failed or bool(new or fixed)
    if baseline.get(SETTINGS_KEY) != tree.digest():
        print(
            f"the settings of [tool.check_sprawl], [tool.vulture] and {JSCPD} are not the ones "
            f"{tree.baseline.name} records. If the change loosens what counts, revert it; else "
            "record it with covenant lint --accept-new"
        )
        failed = True
    if tree.baseline.is_file():
        note_accepted(tree.root, tree.baseline, _listed)
    return int(failed)


def run(root: Path) -> int:
    tree = Tree(root)
    return _judge(tree, [name for name in tree.checks() if name in FAST])


def run_dead_fixtures(root: Path) -> int:
    return _judge(Tree(root), list(SLOW))


def write_empty_baseline(root: Path) -> str:
    """A new project's: no debt, and today's settings. Gives its name."""
    tree = Tree(root)
    if not tree.baseline.exists():
        _write(tree, {name: [] for name in tree.checks()} | {SETTINGS_KEY: tree.digest()})
    return tree.name(tree.baseline)


def _write(tree: Tree, baseline: dict[str, Any]) -> None:
    tree.baseline.write_text(json.dumps(baseline, indent=2) + "\n", encoding="utf-8")


def update(root: Path, accept_new: bool, only: tuple[str, ...] = (*FAST, *SLOW)) -> None:
    """Drop fixed keys from the baseline; with accept_new, add new ones and today's settings."""
    tree = Tree(root)
    baseline = _read(tree)
    if not baseline and not accept_new:
        return
    # Nothing to drop is no reason to collect the whole test suite.
    names = [n for n in tree.checks() if n in only and (accept_new or baseline.get(n))]
    written = dict(baseline)
    for name in names:
        known, found = set(_strings(baseline.get(name))), CHECKS[name](tree)
        kept = found if accept_new else found & known
        print("".join(f"{name}: - {key}\n" for key in sorted(known - kept)), end="")
        print(
            "".join(f"{name}: + {key}  NEW DEBT ACCEPTED\n" for key in sorted(kept - known)), end=""
        )
        written[name] = sorted(kept)
    if accept_new:
        written[SETTINGS_KEY] = tree.digest()
    if written != baseline:
        _write(tree, written)
