"""Rules of a contract that another tool runs (type custom, engine dbt or pytest): covenant does not
run them, but `covenant check` fails when what they name is not there.

`implementation` is a path, a pytest `file::test`, or {file, model, columns, test}: a dbt test in a
model's YAML, on each of the columns or, without any, on the model. dbt's paths start at the dbt
project, pytest's at the repository.
"""

import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from covenant.contracts import Rule, every_table
from covenant.project import Project, read_yaml

ENGINES = ("dbt", "pytest")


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
    """What a model's YAML lacks of the test a rule names."""
    document = read_yaml(path)
    models = (document if isinstance(document, dict) else {}).get("models") or []
    named = {str(m.get("name")): m for m in models if isinstance(m, dict)}
    if (name := asked.get("model")) is None:
        return
    if name not in named:
        yield f"names the model {name}, which {asked['file']} does not describe"
        return
    test, model = asked.get("test"), named[name]
    listed = {str(c.get("name")): c for c in model.get("columns") or []}
    held = {
        f"{name}.{c}": _tests(listed.get(c, {})) | _tests(model, c)
        for c in asked.get("columns") or []
    }
    for where, tests in (held or {name: _tests(model)}).items():
        if test and test not in tests:
            yield f"names a test {test} on {where}, and {asked['file']} has none"


def _missing(project: Project, rule: Rule) -> Iterator[str]:
    engine, given = str(rule.doc.get("engine")), rule.doc.get("implementation")
    asked = given if isinstance(given, Mapping) else {"file": given or ""}
    name, *inside = str(asked.get("file") or "").split("::")
    path = _file(project, engine, name)
    if path is None:
        home = project.relative(project.dbt_dir) if engine == "dbt" else "the repository"
        yield f"names {name}, and {home} has no such file" if name else "names no file"
    elif inside:
        # A class, then a test in it; a case in brackets is one of the test's own.
        for part in (part.partition("[")[0] for part in inside):
            if not re.search(rf"\b(def|class) {re.escape(part)}\b", path.read_text("utf-8")):
                yield f"names {part}, which {name} does not define"
    elif path.suffix in (".yml", ".yaml"):
        yield from _missing_in_yaml(path, asked)


def problems(project: Project) -> list[str]:
    """Each rule of another tool's whose file or test is not there."""
    return [
        f"{table.relative_path}, {table.id}: the rule {rule.name or '(no name)'} {what}. Mend its "
        "implementation, or take the rule out"
        for table in every_table(project)
        for _, rule in table.rules()
        if rule.kind == "custom" and rule.doc.get("engine") in ENGINES
        for what in _missing(project, rule)
    ]
