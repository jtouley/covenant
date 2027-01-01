"""What decides the rows of an incremental table beside its input (carry.py).

Each is named, with a hash, and the build's manifest keeps them: a later build takes the rows over
where every one of them is as it was. So what counts is what this one table can reach, and nothing
else of the project:

    its contract, covenant.yaml, the catalog, the folders under build.pinned, uv.lock, the engines
    and the packages of the adapters;
    dbt_project.yml, profiles.yml and each other file of the dbt project that may set anything for
    any model, the model's own file, and those that covenant writes for it;
    the macros that these call, and those that they call in turn;
    the macros that dbt calls by itself: one with the name of a macro of dbt's own or of the
    adapter's, or with a prefix that adapter.dispatch looks for, and every materialization;
    the dbt variables and the environment variables that any of these ask for. Of a variable that
    holds several values, `var("a")["b"]` asks for that one. The `vars:` of dbt_project.yml or of
    vars.yml count so too, and not as a part of that file, unless some are given for one package
    alone;
    for a Python model, the files of the packages under build.packages that it reaches (imports.py);
    for one in SQL by hand all of them, since a plugin of dbt-duckdb can give DuckDB functions that
    are written there. So too for one that covenant writes where `sql_functions` names any.

This is read from the texts, before dbt has parsed them. dbt's own record would come too late, and
it leaves out a macro that stands in a branch that parsing does not take. A name that stands in a
text counts, whether or not it is called there. Where a name is worked out, each one counts.
"""

import os
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import jinja2

from covenant.build import manifest as build_manifest
from covenant.build.imports import reached
from covenant.generate import is_generated
from covenant.incremental import LOADS, PENDING, Incremental
from covenant.project import Project, dbt_variables, read_as_dbt, read_yaml

# What of the pinned code counts for every table. The commit and what is not committed do not: they
# move with every edit of any file, and those that count are hashed by themselves.
CODE = {
    "package_sha256": "covenant",
    "adapters_sha256": "a package under adapters",
    "uv_lock_sha256": "uv.lock",
}
VARIABLE, ENVIRONMENT = "the dbt variable", "the environment variable"
_USUAL = {
    "model": "models",
    "seed": "seeds",
    "test": "tests",
    "analysis": "analyses",
    "snapshot": "snapshots",
    "macro": "macros",
}
_BLOCKS = {"macro", "materialization", "test", "data_test"}
_WORD = re.compile(r"\w+")
_OWN_MACRO = re.compile(r"\{%-?\s*macro\s+(\w+)")
# dbt puts the name of a contract's incremental strategy in here.
_STRATEGY = re.compile(r"get_incremental_\w+_sql")
_LEXER = jinja2.Environment(autoescape=True)  # it reads the words, and renders nothing


@dataclass(frozen=True)
class _Said:
    """What stands in the Jinja of one text."""

    words: frozenset[str]
    variables: frozenset[tuple[str, ...]] = frozenset()  # a name, and the keys in what it holds
    environment: frozenset[str] = frozenset()
    any_macro: bool = False  # it works out the name of a macro
    any_variable: bool = False


@dataclass(frozen=True)
class _Macro:
    name: str
    path: str
    text: str
    said: _Said
    by_itself: bool  # dbt calls it, whoever names it

    @property
    def label(self) -> str:
        return f"the macro {self.name} in {self.path}" if self.name else self.path

    def is_named(self, words: Iterable[str]) -> bool:
        return not _tails(self.name).isdisjoint(words)


class Deciding:
    """The files of one build, and what of them decides each table."""

    def __init__(self, project: Project, pinned: Mapping[str, Any]) -> None:
        self.project = project
        self.pinned = pinned
        self.folders = _folders(project)
        self.settings = os.path.normpath(Path(project.config.dbt) / "dbt_project.yml")
        self.vars, self.rest = _vars_apart(project)
        self.vars_file = os.path.normpath(Path(project.config.dbt) / "vars.yml")
        self.macros = [
            macro
            for file in pinned["files"]
            if self._holds_macros(file)
            for macro in _in(file, project)
        ]

    def of(self, one: Incremental) -> dict[str, str | None]:
        """Everything that decides the rows of this table beside its input, with what it is now."""
        files = [name for name in self.pinned["files"] if self._sets(one, name)]
        said = [
            _said((self.project.root / name).read_text(encoding="utf-8", errors="replace"))
            for name in files
            if Path(name).suffix in (".sql", ".yml", ".yaml")
        ]
        macros = self._called(said)
        said += [macro.said for macro in macros]
        # Where each variable counts by itself, what these files hold of them counts no second time:
        # vars.yml is searched like dbt_project.yml, and its hash is left out.
        apart = {self.vars_file} if self.vars else set[str]()
        return {
            **{
                name: self.pinned["contracts"].get(name, {}).get("sha256")
                for name in _contracts(one)
            },
            **self.pinned["engines"],
            **{name: _hash(self.pinned["code"][part]) for part, name in CODE.items()},
            **{name: self.pinned["files"][name] for name in files if name not in apart},
            **({self.settings: self.rest} if self.rest else {}),
            **{macro.label: _hash(macro.text) for macro in macros},
            **self._variables(said),
            **self._modules(one),
        }

    def _lies_in(self, kind: str, file: str) -> bool:
        return any(Path(file).is_relative_to(folder) for folder in self.folders[kind])

    def _holds_macros(self, file: str) -> bool:
        if Path(file).suffix != ".sql" or self._lies_in("model", file):
            return False
        generic = self._lies_in("test", file) and "generic" in Path(file).parts
        return generic or self._lies_in("macro", file)

    def _sets(self, one: Incremental, file: str) -> bool:
        """Whether a file that holds no macros can change how a row of this table is worked out,
        and not only what its input holds."""
        path = Path(file)
        # A list of the project's own reaches a row through the input that was looked up in it.
        if path.is_relative_to(self.project.config.seeds.files):
            return False
        if path.suffix == ".md" or self._holds_macros(file):
            return False
        if not any(self._lies_in(kind, file) for kind in _USUAL if kind != "macro"):
            return True
        if self._lies_in("model", file) and path.stem in _own_files(one):
            return True
        # A schema file by hand may set anything of any model; one of covenant's is of its own.
        return path.suffix not in (".sql", ".py", ".csv") and not self._is_ours(file)

    def _is_ours(self, file: str) -> bool:
        path = self.project.root / file
        return path.is_file() and is_generated(path)

    def _called(self, said: Sequence[_Said]) -> list[_Macro]:
        """The macros that these texts name and those that dbt calls, with what they name."""
        return _called(said, self.macros, [macro for macro in self.macros if macro.by_itself])

    def _variables(self, said: Sequence[_Said]) -> dict[str, str | None]:
        staged = self.pinned.get("staged") or {}
        given = {**self.vars, **staged.get("vars", {}), **staged.get("paths", {})}
        asked: set[tuple[str, ...]] = set()
        if any(text.any_variable for text in said):
            asked = {(name,) for name in given}
        asked = {path for path in asked.union(*(t.variables for t in said)) if path[0] in given}
        environment = self.pinned["environment"]
        named = set[str]().union(*(text.environment for text in said)) & environment.keys()
        return {
            **{f"{ENVIRONMENT} {name}": environment[name] for name in sorted(named)},
            **{f"{VARIABLE} {'.'.join(path)}": _hash(_at(given, path)) for path in sorted(asked)},
        }

    def _modules(self, one: Incremental) -> dict[str, str | None]:
        in_python = one.table.is_python
        if not in_python and not one.may_call_a_plugin:
            return {}
        packages = {
            name: build_manifest.package_at(name)
            for name in sorted({n.partition(".")[0] for n in self.project.config.build.packages})
        }
        code: set[Path] = set()
        if in_python:
            (model,) = self.project.models_dir.rglob(f"{one.name}.py")
            code = reached(model, packages)
        return {
            f"{name}/{file}".removesuffix("/."): held
            for name, at in packages.items()
            for file, held in _held(at).items()
            if not in_python or not file.endswith(".py") or at / file in code
        }


def _called(said: Iterable[_Said], macros: list[_Macro], found: list[_Macro]) -> list[_Macro]:
    """`found`, and the macros that these texts and they name, and so on from there."""
    texts = [*said, *(macro.said for macro in found)]
    while not any(text.any_macro for text in texts):
        words = frozenset[str]().union(*(text.words for text in texts))
        more = [m for m in macros if m not in found and m.is_named(words)]
        if not more:
            return found
        found = [*found, *more]
        texts += [macro.said for macro in more]
    return macros


class MacrosByHand:
    """The macros of a project and of its dbt packages, without those that covenant writes."""

    def __init__(self, project: Project) -> None:
        folders = (project.root / folder for folder in _folders(project)["macro"])
        files = [file for folder in folders for file in sorted(folder.rglob("*.sql"))]
        self.macros = [
            macro
            for file in dict.fromkeys(files)
            if not is_generated(file)
            for macro in _in(file.relative_to(project.root).as_posix(), project)
        ]

    def named_in(self, text: str) -> list[_Macro]:
        """Those that the text of a model names, and those that they name in turn."""
        return _called([_said(text)], self.macros, [])


def _own_files(one: Incremental) -> set[str]:
    return {one.name, *(f"{one.name}{part}" for part in (PENDING, LOADS))}


def _contracts(one: Incremental) -> list[str]:
    found = [one.table.relative_path]
    if one.history and one.from_files:
        found.append(one.history.source.relative_path)  # how the files are read
    return found


def _vars_apart(project: Project) -> tuple[dict[str, Any], str | None]:
    """The `vars:` of the dbt project, and a hash of dbt_project.yml without them. Nothing where
    some stand under the name of a package, since then a name alone does not say which value
    counts."""
    said = read_as_dbt(project.dbt_dir / "dbt_project.yml") or {}
    given = dbt_variables(project.dbt_dir, said)
    install = project.dbt_dir / str(said.get("packages-install-path") or "dbt_packages")
    packages = [read_yaml(path) or {} for path in install.glob("*/dbt_project.yml")]
    if not given or {one.get("name") for one in [said, *packages]} & given.keys():
        return {}, None
    return given, _hash({part: value for part, value in said.items() if part != "vars"})


def _at(given: Any, path: Sequence[str]) -> Any:
    for name in path:
        given = given.get(name) if isinstance(given, Mapping) else None
    return given


def _hash(held: Any) -> str | None:
    return None if held is None else build_manifest.hash_of_read(held)


def _held(at: Path) -> dict[str, str]:
    if at.is_dir():
        return build_manifest.tree_files(at)
    return {at.name: build_manifest.sha256_file(at)}


def _folders(project: Project) -> dict[str, list[str]]:
    """The folders of the dbt project, and of the dbt packages in it, by what dbt finds there."""
    root = Path(project.config.dbt)
    given = read_yaml(project.dbt_dir / "dbt_project.yml") or {}
    install = root / str(given.get("packages-install-path") or "dbt_packages")
    packages = sorted((project.root / install).glob("*/dbt_project.yml"))
    asked = [(root, given)]
    asked += [(install / path.parent.name, read_yaml(path) or {}) for path in packages]
    found: dict[str, list[str]] = {kind: [] for kind in _USUAL}
    for at, settings in asked:
        for kind, folder in _USUAL.items():
            named = settings.get(f"{kind}-paths") or [folder]
            folders = [named] if isinstance(named, str) else named
            found[kind] += [os.path.normpath(at / name) for name in folders]
    return found


# ------------------------------------------------------------- the texts


def _in(file: str, project: Project) -> Iterator[_Macro]:
    """The macros of a file, cut as dbt cuts them. What stands between them, dbt does not run."""
    # Loaded here, since they take their time.
    from dbt_common.clients._jinja_blocks import BlockTag
    from dbt_common.clients.jinja import extract_toplevel_blocks
    from dbt_common.exceptions import DbtBaseException

    text = (project.root / file).read_text(encoding="utf-8", errors="replace")
    try:
        blocks = extract_toplevel_blocks(text, allowed_blocks=_BLOCKS, collect_raw_data=False)
    except DbtBaseException:
        yield _Macro("", file, text, _said(text), by_itself=True)  # dbt will say what is wrong
        return
    for block in blocks:
        kind, whole = block.block_type_name, str(block.full_block)
        if isinstance(block, BlockTag) and kind in ("macro", "materialization"):
            by_itself = kind == "materialization" or _dbt_calls(block.block_name)
            yield _Macro(block.block_name, file, whole, _said(whole), by_itself)


def _tails(name: str) -> set[str]:
    """The names that adapter.dispatch may ask for and find this macro: duckdb__f for f."""
    parts = name.split("__")
    return {"__".join(parts[at:]) for at in range(len(parts))}


def _dbt_calls(name: str) -> bool:
    return bool(_STRATEGY.fullmatch(name)) or not _tails(name).isdisjoint(_dbt_own())


@cache
def _dbt_own() -> frozenset[str]:
    """The macros that dbt and the adapter bring, which one of the project may take the place of."""
    found: set[str] = set()
    for package in ("dbt.include.global_project", "dbt.include.duckdb"):
        spec = find_spec(package)
        for at in (spec.submodule_search_locations or ()) if spec else ():
            for path in Path(at).rglob("*.sql"):
                for name in _OWN_MACRO.findall(path.read_text(encoding="utf-8")):
                    found |= _tails(name)
    if not found:
        raise build_manifest.BuildManifestError("the macros of dbt could not be found; run uv sync")
    return frozenset(found)


def _said(text: str) -> _Said:
    environment = frozenset(build_manifest.DBT_ENV_VAR.findall(text)) - build_manifest.OWN_ENV
    try:
        tokens = [
            (kind, value)
            for _, kind, value in _LEXER.lex(text)
            if kind in ("name", "string", "operator", "variable_end", "block_end")
        ]
    except jinja2.TemplateSyntaxError:
        return _Said(frozenset(_WORD.findall(text)), frozenset(), environment, True, True)
    words: set[str] = set()
    variables: set[tuple[str, ...]] = set()
    any_macro = any_variable = False
    for at, (kind, value) in enumerate(tokens):
        if kind == "string":
            words.update(_WORD.findall(value))
        elif kind == "name":
            words.add(value)
            after = tokens[at + 1 :]
            if value == "var":
                named = _variable(after)
                variables.update([named] if named else [])
                any_variable |= named is None
            any_macro |= value == "dispatch" and _literal(after, "(") is None
            any_macro |= value == "context" and _literal(after, "[") is None
    return _Said(frozenset(words), frozenset(variables), environment, any_macro, any_variable)


def _variable(after: Sequence[tuple[str, str]]) -> tuple[str, ...] | None:
    """The variable in var("name"), with the keys behind it, as in var("name")["key"]."""
    path = _literal(after, "(")
    if path is None or after[2][1] != ")":
        return path
    keys = [value for _, value in after[3:]]
    for at in range(0, len(keys) - 2, 3):
        if (keys[at], after[4 + at][0], keys[at + 2]) != ("[", "string", "]"):
            break
        path = (*path, keys[at + 1][1:-1])
    return path


def _literal(after: Sequence[tuple[str, str]], opens: str) -> tuple[str, ...] | None:
    """The name that stands in ("name", ...) or ["name"], or none if it is worked out."""
    given = [value for _, value in after[:4]]
    if given[:1] != [opens] or len(after) < 3 or after[1][0] != "string":
        return None
    if given[2] not in ((",", ")") if opens == "(" else ("]",)):
        return None
    if opens == "[" and given[3:] == ["["] and _literal(after[3:], "[") is None:
        return None
    return (str(after[1][1])[1:-1],)
