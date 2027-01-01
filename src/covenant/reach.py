"""Which tables a private source reaches, so no value of theirs is shown (quality.hides_values).

A table is public only where every table that it is made from can be told, down to the raw ones and
the seeds, and none of them reads a source that the catalog says is `access: private`. Where that
cannot be told, it is not public:

- a raw table that names no source of the catalog, or whose files a macro of the project's reads;
- a table made from what was served before (served.py): those rows are of another build, and what
  that one read is not what the contracts say now;
- hand-written SQL that holds jinja beside `ref()`, `source('raw', ...)` and a plain `config()`,
  that names a table in another way, or reads through a function of DuckDB's that gives rows;
- a `ref()` that can't be traced to a model of this project for certain;
- every table, where something of the dbt project can write into a table that it is not the model
  of: a hook, a macro in the place of one of dbt's, `run_query`, a plugin, an attached database, a
  model in Python that is written by hand, or a model that is given another name or place.

Rows that a `transform` is given are those its contract names. What the project's own function
reads beside them is not seen here, as its own Python is trusted.
"""

import re
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from typing import Any

import yaml

from covenant.build.unchanged import _own_functions, _taken_apart
from covenant.contracts import Table, Tables
from covenant.generate import is_generated
from covenant.history import NEW_LOADS
from covenant.incremental import CHANGES, LOADS, PENDING
from covenant.lake.sources import load_catalog
from covenant.layers import REF, reads
from covenant.project import Project, read_yaml
from covenant.sqlread import parsed
from covenant.staging import EVERY_LOAD

# Of the SQL that covenant writes: the raw sources it names.
_RAW = re.compile(r"\bsource\(\s*'raw'\s*,\s*'(\w+)'\s*\)")
# What covenant adds to a model's name for a table of its own beside it.
_BESIDE = re.compile(f"({'|'.join((PENDING, LOADS, CHANGES, NEW_LOADS, EVERY_LOAD))})$")

_JINJA_NOTE = re.compile(r"\{#.*?#\}", re.DOTALL)
_TAG = re.compile(r"\{\{-?\s*(.*?)\s*-?\}\}", re.DOTALL)
_ONE_REF = re.compile(r"ref\(\s*(['\"])(\w+)\1\s*\)")
_ONE_SOURCE = re.compile(r"source\(\s*(['\"])raw\1\s*,\s*(['\"])(\w+)\2\s*\)")
_TEXT = r"(?:'[^']*'|\"[^\"]*\"|true|false|\d+)"
_SETTING = rf"(?:materialized|tags|schema)\s*=\s*(?:{_TEXT}|\[[^\]()\[{{}}]*\])"
_CONFIG = re.compile(rf"config\(\s*(?:{_SETTING}\s*,?\s*)*\)")
# Functions that give rows and read nothing beside their arguments.
_ROWS_OF_ARGUMENTS = frozenset({"unnest", "range", "generate_series"})
_MARKER = "covenant_reads__"

# What lets the dbt project write into a table from elsewhere than its model.
_WRITES = re.compile(
    r"\b(?:run_query|statement)\s*\(|\badapter\.(?:execute|add_query)\b|(?:pre|post)[-_]hook\b|"
    r"\bsql_header\b|\bexternal_location\b|\{%-?\s*materialization\b|"
    r"\{%-?\s*macro\s+(?:ref|source|config|generate_\w+_name|(?:default|duckdb)__\w+)\s*\(|"
    r"\bconfig\s*\((?:(?!\}\}|%\}).)*?\b(?:alias|(?:target_)?database)\b",
    re.DOTALL,
)
# The hooks at a run's start and end that write into no table of the project's.
_HARMLESS = re.compile(
    r"\s*(?:\{\{\s*covenant_\w+\(\)\s*\}\}|create\s+schema\s+if\s+not\s+exists\s+\w+)\s*;?\s*",
    re.IGNORECASE,
)
# The one plugin that the profile of a project may name.
_PLUGIN = "covenant.dbt_plugin"
# A schema that a model's own config() names.
_SCHEMA = re.compile(r"\b(?:target_)?schema\b['\"]?\s*[=:]\s*([^,)}\n]*)")
# The schema of the raw tables that `source('raw', ...)` reads (generate.py).
_RAW_SCHEMA = "raw"
# What of the dbt project's YAML gives a model another name or place than its file's. A schema does
# where it may be that of the raw tables.
_PLACED = frozenset({"alias", "database", "target_database", "versions"})
_SCHEMAS = frozenset({"schema", "target_schema"})
_SECTIONS = ("models", "seeds", "snapshots")
# The one macro for names that covenant gives a project: a schema is the one that is said.
_NAMING = Path(__file__).parent / "template/transform/macros/generate_schema_name.sql"
_PATHS = ("model-paths", "macro-paths", "test-paths", "seed-paths", "snapshot-paths")
_DEFAULTS = ("models", "macros", "tests", "seeds", "snapshots")

# A table by its model's name, or None for what cannot be told.
Above = list[str] | None
# What may stand for a model: SQL, Python, or a list of dbt's own.
_KINDS = (".sql", ".py", ".csv")


def hiding(tables: Tables) -> Callable[..., bool]:
    """`hides(*models)`: whether a private source reaches one of these models, or none can tell.
    Without a name, whether one reaches any table at all: for what cannot be said of one table."""
    if not tables:
        return lambda *models: False
    project = next(iter(tables.values())).project
    private, public = _sources(project)
    if not private:
        return lambda *models: False
    if _rewired(project):
        return lambda *models: True
    graph = _Graph(project, tables, private, public)

    def hides(*models: str) -> bool:
        asked = models or tuple(graph.models)
        return any(graph.reached(model) for model in asked)

    return hides


def _names(table: Table) -> str:
    return str(table.custom("catalogSource"))


def _sources(project: Project) -> tuple[set[str], set[str]]:
    """The catalog's private sources and its public ones."""
    if project.config.catalog is None:
        return set(), set()
    catalog = load_catalog(project)
    private = {name for name, source in catalog.items() if source.access == "private"}
    return private, set(catalog) - private


class _Graph:
    """What each model is made from, as far as it can be told."""

    def __init__(
        self, project: Project, tables: Tables, private: set[str], public: set[str]
    ) -> None:
        self.project, self.private, self.public = project, private, public
        self.models = {t.model_name: t for t in tables.values()}
        self.ids = tables
        self.above = cache(self._above)

    def ref(self, named: str) -> str:
        """The model that `ref()` finds: a contract's model or a model's file, or one of
        covenant's tables beside a model. A contract's id is none of these."""
        if named in self.models:
            return named
        beside = _BESIDE.sub("", named)
        own = all(map(is_generated, _files(self.project, named, _KINDS)))  # or it has no file
        return beside if beside in self.models and own else named

    def said(self, named: str) -> str:
        """The model that a contract names, by its model's name or by its id."""
        if named not in self.models and (found := self.ids.get(named)) is not None:
            return found.model_name
        return self.ref(named)

    def source(self, named: str) -> str | None:
        """The model behind `source('raw', ...)`, which goes by a raw contract's id."""
        for one in (named, _BESIDE.sub("", named)):
            if (found := self.ids.get(one)) is not None and found.is_raw:
                return found.model_name
            if one != named and one in self.models:
                return one
        return None

    def reached(self, model: str) -> bool:
        """Whether a private source, or something unknown, stands anywhere above."""
        todo, seen = [self.ref(model)], set[str]()
        while todo:
            if (one := todo.pop()) in seen:
                continue
            seen.add(one)
            if (above := self.above(one)) is None:
                return True
            todo += above
        return False

    def _above(self, model: str) -> Above:
        """The models that a model is made from."""
        if (table := self.models.get(model)) is None:
            return self._without_a_contract(model)
        if table.is_seed:
            return []
        if table.is_earlier or _names(table) in self.private:
            return None
        if table.is_raw:
            return self._raw(table)
        try:
            named = [self.said(name) for name in reads(table)]
        except (ValueError, KeyError, TypeError):
            return None
        written = self._by_hand(table) if table.hand_written else self._generated(table)
        return None if written is None else named + written

    def _raw(self, table: Table) -> Above:
        own_macro = self.project.config.raw.macro and not table.reads_text
        return [] if _names(table) in self.public and not own_macro else None

    def _generated(self, table: Table) -> Above:
        """What the SQL that covenant wrote names, beside what the contract says."""
        refs, sources = list[str](), list[str]()
        for path in _files(self.project, table.model_name):
            text = path.read_text(encoding="utf-8")
            refs += REF.findall(text)
            sources += _RAW.findall(text)
        found = self._resolved(refs, sources)
        return None if found is None else [one for one in found if one != table.model_name]

    def _resolved(self, refs: list[str], sources: list[str]) -> Above:
        """The models behind the names of a file, or None where a source is none."""
        found = [self.source(name) for name in sources]
        if None in found:
            return None
        return [*map(self.ref, refs), *filter(None, found)]

    def _by_hand(self, table: Table) -> Above:
        return None if table.is_python else self._file(table.model_name)

    def _without_a_contract(self, model: str) -> Above:
        """A model by hand, or a list of dbt's own in a CSV."""
        paths = _files(self.project, model, _KINDS)
        if len(paths) == 1 and paths[0].suffix == ".csv":
            return []
        return self._file(model)

    def _file(self, model: str) -> Above:
        paths = _files(self.project, model, _KINDS)
        if len(paths) != 1 or paths[0].suffix != ".sql":
            return None
        found = _read_by(paths[0].read_text(encoding="utf-8"))
        return None if found is None else self._resolved(*found)


def _files(project: Project, model: str, suffixes: tuple[str, ...] = (".sql", ".py")) -> list[Path]:
    """The files of a model, by its name in the same letters."""
    return [
        path
        for suffix in suffixes
        for folder in ("models", "seeds")
        for path in sorted((project.dbt_dir / folder).rglob(f"*{suffix}"))
        if path.stem == model
    ]


def _read_by(text: str) -> tuple[list[str], list[str]] | None:
    """The names in `ref()` and in `source()` of a file of hand-written SQL, or None where what it
    reads can't be told."""
    text = _JINJA_NOTE.sub(" ", text)
    refs: list[str] = []
    sources: list[str] = []
    unknown: list[str] = []

    def put(match: re.Match[str]) -> str:
        said = match[1]
        for pattern, names in ((_ONE_REF, refs), (_ONE_SOURCE, sources)):
            if found := pattern.fullmatch(said):
                names.append(found[found.lastindex or 0])
                return f'"{_MARKER}{len(refs) + len(sources) - 1}"'
        if not _CONFIG.fullmatch(said):
            unknown.append(said)
        return " "

    sql = _TAG.sub(put, text).strip().rstrip(";")
    if unknown or "{%" in sql or "{{" in sql or not _reads_only(sql, len(refs) + len(sources)):
        return None
    return refs, sources


def _reads_only(sql: str, marked: int) -> bool:
    """Whether every table that the query reads is one that a ref() or source() wrote."""
    taken = _taken_apart(sql)
    if taken is None:
        return False
    tables, calls = taken
    written = {("", "", f"{_MARKER}{at}") for at in range(marked)}
    if tables - written or calls - _own_functions():  # a macro may read any table
        return False
    try:
        tree = parsed(sql)
    except RecursionError:
        return False
    # "error": more than one statement, whose parts would not be looked at
    return "error" not in tree and all(map(_reads_nothing, _dicts(tree)))


def _reads_nothing(node: dict[str, Any]) -> bool:
    # A recursive part may hide a table of its own name from the names that `_taken_apart` gives.
    if node.get("type") in ("SHOW_REF", "RECURSIVE_CTE_NODE"):
        return False
    if node.get("type") != "TABLE_FUNCTION":
        return True
    return str(node["function"].get("function_name")).lower() in _ROWS_OF_ARGUMENTS


def _dicts(tree: Any) -> Iterator[dict[str, Any]]:
    if isinstance(tree, dict):
        yield tree
    for one in tree.values() if isinstance(tree, dict) else tree if isinstance(tree, list) else ():
        yield from _dicts(one)


# ------------------------------------------------------ what writes from elsewhere


def _rewired(project: Project) -> bool:
    """Whether something in the dbt project can write into a table that it is not the model of, so
    that no table's contract says all that is in it. What can't be read may."""
    root = project.dbt_dir
    if any((root / name).is_file() for name in ("packages.yml", "dependencies.yml")):
        return True
    if _profile_reads_elsewhere(root / "profiles.yml"):
        return True
    try:
        settings = root / "dbt_project.yml"
        said = (read_yaml(settings) if settings.is_file() else None) or {}
        hooks = [said.get(at) or [] for at in ("on-run-start", "on-run-end")]
        each = [h for one in hooks for h in ([one] if isinstance(one, str) else one)]
        if any(not _HARMLESS.fullmatch(str(hook)) for hook in each):
            return True
        return any(_writes(path) for path in _own(root, said))
    except (ValueError, TypeError, AttributeError, yaml.YAMLError):
        return True


def _writes(path: Path) -> bool:
    """Whether a file of the project's own may write elsewhere than into its own model."""
    if path.suffix == ".py":
        return True
    text = path.read_text("utf-8", "replace")
    if _code(text) == _code(_NAMING.read_text(encoding="utf-8")):
        return False
    if _WRITES.search(text):
        return True
    if path.suffix != ".sql":
        return _places(yaml.safe_load(text))
    return "config" in text and not all(map(_elsewhere, _SCHEMA.findall(text)))


def _code(text: str) -> list[str]:
    return _JINJA_NOTE.sub(" ", text).split()


def _elsewhere(schema: object) -> bool:
    """Whether a schema is said by its name, which is not that of the raw tables."""
    said = str(schema).strip().strip("'\"")
    return re.fullmatch(r"\w+", said) is not None and said.lower() != _RAW_SCHEMA


def _places(said: Any) -> bool:
    """Whether YAML of the dbt project gives a model another name or place than its file's."""
    held = said if isinstance(said, dict) else {}
    return any(
        _moves(str(key).removeprefix("+"), value)
        for section in _SECTIONS
        for one in _dicts(held.get(section))
        for key, value in one.items()
    )


def _moves(key: str, value: object) -> bool:
    return key in _PLACED or (key in _SCHEMAS and not _elsewhere(value))


def _profile_reads_elsewhere(profiles: Path) -> bool:
    """A plugin that is not covenant's may give DuckDB a function that reads anything."""
    if not profiles.is_file():
        return False
    try:
        said = yaml.safe_load(profiles.read_text(encoding="utf-8"))
    except (yaml.YAMLError, ValueError):
        return True
    return any(_from_outside(str(key), value) for one in _dicts(said) for key, value in one.items())


def _from_outside(key: str, value: Any) -> bool:
    if key == "plugins":
        if not isinstance(value, list):
            return value is not None
        return any(not isinstance(one, dict) or one.get("module") != _PLUGIN for one in value)
    return key in ("module_paths", "attach", "module") and bool(value) and value != _PLUGIN


def _own(root: Path, said: dict[str, Any]) -> Iterator[Path]:
    """The files of the dbt project that a person wrote."""
    yield from (path for path in [root / "dbt_project.yml"] if path.is_file())
    folders = {*_DEFAULTS, *(name for at in _PATHS for name in said.get(at) or [])}
    for folder in sorted(folders):
        for path in sorted((root / folder).rglob("*")):
            if path.suffix in (".sql", ".py", ".yml", ".yaml") and not is_generated(path):
                yield path
