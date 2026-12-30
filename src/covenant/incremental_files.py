"""What can be told of the model of an incremental table before it runs.

A row that is kept has to be the row that working it out again would give. So its model reads the
input that covenant hands it and nothing else, and covenant alone decides how dbt builds it.

`problems` reads the model's text, that of the macros it names, and the syntax tree of either. What
only dbt knows, such as a ref() whose name a macro works out, `once_run` finds in dbt's own record,
before the build is served. What neither tells, such as a clock inside a function of a package,
`covenant build --rebuild` finds.
"""

import ast
import json
import re
import sys
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from functools import cache
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from covenant.contracts import Tables
from covenant.incremental import BESIDE, PENDING, Incremental, every
from covenant.layers import REF, uncommented_file
from covenant.project import Project, read_yaml
from covenant.python_reads import beside_input, bound, of_the_session
from covenant.sqlread import REF as REF_WORD
from covenant.sqlread import SOURCE, Reader, parsed
from covenant.sqlrowwise import asks_the_day, over_several_keys, relations
from covenant.sqltext import uncommented
from covenant.sqltree import Node

if TYPE_CHECKING:
    from covenant.build.decided import MacrosByHand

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
    r"current_localtime\w*|transaction_timestamp|read_\w+|parquet_scan|glob|sniff_csv|getenv|"
    r"getvariable|current_setting|nextval|currval|txid_current|current_transaction_id|"
    r"current_query\w*|current_connection_id)\s*\(|"
    r"(?P<word>current_date|current_time|current_timestamp|localtime|localtimestamp)\b)",
    re.IGNORECASE,
)
_FILE = re.compile(r"\b(?:from|join)\s+('[^'\n]*')", re.IGNORECASE)
# In dbt's own brackets: on the build before, on the lake, or on this one run.
_IN_JINJA = re.compile(
    r"\b(this|is_incremental|source(?=\s*\()|run_started_at|invocation_id|invocation_args_dict|"
    r"modules|run_query|statement|load_result|get_relation|load_relation|graph|"
    r"selected_resources)\b"
)
_OF_THE_BUILD = re.compile(r"env_var\(\s*['\"](COVENANT_\w+)")
_OF_DBT = ("source", "this", "is_incremental")


def problems(project: Project, tables: Tables) -> list[str]:
    """What the files that people wrote do and an incremental table can't have."""
    from covenant.build.decided import MacrosByHand  # which reads generate.py, as the next does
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
    # Each is read once, and only where a table asks for it.
    reader = cache(lambda: Reader(project.dbt_dir, project.relative))
    macros = cache(lambda: MacrosByHand(project))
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
            told = _sql(path, one, reader(), macros()) if sql else _python(path, one, project)
            found += [f"{project.relative(path)} {what}" for what in told]
    found += [said for one in found_tables for said in _contract(one)]
    return [*found, *_plugins(project, found_tables), *_strangers(project, found_tables, by_hand)]


def _contract(one: Incremental) -> Iterator[str]:
    """What the SQL of a contract asks for beside its row, by a function that the project let it
    call under `sql_functions`: in an expression, or in the macro of a rule that one calls."""
    if one.kind != "latest":
        return
    table = one.table
    asked = [(c.name, c.custom("expression")) for c in table.columns]
    for name, text in [*asked, ("filter", table.custom("filter"))]:
        sql = table.project.rules.expanded(str(text)) if text else ""
        found = [*_other_than_input(sql)]
        found += [f"calls age, which is as old as it is today. {RULE}"] * asks_the_day(
            parsed(f"select {sql or 'null'}")
        )
        yield from (f"{table.relative_path}, {table.id}.{name} {what}" for what in found)


def _plugins(project: Project, tables: Sequence[Incremental]) -> Iterator[str]:
    """The plugins of dbt-duckdb whose code no build hashes. One can give DuckDB functions, which
    SQL then calls like any other."""
    if not any(one.may_call_a_plugin for one in tables):
        return
    path = project.dbt_dir / "profiles.yml"
    for module in dict.fromkeys(_modules(read_yaml(path) if path.is_file() else None)):
        if (why := _not_hashed(module, project)) and not _is_of_dbt_duckdb(module):
            yield (
                f"{project.relative(path)} loads the plugin {module}, {why}, so a change of a "
                "function it gives DuckDB would keep the old rows. Name it under build.packages in "
                "covenant.yaml"
            )


def _modules(said: Any) -> Iterator[str]:
    """The module of each plugin that any target of a profile names."""
    for name, held in said.items() if isinstance(said, dict) else ():
        if name == "plugins" and isinstance(held, list):
            yield from (str(plugin.get("module")) for plugin in held if isinstance(plugin, dict))
        else:
            yield from _modules(held)


def _is_of_dbt_duckdb(module: str) -> bool:
    """Whether it is the short name of a plugin that comes with the adapter."""
    from dbt.adapters.duckdb.plugins import BasePlugin  # which takes its time

    return module in BasePlugin._BUILTIN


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


def _other_model(name: str, one: Incremental) -> str:
    if name == one.source:
        return (
            f"reads {name} itself: read ref('{one.name}{PENDING}'), which holds the rows of it "
            "that have to be worked out"
        )
    return (
        f"reads {name} beside its input. {RULE}: join it in {one.source}, or take incremental out "
        "of the contract"
    )


def _reads(names: Collection[str], one: Incremental) -> Iterator[str]:
    wanted = f"{one.name}{PENDING}"
    yield from (_other_model(name, one) for name in dict.fromkeys(names) if name != wanted)
    if wanted not in names:
        yield f"does not read ref('{wanted}'), which holds the rows that have to be worked out"


def _sql(path: Path, one: Incremental, reader: Reader, macros: "MacrosByHand") -> Iterator[str]:
    text = uncommented_file(path)
    trees = [read.tree for read in reader.model(path)]
    named = [name for tree in trees for name in relations(tree)]
    refs = [name.removeprefix(REF_WORD) for name in named if name.startswith(REF_WORD)]
    yield from _reads([*REF.findall(text), *refs], one)
    yield from _beside(text)
    jinja = " ".join(_JINJA.findall(text))
    for name in dict.fromkeys(_SETTING.findall(_TEXT.sub("''", jinja))):
        yield f"sets {name}, which covenant sets for an incremental table; take it out"
    if why := reader.unread.get(reader.name(path)):
        yield f"can't be read as SQL ({why}), so nothing tells what else it reads. {RULE}"
    for macro in macros.named_in(text):
        inner = uncommented(macro.text)
        others = [_other_model(name, one) for name in REF.findall(inner) if name not in refs]
        for what in [*others, *_beside(inner), *_files(inner)]:
            yield f"names the macro {macro.name} in {macro.path}, which {what}"
    yield from _beside_in_trees(trees, one, (REF_WORD, SOURCE, "this__"))


def _beside_in_trees(
    trees: Iterable[Node], one: Incremental, known: tuple[str, ...]
) -> Iterator[str]:
    """What the syntax tree of a query says, beside the relations that begin with what is known."""
    found: list[str] = []
    for tree in trees:
        others = [name for name in relations(tree) if not name.startswith(known)]
        found += [f"reads {name}. {RULE}" for name in others]
        found += [f"calls age, which is as old as it is today. {RULE}"] * asks_the_day(tree)
        found += over_keys(tree, one)
    yield from dict.fromkeys(found)


def once_run(one: Incremental, node: Mapping[str, Any], build_id: str) -> Iterator[str]:
    """What dbt's own record of a model by hand says that it read: each ref, whoever wrote it, and
    the SQL that DuckDB was given, with what every macro made of it."""
    wanted, uids = f"{one.name}{PENDING}", (node.get("depends_on") or {}).get("nodes") or []
    if one.table.calls_python:
        own = {wanted, *(model for model, _ in one.beside_it)}
        others = {str(uid).rpartition(".")[2] for uid in uids} ^ own
        yield from (
            f"and its contract differ in whether it reads {name}" for name in sorted(others)
        )
    if one.kind != "rows" or one.table.calls_python:
        return
    for uid in uids:
        kind, name = str(uid).partition(".")[0], str(uid).rpartition(".")[2]
        if kind == "source" or name != wanted:
            yield _other_model(name, one)
    if node.get("language") != "sql":
        return
    text = uncommented(str(node.get("compiled_code") or ""))
    tree = parsed(text.strip().rstrip(";"))
    if "error" in tree:
        yield f"left no SQL that can be read ({tree['error']}), so nothing tells what it reads"
        return
    if build_id in text:
        yield f"has the id of the build in its SQL. {RULE}"
    yield from _other_than_input(text)
    yield from _beside_in_trees([tree], one, (f"{one.table.schema}.{wanted}",))


def _beside(text: str) -> Iterator[str]:
    """What the text of a model or a macro asks for that is no part of its input."""
    jinja = " ".join(_JINJA.findall(text))
    for name in dict.fromkeys(_IN_JINJA.findall(_TEXT.sub("''", jinja))):
        yield f"uses {name}. {RULE}"
    for name in dict.fromkeys(_OF_THE_BUILD.findall(jinja)):
        yield f"asks for {name}, which is another one in each build. {RULE}"
    yield from _other_than_input(_JINJA.sub(" ", text))


def _files(sql: str) -> Iterator[str]:
    for name in dict.fromkeys(_FILE.findall(sql)):
        yield f"reads {name}. {RULE}"


def over_keys(tree: Node, one: Incremental) -> Iterator[str]:
    """What a query works out over rows of several keys, of which it is handed only some."""
    for what in dict.fromkeys(over_several_keys(tree, one.own_key)):
        yield (
            f"has {what} over rows of several keys, and reads only those that have to be worked "
            f"out. Do it for each {', '.join(one.own_key)}, or in the model before or after"
        )


def _other_than_input(sql: str) -> Iterator[str]:
    called = (match["call"] or match["word"] for match in _IN_SQL.finditer(_TEXT.sub("''", sql)))
    yield from (f"calls {name}. {RULE}" for name in dict.fromkeys(called))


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
    yield from (f"uses {name}. {RULE}" for name in dict.fromkeys(of_the_session(nodes)))
    yield from _beside_input(nodes, project)
    for call in _calls(nodes, "config"):
        for given in sorted({k.arg for k in call.keywords if k.arg} & SETTINGS):
            yield f"sets {given}, which covenant sets for an incremental table; take it out"
    named = (call.args[-1] for call in _calls(nodes, "ref") if call.args)
    yield from _reads([str(n.value) for n in named if isinstance(n, ast.Constant)], one)


def _beside_input(
    nodes: Sequence[ast.AST], project: Project, module: Sequence[ast.AST] | None = None
) -> Iterator[str]:
    """What Python uses beside the rows it is handed. `nodes` may be a part of one `module` of the
    project's packages, whose relative imports a build hashes."""
    used = dict.fromkeys(beside_input(nodes, module))
    yield from (f"uses {name}. {RULE}" for name in used)
    for text in _texts(nodes):
        yield from _in_a_text(text, bound(module or nodes))
    for name in dict.fromkeys(_imported(nodes)):
        if (module is None or name != ".") and (why := _not_hashed(name, project)):
            yield (
                f"imports {name}, {why}, so a change of it would keep the old rows. Name it "
                "under build.packages in covenant.yaml"
            )


def of_a_function(target: str, tree: ast.Module, project: Project) -> Iterator[str]:
    """What decides a row beside its input where a function gives it (transform.py). `tree` is the
    function's module, which is held to what a model by hand is held to, save for what nobody
    calls: a job may have its own function there."""
    whole = list(ast.walk(tree))
    for part, nodes in _reached(target, tree).items():
        said = "" if part == target else f": {part}"
        for what in dict.fromkeys(_beside_input(nodes, project, whole)):
            yield f"{target}{said} {what}"


def _reached(target: str, tree: ast.Module) -> dict[str, list[ast.AST]]:
    """The function, what its module runs when it is imported, and each function and class there
    that one of these names, however far down."""
    module, _, name = target.partition(":")
    at_once = list(_on_import(tree))
    defined: dict[str, list[ast.AST]] = {}
    for node in at_once:
        if isinstance(node, _DEFINED):
            defined.setdefault(node.name, []).extend(ast.walk(node))
    found, todo = {module: at_once}, {name} | _names(at_once)
    while todo:
        if (name := todo.pop()) in defined and f"{module}:{name}" not in found:
            found[f"{module}:{name}"] = defined[name]
            todo |= _names(defined[name])
        elif name in _ANY_NAME:
            todo |= {other for other in defined if f"{module}:{other}" not in found}
    return found


_DEFINED = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
# What finds a function by a name that is worked out.
_ANY_NAME = frozenset({"globals", "locals", "vars"})


def _on_import(node: ast.AST) -> Iterator[ast.AST]:
    """What Python runs of a module when it is imported: all but the bodies of its functions."""
    yield node
    inside = ast.iter_child_nodes(node)
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        given = [*node.args.defaults, *filter(None, node.args.kw_defaults)]
        inside = iter([*node.decorator_list, *given])
    for each in inside:
        yield from _on_import(each)


def _names(nodes: Iterable[ast.AST]) -> set[str]:
    """Every name that they mention, as one of their own, as a part of something or in an import."""
    found = set()
    for node in nodes:
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.alias):
            found.add(node.name)
    return found


def _texts(nodes: Sequence[ast.AST]) -> Iterator[str]:
    """The texts of a file that may be SQL: all but what says what a function is for."""
    said = {id(node.value) for node in nodes if isinstance(node, ast.Expr)}
    for node in nodes:
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in said:
            yield node.value


def _in_a_text(text: str, own: Collection[str]) -> Iterator[str]:
    """What SQL in Python reads. DuckDB finds a variable of the function's there by its name."""
    if not re.search(r"\bselect\b|^\s*from\b", text, re.IGNORECASE):
        return
    yield from _other_than_input(text)
    tree = parsed(text)
    named = [n for n in relations(tree) if n not in own] if "error" not in tree else []
    yield from (f"reads {name}. {RULE}" for name in dict.fromkeys(named))
    yield from _files(text) if "error" in tree else ()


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


@cache
def _installed() -> Mapping[str, Sequence[str]]:
    """The packages that hold each module here. Asking opens the record of every installed one."""
    return metadata.packages_distributions()


def _not_hashed(module: str, project: Project) -> str | None:
    """Why no build says which code this module is: neither uv.lock nor a hash of covenant's."""
    module = module.partition(".")[0]
    named = {name.partition(".")[0] for name in project.config.build.packages}
    if module in sys.stdlib_module_names or module in named | {"covenant"}:
        return None
    found = _installed().get(module)
    if not found:
        return "which no installed package has"
    for name in found:
        said = metadata.distribution(name).read_text("direct_url.json")
        if said and "dir_info" in json.loads(said):
            return "which is a folder of this machine"
    return None
