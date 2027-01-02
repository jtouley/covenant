"""Which files of the project's own packages a Python model can reach, read from its imports.

A module counts with every package above it, since importing it runs their __init__.py, and with
what it imports in turn. A module that a file names as part of a package counts too, although some
other file may have imported it. Where a text can't tell, as with an import that is worked out when
the code runs, every module does. A file that is not Python always counts, for nothing says who
opens it.
"""

import ast
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

INIT = "__init__.py"
# What finds a module by a name that is worked out.
_FINDERS = frozenset({"importlib", "imp", "pkgutil", "runpy"})
_HARMLESS = frozenset({"importlib.metadata", "importlib.resources"})
_CALLS = frozenset({"__import__", "exec", "eval", "sys.modules"})

Parts = tuple[str, ...]  # the name of a module, without its dots


class _Unclear(Exception):
    """What a file imports can't be told from its text."""


@dataclass
class _File:
    """One Python file, and what stands in it."""

    tree: ast.Module
    above: Parts  # the package that a relative import starts from
    names: dict[str, Parts] = field(default_factory=dict)  # what it calls a module of ours


def reached(model: Path, packages: Mapping[str, Path]) -> set[Path]:
    """The Python files of `packages`, each a name with its folder or its one file, that the model
    can reach."""
    try:
        return _Search(packages).run(model)
    except (_Unclear, SyntaxError, ValueError):
        return {file for at in packages.values() for file in _python_of(at)}


def reached_by(module: str, packages: Mapping[str, Path]) -> set[Path]:
    """The files of a module of `packages` and all that it can reach; none where there is no such
    module."""
    search = _Search(packages)
    parts = tuple(module.split("."))
    if search._at(parts) is None:
        return set()
    try:
        return search.of(parts)
    except (_Unclear, SyntaxError, ValueError):
        return {file for at in packages.values() for file in _python_of(at)}


def _python_of(at: Path) -> Iterator[Path]:
    yield from at.rglob("*.py", recurse_symlinks=True) if at.is_dir() else [at]


class _Search:
    def __init__(self, packages: Mapping[str, Path]) -> None:
        self.packages = packages
        self.found: dict[Path, Parts] = {}  # each file, with the package it lies in

    def run(self, model: Path) -> set[Path]:
        self._read(_File(ast.parse(model.read_bytes()), ()))
        return self._follow()

    def of(self, module: Parts) -> set[Path]:
        if not self._take(module):
            raise ValueError(f"no module {'.'.join(module)}")
        return self._follow()

    def _follow(self) -> set[Path]:
        """What the files taken so far import, and so on from there."""
        done: set[Path] = set()
        while todo := self.found.keys() - done:
            for path in todo:
                done.add(path)
                self._read(_File(ast.parse(path.read_bytes()), self.found[path]))
        return done

    def _at(self, parts: Parts) -> Path | None:
        """The folder or the file of a module of these packages."""
        top = self.packages.get(parts[0]) if parts else None
        if top is None or len(parts) == 1:
            return top
        if (folder := top.joinpath(*parts[1:])).is_dir():
            return folder
        file = folder.with_name(f"{folder.name}.py")
        return file if file.is_file() else None

    def _take(self, parts: Parts) -> bool:
        """Count a module and what is above it. Whether there is one of that name."""
        if (at := self._at(parts)) is None:
            return False
        if len(parts) > 1:
            self._take(parts[:-1])
        if not at.is_dir():
            self.found[at] = parts[:-1]
        elif (init := at / INIT).is_file():
            self.found[init] = parts
        return True

    def _read(self, file: _File) -> None:
        nodes = list(ast.walk(file.tree))
        for node in nodes:
            if isinstance(node, ast.Import):
                self._import(node, file)
            elif isinstance(node, ast.ImportFrom):
                self._import_from(node, file)
        for node in nodes:
            self._named(node, file)

    def _import(self, node: ast.Import, file: _File) -> None:
        for name in node.names:
            parts = tuple(name.name.split("."))
            _refuse_finder(parts)
            if self._take(parts):
                file.names[name.asname or parts[0]] = parts if name.asname else parts[:1]

    def _import_from(self, node: ast.ImportFrom, file: _File) -> None:
        parts = tuple(node.module.split(".")) if node.module else ()
        if node.level:
            parts = (*file.above[: len(file.above) - node.level + 1], *parts)
        self._take(parts)
        for name in node.names:
            _refuse_finder((*parts, name.name))
            if name.name == "*":
                self._refuse_own_list(parts)
            elif self._take((*parts, name.name)):
                file.names[name.asname or name.name] = (*parts, name.name)

    def _refuse_own_list(self, parts: Parts) -> None:
        """A package may say by itself what `import *` takes, and name modules there."""
        at = self._at(parts)
        init = at / INIT if at is not None and at.is_dir() else None
        if init and init.is_file() and "__all__" in init.read_text(encoding="utf-8"):
            raise _Unclear

    def _named(self, node: ast.AST, file: _File) -> None:
        """Count a part of a package that a file names without importing it."""
        spelled = _spelled(node)
        if ".".join(spelled) in _CALLS:
            raise _Unclear
        if spelled and spelled[0] in file.names:
            self._take((*file.names[spelled[0]], *spelled[1:]))
        if not isinstance(node, ast.Call) or _spelled(node.func) != ("getattr",) or not node.args:
            return
        whose = _spelled(node.args[0])
        if whose and whose[0] in file.names:
            raise _Unclear


def _refuse_finder(parts: Parts) -> None:
    if parts[0] in _FINDERS and ".".join(parts[:2]) not in _HARMLESS:
        raise _Unclear


def _spelled(node: ast.AST) -> Parts:
    """The names in a.b.c, or none for anything else."""
    names: list[str] = []
    while isinstance(node, ast.Attribute):
        names.append(node.attr)
        node = node.value
    return (node.id, *reversed(names)) if isinstance(node, ast.Name) else ()
