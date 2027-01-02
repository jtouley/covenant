"""Nothing by hand: tables come from contracts, and covenant writes their code. What a person
wrote all the same passes only as long as it is the code that was let in.

What counts is every file that dbt reads as code, by the folders that dbt_project.yml names, those
of local dbt packages too; each dbt package; hooks; the macros under `rules:`; the functions under
`transforms:`; and SQL text in the packages under `answering:`. by-hand.yaml, beside covenant.yaml,
records what passes:

    approved:       the owner's: {kind, name, reason, approved_by, on, fingerprint}
    older:          what was there when the repository took this up: {kind, name, fingerprint}

A fingerprint is of the code and of all that it calls in the repository, so a change to either
ends it. `older:` is written once, by `covenant check --accept-new`, and only shrinks: an entry
that the base branch lacks is refused, and so is one whose code is gone. Everything is read from
files and Git, so two runs say the same.

What can't be followed, such as a folder that is worked out, is refused and can't be approved.
"""

import ast
import datetime as dt
import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

import duckdb
import yaml
from pydantic import Field, ValidationError

from covenant.build.imports import reached, reached_by
from covenant.project import CONFIG_FILE, Project, Strict, read_yaml

REGISTER = "by-hand.yaml"
# What dbt reads, by the kind it finds there: the folder where dbt_project.yml names none, and the
# endings of the files that are code.
_FOLDERS = {
    "model": ("models", (".sql", ".py")),
    "seed": ("seeds", (".csv",)),
    "snapshot": ("snapshots", (".sql", ".py")),
    "macro": ("macros", (".sql",)),
    "test": ("tests", (".sql",)),
    "analysis": ("analyses", (".sql",)),
    "function": ("functions", (".sql", ".py")),
}
# Older names that dbt still may read, and that this does not follow.
_UNFOLLOWED = ("source-paths", "data-paths")
# SQL that dbt runs ahead of or behind a model, in the project or a property file.
_HOOKS = ("pre-hook", "post-hook", "pre_hook", "post_hook", "sql_header", "sql-header")
_RUN_HOOKS = ("on-run-start", "on-run-end")
# The hooks that `covenant init` writes.
_COVENANTS_HOOK = re.compile(r"create schema if not exists \w+|\{\{ *covenant_\w+\(\) *\}\}")
_DEFINES = re.compile(r"\{%-?\s*(?:macro|test|materialization)\s+(\w+)")
_NAME = re.compile(r"\w+")
# A first word of a statement, behind comments and brackets; DuckDB then says whether it is one.
_QUERY = re.compile(
    r"(?:\s|\(|--[^\n]*\n|/\*.*?\*/)*"
    r"(select|with|from|values|insert|update|delete|merge|create|drop|alter|truncate|copy|attach"
    r"|detach|use|set|reset|pragma|pivot|unpivot|install|load|export|import|call|describe|show"
    r"|summarize|explain|checkpoint|vacuum|analyze|prepare|execute|begin|comment)\b",
    re.IGNORECASE | re.DOTALL,
)
_KINDS = (*_FOLDERS, "hook", "package", "rule", "query")


class _Entry(Strict):
    kind: str
    name: str = Field(min_length=1)
    fingerprint: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class _Approved(_Entry):
    reason: str = Field(min_length=10)
    approved_by: str = Field(min_length=2)
    on: dt.date


class _Register(Strict):
    approved: list[_Approved] = []
    older: list[_Entry] = []


@dataclass(frozen=True)
class Item:
    kind: str
    name: str  # a file from the project's root, or what covenant.yaml calls it
    fingerprint: str

    def __str__(self) -> str:
        return f"{self.name} ({self.kind})"


def register_path(project: Project) -> Path:
    return (project.config_path or project.root / CONFIG_FILE).parent / REGISTER


def _register(text: str, where: str) -> _Register:
    try:
        return _Register.model_validate(yaml.safe_load(text) or {})
    except (ValidationError, yaml.YAMLError) as exc:
        raise ValueError(
            f"{where}: {exc}. An approval gives kind, name, fingerprint, reason, approved_by and on"
        ) from None


def _recorded(project: Project) -> _Register:
    path = register_path(project)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    return _register(text, str(path))


def recorded(project: Project) -> set[Path]:
    """The files of models, seeds and snapshots that the register names, as they are or not: the
    check says whether they still hold."""
    held = _recorded(project)
    kinds = ("model", "seed", "snapshot")
    return {project.root / e.name for e in (*held.approved, *held.older) if e.kind in kinds}


class _Code:
    """A project's code by hand, and what of it calls what."""

    def __init__(self, project: Project, generated: set[Path]) -> None:
        self.project = project
        self.generated = {Path(os.path.normpath(path)) for path in generated}
        self.unresolved: list[str] = []
        self.files: dict[str, list[Path]] = {kind: [] for kind in _FOLDERS}
        self.yamls: list[Path] = []
        self.entries: list[tuple[str, Any]] = []  # each dbt package, by name
        self.hooks: list[tuple[Path, list[str]]] = []
        self._read_dbt(project.dbt_dir, set())

    def name(self, path: Path) -> str:
        return Path(os.path.relpath(path, self.project.root)).as_posix()

    # ------------------------------------------------------------------- what dbt reads

    def _mapping(self, path: Path) -> Mapping[str, Any]:
        try:
            held = read_yaml(path) if path.is_file() else {}
        except ValueError as exc:
            self.unresolved.append(str(exc))
            return {}
        return held if isinstance(held, Mapping) else {}

    def _read_dbt(self, folder: Path, seen: set[Path]) -> None:
        if folder in seen:
            return
        seen.add(folder)
        settings = self._mapping(folder / "dbt_project.yml")
        where = self.name(folder / "dbt_project.yml")
        if old := [key for key in _UNFOLLOWED if key in settings]:
            self.unresolved.append(f"{where}: {', '.join(old)} is not followed; use model-paths")
        self._check_installed(folder, settings.get("packages-install-path", "dbt_packages"), where)
        for kind, (usual, endings) in _FOLDERS.items():
            given = settings.get(f"{kind}-paths", [usual])
            for one in [given] if isinstance(given, str) else given or []:
                self._read_folder(folder, str(one), kind, endings, where)
        self._read_hooks(folder / "dbt_project.yml", settings)
        for listed in ("packages.yml", "dependencies.yml"):
            self._read_packages(folder, listed, seen)

    def _read_folder(
        self, dbt: Path, given: str, kind: str, endings: tuple[str, ...], where: str
    ) -> None:
        if "{{" in given or "{%" in given:
            self.unresolved.append(
                f"{where}: {kind}-paths: {given} is worked out; write the folder"
            )
            return
        folder = Path(os.path.normpath(dbt / given))
        if other := _spelled_otherwise(dbt, folder):
            self.unresolved.append(
                f"{where}: {kind}-paths: {given} is on disk as {other}, which dbt reads on some "
                "machines and not on others: spell both alike"
            )
            return
        if not self._is_inside(folder):
            self.unresolved.append(f"{where}: {kind}-paths: {given} is outside the project")
            return
        for path in self._files(folder):
            if path not in self.generated:
                self._take(path, kind, endings)

    def _files(self, folder: Path) -> Iterator[Path]:
        """Every file below it; a link is refused, since what reads the folder may follow it."""
        for root, folders, files in os.walk(folder):
            folders.sort()
            for entry in sorted((*folders, *files)):
                path = Path(root) / entry
                if path.is_symlink():
                    self.unresolved.append(f"{self.name(path)} is a link; it may be read past")
                elif path.is_file():
                    yield path

    def _check_installed(self, dbt: Path, given: Any, where: str) -> None:
        """dbt reads each project in its install folder, which is not in Git; what is, is code
        that no list of packages names."""
        from covenant.versions import GitError, git

        folder = Path(os.path.normpath(dbt / str(given)))
        if "{{" in str(given) or not self._is_inside(folder):
            self.unresolved.append(f"{where}: packages-install-path: {given} can't be followed")
            return
        try:
            kept = git(dbt, "ls-files", "--", str(given)).decode().splitlines()
        except (GitError, OSError):
            return
        if kept:
            self.unresolved.append(
                f"{self.name(folder)}: {len(kept)} files of installed packages are in Git. Take "
                "them out, and list the package in packages.yml"
            )

    def _is_inside(self, folder: Path) -> bool:
        return folder.is_relative_to(self.project.root) and folder.resolve().is_relative_to(
            self.project.root
        )

    def _take(self, path: Path, kind: str, endings: tuple[str, ...]) -> None:
        if path.suffix.lower() in endings:
            self.files[kind].append(path)
        elif path.suffix.lower() in (".yml", ".yaml"):
            self.yamls.append(path)

    def _read_hooks(self, path: Path, held: Any) -> None:
        if hooks := sorted(h for h in _hooks(held) if not _COVENANTS_HOOK.fullmatch(h.strip())):
            self.hooks.append((path, hooks))

    def _read_packages(self, dbt: Path, listed: str, seen: set[Path]) -> None:
        file = dbt / listed
        locks = self._mapping(dbt / "package-lock.yml").get("packages") or []
        for one in self._mapping(file).get("packages") or []:
            if "local" in one:
                self._read_local(dbt, file, str(one["local"]), seen)
            else:
                self._read_listed(file, one, next((k for k in locks if _locks(k, one)), None))

    def _read_local(self, dbt: Path, file: Path, given: str, seen: set[Path]) -> None:
        there = Path(os.path.normpath(dbt / given))
        if self._is_inside(there) and (there / "dbt_project.yml").is_file():
            self._read_dbt(there, seen)
        else:
            why = "is no dbt project in this one"
            self.unresolved.append(f"{self.name(file)}: local: {given} {why}")

    def _read_listed(
        self, file: Path, one: Mapping[str, Any], lock: Mapping[str, Any] | None
    ) -> None:
        source = next((str(one[k]) for k in ("package", "git", "tarball") if k in one), None)
        if source is None or not _pinned(one, lock):
            self.unresolved.append(
                f"{self.name(file)}: {source or one} is not pinned: give a package one exact "
                "version, and a git package a commit in package-lock.yml"
            )
            return
        within = f" in {one['subdirectory']}" if "subdirectory" in one else ""
        self.entries.append((f"{self.name(file)}: {source}{within}", [one, lock]))

    # ------------------------------------------------------------------- what calls what

    @cached_property
    def macros(self) -> dict[str, set[Path]]:
        found: dict[str, set[Path]] = {}
        for path in self.files["macro"]:
            for name in _DEFINES.findall(_text(path)):
                # `duckdb__name` is what a call of `name` may run, by adapter.dispatch.
                for called in {name, name.rpartition("__")[2]}:
                    found.setdefault(called, set()).add(path)
        return found

    @cached_property
    def packages(self) -> dict[str, Path]:
        """The project's own Python packages, by name."""
        # Every module and package that an import could find: a helper counts wherever it lies.
        found: dict[str, Path] = {}
        for folder in (self.project.root, self.project.root / "src"):
            for at in sorted(folder.glob("*")):
                name = at.name.removesuffix(".py")
                if name.isidentifier() and _holds_python(at):
                    found[name] = at
        return found

    def calls(self, text: str) -> set[Path]:
        """The macro files that a text names, and those that they name in turn."""
        found: set[Path] = set()
        todo = [text]
        while todo:
            for word in set(_NAME.findall(todo.pop())):
                more = self.macros.get(word, set()) - found
                found |= more
                todo += [_text(path) for path in sorted(more)]
        return found

    def fingerprint(self, files: Iterable[Path], said: str = "") -> str:
        digest = hashlib.sha256(said.encode())
        for name, path in sorted((self.name(path), path) for path in set(files)):
            held = path.read_bytes().replace(b"\r\n", b"\n")
            digest.update(f"\0{name}\0{hashlib.sha256(held).hexdigest()}".encode())
        return f"sha256:{digest.hexdigest()}"

    # ------------------------------------------------------------------- the items

    def items(self) -> Iterator[Item]:
        yield from self._of_files()
        yield from self._of_hooks()
        for name, held in self.entries:
            yield Item("package", name, self.fingerprint([], json.dumps(held, sort_keys=True)))
        yield from self._of_rules()
        yield from self._of_transforms()
        yield from self._of_answering()

    def _of_files(self) -> Iterator[Item]:
        rules = {rule.macro for rule in self.project.config.rules.values()}
        seen: set[Path] = set()
        for kind, files in self.files.items():
            for path in files:
                text = _text(path)
                # A file of rules alone is counted by its rules.
                only_rules = kind == "macro" and set(_DEFINES.findall(text) or [""]) <= rules
                if path in seen or only_rules or _is_of_the_template(path):
                    continue
                seen.add(path)
                used = {path, *self.calls(text)}
                if path.suffix.lower() == ".py":
                    used |= reached(path, self.packages)
                yield Item(kind, self.name(path), self.fingerprint(used))

    def _of_hooks(self) -> Iterator[Item]:
        for path in self.yamls:
            # Read for hooks alone, so a number that covenant would refuse is dbt's to judge.
            try:
                self._read_hooks(path, yaml.safe_load(_text(path)))
            except yaml.YAMLError as exc:
                self.unresolved.append(f"{self.name(path)} can't be read for hooks: {exc}")
        for path, hooks in self.hooks:
            said = "\n".join(hooks)
            yield Item("hook", self.name(path), self.fingerprint(self.calls(said), said))

    def _of_rules(self) -> Iterator[Item]:
        for name, rule in sorted(self.project.config.rules.items()):
            files = self.calls(rule.macro)
            if rule.macro in self.macros:
                yield Item("rule", name, self.fingerprint(files, rule.model_dump_json()))
            else:
                self.unresolved.append(f"rules: {name}: no macro here is named {rule.macro}")

    def _python(self, module: str, where: str) -> set[Path]:
        if found := reached_by(module, self.packages):
            return found
        self.unresolved.append(f"{where}: {module} is no module of this repository")
        return set()

    def _of_transforms(self) -> Iterator[Item]:
        for name, target in sorted(self.project.config.transforms.items()):
            if files := self._python(target.partition(":")[0], f"transforms: {name}"):
                yield Item("function", name, self.fingerprint(files, target))

    def _of_answering(self) -> Iterator[Item]:
        for package in sorted(self.project.config.answering):
            at = self.packages.get(package)
            if at is None:
                self.unresolved.append(f"answering: {package} is no package of this repository")
                continue
            for path in self._files(at) if at.is_dir() else [at]:
                if path.suffix == ".py" and _holds_sql(path):
                    yield Item("query", self.name(path), self.fingerprint([path]))


def _spelled_otherwise(root: Path, folder: Path) -> str | None:
    """The folder as the disk spells it, where that differs from what is written in case alone."""
    if not folder.is_relative_to(root):
        return None
    at, differs = root, False
    for part in folder.relative_to(root).parts:
        there = sorted(p.name for p in at.iterdir()) if at.is_dir() else []
        found = part if part in there else None
        found = found or next((n for n in there if n.casefold() == part.casefold()), None)
        if found is None:
            return None
        differs = differs or found != part
        at = at / found
    return at.relative_to(root).as_posix() if differs else None


def _holds_python(at: Path) -> bool:
    if not at.is_dir():
        return at.suffix == ".py"
    if (at / "pyvenv.cfg").is_file():
        return False
    return next(at.rglob("*.py", recurse_symlinks=False), None) is not None


def _text(path: Path) -> str:
    return path.read_bytes().decode("utf-8", "replace")


def _is_of_the_template(path: Path) -> bool:
    """A file as `covenant init` writes it is covenant's."""
    from covenant.scaffold import TEMPLATE

    own = TEMPLATE / "transform" / "macros" / path.name
    return own.is_file() and own.read_bytes() == path.read_bytes().replace(b"\r\n", b"\n")


def _hooks(held: Any) -> Iterator[str]:
    """The SQL of every hook, at any depth."""
    if isinstance(held, Mapping):
        for key, value in held.items():
            if str(key).removeprefix("+") in (*_HOOKS, *_RUN_HOOKS):
                yield from map(str, value if isinstance(value, list) else [value])
            else:
                yield from _hooks(value)
    elif isinstance(held, list):
        for value in held:
            yield from _hooks(value)


def _locks(lock: Any, one: Mapping[str, Any]) -> bool:
    same = any(k in one and lock.get(k) == one[k] for k in ("package", "git", "tarball"))
    return same and lock.get("subdirectory") == one.get("subdirectory")


def _pinned(one: Mapping[str, Any], lock: Mapping[str, Any] | None) -> bool:
    if "package" in one:
        return bool(re.fullmatch(r"\d+\.\d+\.\d+[\w.+-]*", str(one.get("version") or "")))
    held = str((lock or {}).get("revision") or (lock or {}).get("commit_hash") or "")
    return bool(re.fullmatch(r"[0-9a-f]{40}", held))


def _holds_sql(path: Path) -> bool:
    """Whether a text in it is a query that DuckDB reads. A docstring is none."""
    try:
        tree = ast.parse(path.read_bytes())
    except (SyntaxError, ValueError):
        return True  # what can't be read is not known to hold none
    said = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(
                str(getattr(p, "value", "x")) if isinstance(p, ast.Constant) else "x"
                for p in node.values
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        else:
            continue
        if id(node) not in said and _QUERY.match(text) and _parses(text):
            return True
    return False


def _parses(text: str) -> bool:
    try:
        return bool(duckdb.extract_statements(text))
    except duckdb.Error:
        return False


def _codeowners_cover(project: Project) -> bool:
    """Whether the last line of CODEOWNERS that fits the register names someone."""
    from covenant.versions import top

    try:
        root = top(project.root)
    except (OSError, RuntimeError):
        root = project.root
    places = (root / ".github/CODEOWNERS", root / "CODEOWNERS", root / "docs/CODEOWNERS")
    file = next((path for path in places if path.is_file()), None)
    if file is None:
        return False
    own = register_path(project).resolve().relative_to(root).as_posix()
    owned = False
    for line in file.read_text(encoding="utf-8").splitlines():
        parts = line.partition("#")[0].split()
        if parts and parts[0] in ("*", f"/{own}", own, REGISTER):
            owned = len(parts) > 1
    return owned


def _added(project: Project, held: _Register) -> list[str]:
    """Each entry under `older:` that the base branch lacks. A base without the register is the
    day the repository takes this up."""
    from covenant.lint.base import at_base, base_commit
    from covenant.versions import GitError

    if not held.older:
        return []
    path = register_path(project)
    try:
        before = at_base(project.root, base_commit(project.root), path)
        if not before:
            return []
        known = {(e.kind, e.name, e.fingerprint) for e in _register(before, "at the base").older}
    except (GitError, OSError, ValueError) as exc:
        return [f"{REGISTER}: can't tell whether older: has grown since the base branch: {exc}"]
    return [
        f"{REGISTER}: {e.name} ({e.kind}) is new under older:, which only shrinks. Say it in a "
        "contract, or the owner approves it"
        for e in held.older
        if (e.kind, e.name, e.fingerprint) not in known
    ]


def _judged(item: Item, approved: _Approved | None, older: _Entry | None) -> str | None:
    now = f"fingerprint: {item.fingerprint}"
    if approved:
        if approved.fingerprint == item.fingerprint:
            return None
        return (
            f"{item}, or what it calls, changed since {approved.approved_by} approved it on "
            f"{approved.on}. The owner approves it as it is now, in {REGISTER}: {now}"
        )
    if older:
        if older.fingerprint == item.fingerprint:
            return None
        return (
            f"{item}, or what it calls, changed since it was listed under older:. Say it in a "
            f"contract, or the owner approves it in {REGISTER}: {now}"
        )
    return (
        f"{item} is written by hand, and nobody approved it. Say it in a contract, or the owner "
        f"adds under approved: in {REGISTER}: {{kind: {item.kind}, name: {json.dumps(item.name)}, "
        f"{now}, reason: ..., approved_by: ..., on: ...}}"
    )


def _counted(items: list[Item], approved: int, older: int) -> str:
    kinds = Counter(item.kind for item in items)
    listed = ", ".join(f"{kinds[kind]} {kind}" for kind in _KINDS if kinds[kind])
    rest = len(items) - approved - older
    return f"By hand: {listed}; {approved} approved, {older} older, {rest} neither"


def told(project: Project, generated: set[Path]) -> tuple[list[str], str]:
    """What is refused, and a line that counts the code by hand."""
    code = _Code(project, generated)
    items = sorted(code.items(), key=lambda item: (_KINDS.index(item.kind), item.name))
    held = _recorded(project)
    approved = {(e.kind, e.name): e for e in held.approved}
    older = {(e.kind, e.name): e for e in held.older}
    refused = list(code.unresolved)
    counts: Counter[str] = Counter()
    for item in items:
        key = item.kind, item.name
        if why := _judged(item, approved.get(key), older.get(key)):
            refused.append(why)
        else:
            counts["approved" if key in approved else "older"] += 1
    there = {(item.kind, item.name) for item in items}
    refused += [
        f"{REGISTER}: {name} ({kind}) is gone; take its entry out"
        for kind, name in sorted({*approved, *older} - there)
    ]
    refused += [
        f"{REGISTER}: {name} ({kind}) is approved, so take it out of older:"
        for kind, name in sorted(approved.keys() & older.keys())
    ]
    refused += _added(project, held)
    if (held.approved or held.older) and not _codeowners_cover(project):
        refused.append(
            f"{REGISTER}: no line of CODEOWNERS names an owner for it, so anyone may approve. Add "
            f"/{register_path(project).parent.name}/{REGISTER} or {REGISTER} with the owner"
        )
    said = _counted(items, counts["approved"], counts["older"]) if items else ""
    return refused, said


def accept_new(project: Project, generated: set[Path]) -> str:
    """Write what is there as older:, once, for a repository that takes this up."""
    path = register_path(project)
    if path.exists():
        raise ValueError(f"{REGISTER} is there, and older: only shrinks: nothing is added to it")
    code = _Code(project, generated)
    items = sorted(code.items(), key=lambda item: (_KINDS.index(item.kind), item.name))
    listed = [{"kind": i.kind, "name": i.name, "fingerprint": i.fingerprint} for i in items]
    head = (
        "# Code written by hand. covenant wrote older:, which only shrinks (docs/contracts.md).\n"
    )
    path.write_text(head + yaml.safe_dump({"older": listed}, sort_keys=False), encoding="utf-8")
    return f"wrote {len(listed)} entries to {code.name(path)}"
