"""Rules of a contract that another tool runs (type custom, engine dbt or pytest): covenant does not
run them, but `covenant check` fails when what they name is not there.

`implementation` is a path, a pytest `file::test`, or {file, model, columns, test}: a dbt test in a
model's YAML, on each of the columns or, without any, on the model. A dbt test in SQL is a file of
its own, so its path says it all. dbt's paths start at the dbt project, pytest's at the repository.
"""

import ast
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from covenant.contracts import Rule, every_table
from covenant.project import Project, read_yaml

ENGINES = ("dbt", "pytest")
PARTS = ("file", "model", "columns", "test")
YAML = (".yml", ".yaml")


def _file(project: Project, engine: str, name: str) -> Path | None:
    root = project.dbt_dir if engine == "dbt" else project.root
    path = root / name
    return path if name and path.is_file() else None


def _listed(holder: Mapping[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each dbt test a model or a column lists: its kind, and what it is given."""
    for test in [*(holder.get("data_tests") or []), *(holder.get("tests") or [])]:
        named = test if isinstance(test, dict) else {test: None}
        kind = named.get("test_name", next(iter(named)))
        given = named if "test_name" in named else named[kind]
        yield str(kind), given if isinstance(given, dict) else {}


def _tests(holder: Mapping[str, Any], column: str | None = None) -> set[str]:
    """Those tests, by their kind and by the name they are given. With `column`, the ones of a model
    that say they judge it, as covenant's own do (config.meta.column) or by an argument, columns."""
    found: set[str] = set()
    for kind, given in _listed(holder):
        meta = (given.get("config") or {}).get("meta") or {}
        judged = [meta.get("column"), *((given.get("arguments") or given).get("columns") or [])]
        if column is None or column in judged:
            found |= {kind, str(given.get("name"))}
    return found


def _missing_in_yaml(path: Path, asked: Mapping[str, Any]) -> Iterator[str]:
    """What a model's YAML lacks of the model, the columns or the test that a rule names."""
    document = read_yaml(path)
    models = (document if isinstance(document, dict) else {}).get("models") or []
    named = {str(m.get("name")): m for m in models if isinstance(m, dict)}
    name = asked["model"]
    if name not in named:
        yield f"names the model {name}, which {asked['file']} does not describe"
        return
    test, model, columns = asked.get("test"), named[name], asked.get("columns") or []
    listed = {str(c.get("name")): c for c in model.get("columns") or []}
    if test is None:
        for column in (c for c in columns if c not in listed):
            yield f"names the column {name}.{column}, which {asked['file']} does not describe"
        return
    held = {f"{name}.{c}": _tests(listed.get(c, {})) | _tests(model, c) for c in columns}
    for where, tests in (held or {name: _tests(model)}).items():
        if test not in tests:
            yield f"names a test {test} on {where}, and {asked['file']} has none"


def _defined(tree: ast.AST) -> dict[str, ast.AST]:
    """The functions and classes of a module or a class, those under an `if` too, and not what
    stands inside one of them."""
    found: dict[str, ast.AST] = {}
    pending = [*ast.iter_child_nodes(tree)]
    while pending:
        node = pending.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            found[node.name] = node
        else:
            pending += ast.iter_child_nodes(node)
    return found


def _missing_in_python(path: Path, name: str, inside: list[str]) -> Iterator[str]:
    """What a file lacks of file::Class::test, each looked for in the one before."""
    try:
        module = _defined(ast.parse(path.read_bytes()))
    except (SyntaxError, ValueError):
        yield f"names {name}, which is no Python"
        return
    here, where = module, name
    for part in inside:
        # A case in brackets is one of the test's own.
        part = part.partition("[")[0]
        if part not in here:
            yield f"names {part}, which {where} does not define"
            return
        here, where = _with_inherited(here[part], module), f"{part} in {name}"


def _with_inherited(node: ast.AST, module: Mapping[str, ast.AST]) -> dict[str, ast.AST]:
    """What a class defines, and what it has of the classes of its own file."""
    if not isinstance(node, ast.ClassDef):
        return {}
    found: dict[str, ast.AST] = {}
    others = {name: held for name, held in module.items() if held is not node}
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id in others:
            found |= _with_inherited(others[base.id], others)
    return found | _defined(node)


def _incomplete(engine: str, asked: Mapping[str, Any], path: Path, inside: list[str]) -> str | None:
    """Why the parts that a rule gives say of no test which one is meant."""
    told = [part for part in PARTS[1:] if asked.get(part)]
    if unknown := sorted(set(asked) - {*PARTS}):
        return f"gives {', '.join(unknown)}: an implementation has {', '.join(PARTS)}"
    if inside and engine != "pytest":
        return f"names {'::'.join(inside)} in {path.name}, and only pytest's tests are named so"
    if told and engine == "pytest":
        return f"gives {', '.join(told)}, which only dbt has; name file::test"
    if told and path.suffix not in YAML:
        return f"gives {', '.join(told)} with {path.name}, which is one test; name the file alone"
    if told and "model" not in told:
        return f"gives {', '.join(told)} and no model, so nothing says whose; add model"
    return None


def _missing(project: Project, engine: str, rule: Rule) -> Iterator[str]:
    given = rule.doc.get("implementation")
    asked = given if isinstance(given, Mapping) else {"file": given or ""}
    name, *inside = str(asked.get("file") or "").split("::")
    path = _file(project, engine, name)
    if path is None:
        home = project.relative(project.dbt_dir) if engine == "dbt" else "the repository"
        yield f"names {name}, and {home} has no such file" if name else "names no file"
    elif wrong := _incomplete(engine, asked, path, inside):
        yield wrong
    elif inside:
        yield from _missing_in_python(path, name, inside)
    elif asked.get("model"):
        yield from _missing_in_yaml(path, asked)


def problems(project: Project) -> list[str]:
    """Each rule of another tool's whose file or test is not there."""
    return [
        f"{table.relative_path}, {table.id}: the rule {rule.name or '(no name)'} {what}. Mend its "
        "implementation, or take the rule out"
        for table in every_table(project)
        for _, rule in table.rules()
        if rule.kind == "custom" and (engine := str(rule.doc.get("engine")).lower()) in ENGINES
        for what in _missing(project, engine, rule)
    ]
