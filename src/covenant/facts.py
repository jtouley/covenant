"""What the contracts say, as one JSON file, for code that runs without covenant (`facts:` in
covenant.yaml): a small image, a page's build, a diagram.

`covenant generate` writes it and `--check` compares it, so it is never behind the contracts. It
lists every table of every contract, those that exclude_tables names and exports too, each with the
customProperties that are the project's own (`custom_properties:`), such as a unit. `version` is
the file's own shape: it goes up when a field is taken out or means something else, and not when
one is added. `only_warns` names the promises, of a table or a column, that a build may break and
still be served: a column with `required` there is one to expect empty values in.
"""

import json
from typing import Any

from covenant.contracts import Column, ContractError, Table, every_table
from covenant.project import Project

VERSION = 1


def _custom(held: Column | Table, project: Project) -> dict[str, Any]:
    own = project.config.custom_properties
    return {name: value for name, value in held.customs.items() if name in own}


def _only_warns(held: Column | Table) -> list[str]:
    return sorted(held.custom("promises") or {})


def _column(column: Column, project: Project) -> dict[str, Any]:
    return {
        "name": column.name,
        "type": column.kind,
        "description": column.description,
        "required": column.required,
        "unique": column.unique,
        "references": list(column.parents),
        "enum": column.doc.get("enum") or [],
        "classification": column.doc.get("classification"),
        "only_warns": _only_warns(column),
        "custom": _custom(column, project),
    }


def _table(table: Table) -> dict[str, Any]:
    return {
        "name": table.id,
        "model": None if table.is_export else table.model_name,
        "export_of": table.custom("exportOf"),
        "layer": None if table.is_export else table.layer,
        "description": table.description,
        "key": [column.name for column in table.key],
        # A foreign key of several columns; those of one are their column's references.
        "references": [
            {"columns": [own for own, _ in pairs], "to": [to for _, to in pairs]}
            for pairs in table.foreign_keys
        ],
        "only_warns": _only_warns(table),
        "custom": _custom(table, table.project),
        "columns": [_column(column, table.project) for column in table.columns],
    }


def _contract(table: Table) -> dict[str, Any]:
    said = table.contract.get("description") or {}
    return {
        "id": table.contract_id,
        "version": table.version,
        "path": table.relative_path,
        "name": table.contract.get("name"),
        "description": {k: said[k] for k in ("purpose", "usage", "limitations") if said.get(k)},
        "tags": list(table.contract.get("tags") or []),
        "tables": [],
    }


def files(project: Project) -> dict[str, bytes]:
    """Path under the project's root to content; nothing where covenant.yaml names no file."""
    if project.config.facts is None:
        return {}
    contracts: dict[str, dict[str, Any]] = {}
    for table in every_table(project):
        held = contracts.setdefault(table.contract_id, _contract(table))
        try:
            held["tables"].append(_table(table))
        except ContractError as exc:  # a table that is excluded is judged nowhere else
            raise ContractError(f"{table.relative_path}, {table.id}: {exc}") from None
    from covenant.generate import MARK

    body = json.dumps(
        {"version": VERSION, "contracts": list(contracts.values())}, indent=1, ensure_ascii=False
    )
    # On the first line, where covenant looks for what it may write over.
    marked = f'{{"generated": "{MARK} from the contracts. Do not edit.",{body[1:]}\n'
    return {project.config.facts: marked.encode()}
