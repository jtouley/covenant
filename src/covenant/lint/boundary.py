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

It reads the Python and SQL and does not run it, so code set on getting round it can, and a Makefile
or a shell script is not read. It is there to make the central issue the easy way, not to guard
against its own author.
"""

import ast
import re
from collections import defaultdict
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

from covenant.generate import is_generated
from covenant.project import WORKAROUND_KINDS, Project
from covenant.skills_sync import TARGET as SKILLS
from covenant.versions import listed

ISSUES = "https://github.com/jtouley/covenant/issues"
# The modules a repository may import. Anything else may change without notice.
PUBLIC = {
    "covenant.ask",
    "covenant.contracts",
    "covenant.files",
    "covenant.generate",
    "covenant.products",
    "covenant.project",
    "covenant.quality",
    "covenant.status",
    "covenant.testing",
    "covenant.versions",
    "covenant.build.adopt",
    "covenant.build.questions",
    "covenant.build.kept",
    "covenant.build.manifest",
    "covenant.build.part",
    "covenant.build.release",
    "covenant.build.run",
    "covenant.build.staged",
    "covenant.build.steps",
    "covenant.build.timing",
    "covenant.build.unchanged",
    "covenant.lake.accept",
    "covenant.lake.checkpoint",
    "covenant.lake.exports",
    "covenant.lake.fetch",
    "covenant.lake.fixed",
    "covenant.lake.folder",
    "covenant.lake.follow",
    "covenant.lake.formats",
    "covenant.lake.huggingface",
    "covenant.lake.ingest",
    "covenant.lake.landing",
    "covenant.lake.remote",
    "covenant.lake.secrets",
    "covenant.lake.sources",
    "covenant.lake.store",
    "covenant.lake.typed",
}
_PACKAGES = {name.rpartition(".")[0] for name in PUBLIC}
# A contract file by its name or a pattern. With a space in it, a text only talks about one.
_CONTRACT_FILE = re.compile(r"\S*\.odcs\.y\S*")
_LISTS_FILES = {"glob", "iglob", "iterdir", "listdir", "rglob", "scandir", "walk"}
_STARTS_PROGRAMS = {
    "call",
    "check_call",
    "check_output",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "getoutput",
    "getstatusoutput",
    "popen",
    "run",
    "system",
    "which",
}
# dbt as a word of a shell command, by its name or a path to it.
_DBT_COMMAND = re.compile(r"(?:^|[\s;&|(/])dbt(?:\s|$)")
# Without `docs` and `source`, which stand beside `dbt` in a list of folders too.
_DBT_VERBS = set(
    "build clean clone compile debug deps init list ls parse retry run run-operation seed show "
    "snapshot test".split()
)
_HTTP_CLIENTS = {"aiohttp", "httpx", "requests", "urllib3", "urllib.request"}
# `{% macro test_x(...) %}` is the older way to write `{% test x(...) %}`, and dbt still takes it.
_GENERIC_TEST = re.compile(r"\{%[-+]?\s*(?:(?:data_)?test\s+|macro\s+test_)(\w+)")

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


def _names_contracts(tree: ast.AST) -> Iterator[int]:
    """Where the code names a contract file, or lists the files of a folder of contracts. A
    docstring only talks."""
    talk = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in talk and _CONTRACT_FILE.fullmatch(node.value):
                yield node.lineno
        elif isinstance(node, ast.Call) and _last_name(node.func) in _LISTS_FILES:
            said = ast.unparse(node)
            if "contracts" in said.lower() and not _CONTRACT_FILE.search(said):
                yield node.lineno


def _last_name(node: ast.expr) -> str:
    return ast.unparse(node).rpartition(".")[2]


def _is_dbt(node: ast.AST | None) -> bool:
    """`dbt`, a path to it, or the module that `python -m` runs."""
    said = node.value if isinstance(node, ast.Constant) else None
    if not isinstance(said, str):
        return False
    return said.rpartition("/")[2] == "dbt" or said == "dbt.cli.main"


def _in_a_list(node: ast.List | ast.Tuple) -> Iterator[int]:
    """dbt as a list of arguments has it: first, or with an argument of dbt's or no plain text after
    it. In any other list it is a folder."""
    for item, after in pairwise([*node.elts, None]):
        if item is None or not _is_dbt(item):
            continue
        said = str(after.value) if isinstance(after, ast.Constant) else ""
        folder = said if after else item is not node.elts[0]
        if not folder or said in _DBT_VERBS or said.startswith("-"):
            yield item.lineno


def _in_a_shell(call: ast.Call) -> Iterator[int]:
    """dbt in the text given to what starts a program."""
    given = call.args[0] if call.args else None
    if _last_name(call.func) not in _STARTS_PROGRAMS or isinstance(given, ast.List | ast.Tuple):
        return
    parts = [n.value for n in ast.walk(given) if isinstance(n, ast.Constant)] if given else []
    if _DBT_COMMAND.search(" ".join(map(str, parts))):
        yield call.lineno


def _names_dbt(tree: ast.AST) -> Iterator[int]:
    for node in ast.walk(tree):
        if isinstance(node, ast.List | ast.Tuple):
            yield from _in_a_list(node)
        elif isinstance(node, ast.Call):
            yield from _in_a_shell(node)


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
    for line in _names_contracts(tree):
        yield "contracts", f"line {line} looks for contract files"
    for line in _names_dbt(tree):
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
    """The project's own files: no test, no skill, and nothing covenant generated."""
    for name in listed(
        project.root, "ls-files", "--cached", "--others", "--exclude-standard", "*.py", "*.sql"
    ):
        path = project.root / name
        tests = {"tests", "test"} & set(Path(name).parts[:-1]) and name.endswith(".py")
        if not tests and not name.startswith(SKILLS) and path.is_file() and not is_generated(path):
            yield name


def _found(path: Path, name: str) -> list[Finding]:
    reader = in_python if path.suffix == ".py" else in_sql
    try:
        return list(reader(path.read_text(encoding="utf-8")))
    except SyntaxError as exc:
        raise ValueError(f"{name}, line {exc.lineno}: {exc.msg}") from None
    except UnicodeDecodeError as exc:
        raise ValueError(f"{name} is not UTF-8 text: {exc.reason} at byte {exc.start}") from None


def problems(project: Project) -> list[str]:
    found: dict[tuple[str, str], list[str]] = defaultdict(list)
    for name in _files(project):
        for kind, said in _found(project.root / name, name):
            found[name, kind].append(said)
    entries = project.config.workarounds
    excused = {(name, kind) for name, entry in entries.items() for kind in entry.kinds}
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
