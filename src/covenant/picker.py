"""`covenant test`: the tests of what changed since the branch left main, or every test.

The tests that find files from where they stand (`__file__`) may read any file, so they run on
every change. Another test file is left out only where nothing leads from it to a changed file:
not an import, not a module's name in a string, not a `-m` that runs one. The rest runs every test:
a file that is no module and no document, a conftest.py, a module that no test reaches or that a
data file names (dbt and the like load those), a deleted file, and a pyproject.toml or uv.lock that
changed in more than the project's own version. A document runs the tests that name its kind.

Tests are left out by `pytest --ignore`, so a test file that this does not know of still runs.
More arguments for pytest, in pyproject.toml:

    [tool.covenant_test]
    pytest_args = ["-n", "auto"]
"""

import ast
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from covenant.lint.base import merge_base_or_none
from covenant.lint.sprawl import _is_test_file, _tools
from covenant.versions import GitError, changed_files, listed, merge_base, show, top

# What describes and does not run. Text files are not here: requirements.txt decides what runs.
DOCUMENTS = (".md", ".png", ".svg", ".jpg", "LICENSE", "NOTICE")
# `__file__` handed to a call, as in Path(__file__): not merely written into a string.
LOOKS_AROUND = re.compile(r"__file__\s*\)")
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.\w+)+")


class Every(Exception):
    """Why every test has to run."""


class Graph:
    """Which files of the repository each Python file leads to."""

    def __init__(self, root: Path) -> None:
        self.root = root
        files = listed(root, "ls-files", "--cached", "--others", "--exclude-standard")
        self.files = [name for name in files if (root / name).is_file()]
        self.modules = [name for name in self.files if name.endswith(".py")]
        self.names: dict[str, set[str]] = {}
        for name in self.modules:
            parts = _parts(name)
            for start in range(len(parts)):
                self.names.setdefault(".".join(parts[start:]), set()).add(name)
        self.edges = {name: self._refs(name) for name in self.modules}
        self.tests = [name for name in self.modules if _is_test_file(name)]
        self.reached = {name: self._reach(name) for name in self.tests}

    def _refs(self, name: str) -> set[str]:
        try:
            tree = ast.parse(_read(self.root / name))
        except SyntaxError as exc:
            raise Every(f"{name} does not parse") from exc
        said: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import | ast.ImportFrom):
                said += _imports(_parts(name), name.endswith("__init__.py"), node)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                # A test may name a module inside code it hands on; elsewhere the whole string must.
                if _is_test_file(name):
                    said += DOTTED.findall(node.value)
                elif DOTTED.fullmatch(node.value):
                    said.append(node.value)
            elif isinstance(node, ast.List | ast.Tuple):
                said += _run_by(node)
        found = set()
        for dotted in said:
            parts = dotted.split(".")
            for end in range(1, len(parts) + 1):  # importing a module runs its packages too
                found |= self.names.get(".".join(parts[:end]), set())
        return found - {name}

    def _reach(self, start: str) -> set[str]:
        seen: set[str] = set()
        left = [start]
        while left:
            name = left.pop()
            if name not in seen:
                seen.add(name)
                left += self.edges[name]
        return seen

    def using(self, module: str) -> set[str]:
        return {test for test, reached in self.reached.items() if module in reached}

    def named_by_data(self, module: str) -> str | None:
        """The file, no Python and no document, that names a module, if one does."""
        parts = _parts(module)
        dotted = ".".join(parts[1:] if parts[0] == "src" else parts)
        if "." not in dotted:
            return None
        whole = re.compile(rf"(?<![\w.]){re.escape(dotted)}(?!\w)".encode())
        for name in self.files:
            if not name.endswith((".py", *DOCUMENTS)) and whole.search(
                (self.root / name).read_bytes()
            ):
                return name
        return None

    def saying(self, sign: re.Pattern[str]) -> set[str]:
        """The tests that say it, themselves or in a helper that stands in their folder."""
        found = set()
        for test, reached in self.reached.items():
            own = [n for n in reached if n.split("/")[0] == test.split("/")[0]]
            if any(sign.search(_read(self.root / n)) for n in own):
                found.add(test)
        return found

    def holds_code(self, path: str) -> bool:
        folder = path.split("/")[0] + "/"
        return "/" in path and any(name.startswith(folder) for name in self.modules)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _parts(name: str) -> list[str]:
    parts = list(Path(name).with_suffix("").parts)
    return parts[:-1] if parts[-1] == "__init__" and len(parts) > 1 else parts


def _imports(module: list[str], package: bool, node: ast.Import | ast.ImportFrom) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    above = module[: len(module) - node.level + package] if node.level else []
    base = ".".join([*above, *([node.module] if node.module else [])])
    return [base, *(f"{base}.{alias.name}".lstrip(".") for alias in node.names)]


def _run_by(command: ast.List | ast.Tuple) -> list[str]:
    """The modules a command runs with `-m`."""
    words = [e.value if isinstance(e, ast.Constant) else None for e in command.elts]
    after = [w for before, w in zip(words, words[1:], strict=False) if before == "-m"]
    return [f"{w}.__main__" for w in after if isinstance(w, str)]


def _without_version(name: str, text: str) -> dict[str, Any]:
    """A pyproject.toml or uv.lock without the version of the project itself."""
    document = tomllib.loads(text)
    if name == "pyproject.toml":
        document.get("project", {}).pop("version", None)
    for package in document.get("package", []):
        if "." in (package["source"].get("editable"), package["source"].get("virtual")):
            package.pop("version", None)
    return document


def _only_the_version(root: Path, base: str, name: str) -> bool:
    before = show(root, base, name)
    if before is None or not (root / name).is_file():
        return False
    return _without_version(name, before.decode()) == _without_version(name, _read(root / name))


def _of_module(graph: Graph, name: str) -> set[str]:
    if Path(name).name == "conftest.py":
        raise Every(f"{name} changed, which any test may use")
    if by := graph.named_by_data(name):
        raise Every(f"{name} changed, which {by} names")
    if not (found := graph.using(name)):
        raise Every(f"{name} changed, and no test is seen to use it")
    return found


def _of(graph: Graph, base: str, name: str) -> set[str]:
    """The test files that one changed file calls for."""
    if name in graph.edges:
        return _of_module(graph, name)
    if name.endswith(".py") and _is_test_file(name) and not (graph.root / name).exists():
        return set()
    if not (graph.root / name).is_file():
        raise Every(f"{name} was deleted or is no file")
    if name in ("pyproject.toml", "uv.lock") and _only_the_version(graph.root, base, name):
        return set()
    if name.endswith(DOCUMENTS) and not graph.holds_code(name):
        kind = Path(name).suffix or Path(name).name
        return graph.saying(re.compile(re.escape(kind)))
    raise Every(f"{name} changed, and what reads it can't be told")


def pick(root: Path, base: str, changed: Iterable[str]) -> tuple[list[str], list[str]]:
    """The test files to run and those to leave out, for files that changed since `base`."""
    graph, names = Graph(root), sorted(changed)
    chosen = graph.saying(LOOKS_AROUND) if names else set()
    for name in names:
        chosen |= _of(graph, base, name)
    return sorted(chosen), sorted(set(graph.tests) - chosen)


def _choose(root: Path, ref: str | None) -> tuple[list[str], str]:
    """The tests to leave out, and what to say of the choice."""
    try:
        if top(root) != root.resolve():
            raise Every(f"{root.resolve()} is not the top of its checkout")
        base = merge_base(root, ref) if ref else merge_base_or_none(root)
        if base is None:
            raise Every("there is no commit to compare with")
        changed = [name for _, name in changed_files(root, base)]
        chosen, left = pick(root, base, changed)
    except (Every, GitError, ValueError, OSError) as exc:
        return [], f"every test, because {exc}"
    all_of = len(chosen) + len(left)
    said = f"{len(chosen)} of {all_of} test files, for {len(changed)} files changed since {base:.8}"
    return left, "\n".join([said, *(f"  {name}" for name in chosen)])


def run(root: Path, ref: str | None, only_list: bool) -> int:
    left, said = _choose(root, ref)
    print(f"covenant test: {said}", flush=True)
    if only_list:
        return 0
    extra = _tools(root).get("covenant_test", {}).get("pytest_args", [])
    # Nothing chosen: the files pytest would find by name are all left out, and any other runs.
    command = [sys.executable, "-m", "pytest", *extra, *(f"--ignore={name}" for name in left)]
    # Git tells a hook where its repository is, which would send a test's own git there.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(command, cwd=root, env=env, check=False).returncode  # noqa: S603 - pytest
    return 0 if done == 5 else done  # 5: there was no test to run
