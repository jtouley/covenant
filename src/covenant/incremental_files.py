"""What can be told of the model of an incremental table before it runs.

A row that is kept has to be the row that working it out again would give. So its model reads the
input that covenant hands it and nothing else, and covenant alone decides how dbt builds it. What a
text does not tell, such as a clock inside a function, `covenant build --rebuild` finds.
"""

import ast
import json
import re
import sys
from collections.abc import Iterator, Sequence
from functools import cache
from importlib import metadata
from pathlib import Path

from covenant.contracts import Tables
from covenant.incremental import BESIDE, PENDING, Incremental, every
from covenant.layers import REF, uncommented_file
from covenant.project import Project
from covenant.sqlread import Reader
from covenant.sqlrowwise import over_several_keys
from covenant.sqltree import Node

RULE = "A row is kept while its input is as it was, so nothing else may decide it"
# What says how dbt builds a table. The generated schema file does.
SETTINGS = frozenset(
    "materialized unique_key incremental_strategy on_schema_change full_refresh pre_hook "
    "post_hook schema alias database enabled".split()
)
_SETTING = re.compile(rf"\b({'|'.join(sorted(SETTINGS))})\s*=")
_JINJA = re.compile(r"\{[{%](.*?)[%}]\}", re.DOTALL)
_TEXT = re.compile(r"'(?:[^']|'')*'|\"[^\"\n]*\"")
# The row would depend on the moment, on chance or on a file.
_IN_SQL = re.compile(
    r"\b(?:(?P<call>now|today|random|setseed|uuid|uuidv4|uuidv7|gen_random_uuid|get_current_\w+|"
    r"current_localtime\w*|transaction_timestamp|read_\w+|parquet_scan|glob)\s*\(|"
    r"(?P<word>current_date|current_time|current_timestamp|localtime|localtimestamp)\b)",
    re.IGNORECASE,
)
# In dbt's own brackets: on the build before, on the lake, or on this one run.
_IN_JINJA = re.compile(
    r"\b(this|is_incremental|source|run_started_at|invocation_id|modules|run_query|statement)\b"
)
_OF_THE_BUILD = re.compile(r"env_var\(\s*['\"](COVENANT_\w+)")
_OF_DBT = ("source", "this", "is_incremental")


def problems(project: Project, tables: Tables) -> list[str]:
    """What the files that people wrote do and an incremental table can't have."""
    from covenant.generate import is_generated

    found_tables = every(tables)
    if not found_tables:
        return []
    by_hand = {
        path.stem: path
        for path in sorted(project.models_dir.rglob("*"))
        if path.suffix in (".sql", ".py") and not is_generated(path)
    }
    seeds = {path.stem for path in (project.dbt_dir / "seeds").rglob("*.csv")}
    known = {t.model_name for t in tables.values()} | by_hand.keys() | seeds
    taken = by_hand.keys() | {name for t in tables.values() for name in (t.id, t.model_name)}
    reader = cache(lambda: Reader(project.dbt_dir, project.relative))
    found = []
    for one in found_tables:
        found += [
            f"{name}: covenant gives that name to a table beside {one.name}; rename yours"
            for name in sorted(taken & {f"{one.name}{part}" for part in BESIDE})
        ]
        if one.source not in known:
            found.append(
                f"{one.table.relative_path}, {one.table.id}: incremental: no model is named "
                f"{one.source}"
            )
        if one.kind == "rows" and one.name in by_hand:
            path = by_hand[one.name]
            sql = path.suffix == ".sql"
            told = _sql(path, one, reader()) if sql else _python(path, one, project)
            found += [f"{project.relative(path)} {what}" for what in told]
    return found + _strangers(project, found_tables, by_hand)


def _strangers(
    project: Project, tables: Sequence[Incremental], by_hand: dict[str, Path]
) -> list[str]:
    """The other models that read what one build alone holds."""
    pending = {f"{one.name}{PENDING}": one.name for one in tables}
    return [
        f"{project.relative(path)} reads {name}, which holds only what this build had to work out "
        f"for {pending[name]}. Read {pending[name]}"
        for model, path in by_hand.items()
        for name in dict.fromkeys(REF.findall(uncommented_file(path)))
        if name in pending and pending[name] != model
    ]


def _reads(names: Sequence[str], one: Incremental) -> Iterator[str]:
    wanted = f"{one.name}{PENDING}"
    for name in dict.fromkeys(names):
        if name == one.source:
            yield (
                f"reads {name} itself: read ref('{wanted}'), which holds the rows of it that have "
                "to be worked out"
            )
        elif name != wanted:
            yield (
                f"reads {name} beside its input. {RULE}: join it in {one.source}, or take "
                "incremental out of the contract"
            )
    if wanted not in names:
        yield f"does not read ref('{wanted}'), which holds the rows that have to be worked out"


def _sql(path: Path, one: Incremental, reader: Reader) -> Iterator[str]:
    text = uncommented_file(path)
    yield from _reads(REF.findall(text), one)
    jinja = " ".join(_JINJA.findall(text))
    for name in dict.fromkeys(_IN_JINJA.findall(_TEXT.sub("''", jinja))):
        yield f"uses {name}. {RULE}"
    for name in dict.fromkeys(_OF_THE_BUILD.findall(jinja)):
        yield f"asks for {name}, which is another one in each build. {RULE}"
    for name in dict.fromkeys(_SETTING.findall(_TEXT.sub("''", jinja))):
        yield f"sets {name}, which covenant sets for an incremental table; take it out"
    yield from _other_than_input(_JINJA.sub(" ", text))
    said = [each for read in reader.model(path) for each in over_keys(read.tree, one)]
    yield from dict.fromkeys(said)


def over_keys(tree: Node, one: Incremental) -> Iterator[str]:
    """What a query works out over rows of several keys, of which it is handed only some."""
    for what in dict.fromkeys(over_several_keys(tree, one.own_key)):
        yield (
            f"has {what} over rows of several keys, and reads only those that have to be worked "
            f"out. Do it for each {', '.join(one.own_key)}, or in the model before or after"
        )


def _other_than_input(sql: str) -> Iterator[str]:
    for match in _IN_SQL.finditer(_TEXT.sub("''", sql)):
        yield f"calls {match['call'] or match['word']}. {RULE}"


def _python(path: Path, one: Incremental, project: Project) -> Iterator[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError as exc:
        yield f"is no Python: {exc}"
        return
    nodes = list(ast.walk(tree))
    for node in nodes:
        if isinstance(node, ast.Attribute) and _is_dbt(node.value) and node.attr in _OF_DBT:
            yield f"uses dbt.{node.attr}. {RULE}"
        if isinstance(node, ast.Constant) and re.search(r"\bselect\b", str(node.value), re.I):
            yield from _other_than_input(str(node.value))
    for call in _calls(nodes, "config"):
        for given in sorted({k.arg for k in call.keywords if k.arg} & SETTINGS):
            yield f"sets {given}, which covenant sets for an incremental table; take it out"
    named = (call.args[-1] for call in _calls(nodes, "ref") if call.args)
    yield from _reads([str(n.value) for n in named if isinstance(n, ast.Constant)], one)
    for module in dict.fromkeys(_imported(nodes)):
        if why := _not_hashed(module, project):
            yield (
                f"imports {module}, {why}, so a change of it would keep the old rows. Name it "
                "under build.packages in covenant.yaml"
            )


def _calls(nodes: Sequence[ast.AST], name: str) -> Iterator[ast.Call]:
    """The calls of one of dbt's own methods."""
    for node in nodes:
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == name and _is_dbt(node.func.value):
            yield node


def _is_dbt(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id == "dbt"


def _imported(nodes: Sequence[ast.AST]) -> Iterator[str]:
    for node in nodes:
        if isinstance(node, ast.Import):
            yield from (name.name.partition(".")[0] for name in node.names)
        elif isinstance(node, ast.ImportFrom):
            yield (node.module or "").partition(".")[0] if not node.level else "."


def _not_hashed(module: str, project: Project) -> str | None:
    """Why no build says which code this module is: neither uv.lock nor a hash of covenant's."""
    named = {name.partition(".")[0] for name in project.config.build.packages}
    if module in sys.stdlib_module_names or module in named | {"covenant"}:
        return None
    found = metadata.packages_distributions().get(module)
    if not found:
        return "which no installed package has"
    for name in found:
        said = metadata.distribution(name).read_text("direct_url.json")
        if said and "dir_info" in json.loads(said):
            return "which is a folder of this machine"
    return None
