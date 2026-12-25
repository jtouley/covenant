"""A repository builds with covenant, not onto it.

A repository's own are its contracts, its config, its SQL, and code for what only it reads: adapter
types and a source model, both named in covenant.yaml. What another repository would want too
belongs in covenant, so this finds where one was started locally:

    internals    imports a covenant module that is not in PUBLIC, or a name with an underscore
    patches      sets an attribute on something of covenant's
    contracts    finds contract files itself, instead of taking covenant's tables
    dbt          runs or imports dbt itself, instead of `covenant build`
    rules        defines a generic dbt test, instead of a rule type every contract could use
    downloads    fetches files and fingerprints them itself, instead of a catalog entry

A finding is excused only under `workarounds:` in covenant.yaml, by file, with the reason and the
number of the issue in covenant that asks for the general form. One that excuses nothing is refused,
so an entry goes when the issue is done. Tests may do all of this.

It reads the code and does not run it, so code set on getting round it can. It is there to make the
central issue the easy way, not to guard against its own author.
"""

import ast
import re
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

from covenant.project import WORKAROUND_KINDS, Project
from covenant.skills_sync import TARGET as SKILLS
from covenant.versions import git

ISSUES = "https://github.com/jtouley/covenant/issues"
# The modules a repository may import. Anything else may change without notice.
PUBLIC = {
    "covenant.contracts",
    "covenant.files",
    "covenant.generate",
    "covenant.products",
    "covenant.project",
    "covenant.quality",
    "covenant.status",
    "covenant.versions",
    "covenant.build.manifest",
    "covenant.build.release",
    "covenant.build.run",
    "covenant.lake.accept",
    "covenant.lake.checkpoint",
    "covenant.lake.fetch",
    "covenant.lake.formats",
    "covenant.lake.ingest",
    "covenant.lake.landing",
    "covenant.lake.remote",
    "covenant.lake.sources",
    "covenant.lake.store",
    "covenant.lake.typed",
}
_PACKAGES = {name.rpartition(".")[0] for name in PUBLIC}
_CONTRACT_FILE = ".odcs.y"
_HTTP_CLIENTS = {"aiohttp", "httpx", "requests", "urllib3", "urllib.request"}
_GENERIC_TEST = re.compile(r"\{%-?\s*(?:test|data_test)\s+(\w+)")

Finding = tuple[str, str]  # its kind, and what was found where


def _inside(module: str) -> bool:
    return module == "covenant" or module.startswith("covenant.")


def _imports(tree: ast.AST) -> Iterator[tuple[int, str, str | None, str]]:
    """Each absolute import: its line, the module, the name taken from it, and what it is called."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                yield node.lineno, name.name, None, name.asname or name.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            for name in node.names:
                yield node.lineno, node.module, name.name, name.asname or name.name


def _is_public(module: str, name: str | None) -> bool:
    if name is not None and name.startswith("_") and name != "__version__":
        return False
    if module in PUBLIC:
        return True
    # `from covenant.lake import store`, and `from covenant import __version__`.
    return module in _PACKAGES and (name == "__version__" or f"{module}.{name}" in PUBLIC)


def _root_name(node: ast.expr) -> str | None:
    while isinstance(node, ast.Attribute):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def _set_attributes(tree: ast.AST) -> Iterator[tuple[int, ast.expr]]:
    """What each `a.b = c` and `setattr(a, "b", c)` sets an attribute on."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            yield node.lineno, node.value
        elif isinstance(node, ast.Call) and _root_name(node.func) == "setattr" and node.args:
            yield node.lineno, node.args[0]


def _texts(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """The strings the code uses. Docstrings only talk, and `root / "dbt"` is a folder."""
    talk = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            talk.add(id(node.right))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in talk:
            yield node.lineno, node.value


def in_python(text: str) -> Iterator[Finding]:
    tree = ast.parse(text)
    imports = list(_imports(tree))
    for line, module, name, _ in imports:
        if _inside(module) and not _is_public(module, name):
            yield "internals", f"line {line} imports {module}{f'.{name}' if name else ''}"
        elif module.split(".")[0] == "dbt":
            yield "dbt", f"line {line} imports {module}"
    yield from _patches(tree, {called for _, module, _, called in imports if _inside(module)})
    if any(_is_client(module, name) for _, module, name, _ in imports):
        yield from _fingerprints(tree)
    for line, said in _texts(tree):
        if _CONTRACT_FILE in said:
            yield "contracts", f"line {line} looks for contract files"
        elif said == "dbt" or said.startswith(
            "dbt.cli"
        ):  # the command, or `python -m dbt.cli.main`
            yield "dbt", f"line {line} names the dbt command"


def _patches(tree: ast.AST, ours: set[str]) -> Iterator[Finding]:
    for line, target in _set_attributes(tree):
        if _root_name(target) in ours:
            yield "patches", f"line {line} sets an attribute on {ast.unparse(target)}"


def _is_client(module: str, name: str | None) -> bool:
    return bool({module, module.split(".")[0], f"{module}.{name}"} & _HTTP_CLIENTS)


def _fingerprints(tree: ast.AST) -> Iterator[Finding]:
    """Each use of hashlib, but for `sha256(text.encode())`: that is a key of its own making, and
    not the bytes a publisher sent."""
    lines = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and _root_name(node.func) == "hashlib"
        and not (node.args and ast.unparse(node.args[0]).endswith(".encode()"))
    ]
    for line in sorted(lines):
        yield "downloads", f"line {line} fingerprints what this file downloads"


def in_sql(text: str) -> Iterator[Finding]:
    for name in _GENERIC_TEST.findall(text):
        yield "rules", f"defines the generic test {name}"


def _files(project: Project) -> Iterator[str]:
    listed = git(project.root, "ls-files", "--cached", "--others", "--exclude-standard")
    theirs = (SKILLS, f"{project.config.dbt}/macros/covenant/")
    for name in listed.decode().splitlines():
        tests = {"tests", "test"} & set(Path(name).parts[:-1]) and name.endswith(".py")
        if not tests and not name.startswith(theirs) and (project.root / name).is_file():
            yield name


def problems(project: Project) -> list[str]:
    found: dict[tuple[str, str], list[str]] = defaultdict(list)
    readers = {".py": in_python, ".sql": in_sql}
    for name in _files(project):
        if reader := readers.get(Path(name).suffix):
            for kind, said in reader((project.root / name).read_text(encoding="utf-8")):
                found[name, kind].append(said)
    listed = project.config.workarounds
    excused = {(name, kind) for name, entry in listed.items() for kind in entry.kinds}
    unexcused = [
        f"{name}: {kind}: {what}"
        for (name, kind), whats in sorted(found.items())
        if (name, kind) not in excused
        for what in whats
    ]
    idle = sorted(excused - set(found))
    return unexcused + [
        f"workarounds excuses {n} for {k}, which it no longer does" for n, k in idle
    ]


def run(root: Path) -> int:
    project = Project.load(root)
    said = problems(project)
    if said:
        print("\n".join(said))
        print(
            f"\ncovenant should do this for every repository. Open an issue: {ISSUES}\n"
            "Until it does, list the file under workarounds: in covenant.yaml with that issue's "
            f"number, a reason, and its kinds ({', '.join(WORKAROUND_KINDS)})."
        )
    for name, entry in sorted(project.config.workarounds.items()):
        print(f"waiting for {ISSUES}/{entry.issue}: {name}: {entry.reason}")
    return int(bool(said))
