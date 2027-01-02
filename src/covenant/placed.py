"""Where a table that dbt built stands in the warehouse.

covenant.yaml says which schema a layer is to have, and dbt may build it under another: without
covenant's generate_schema_name macro a named `seeds` becomes main_seeds, and a model's own config
can name any place. What covenant asks of a built table it asks where dbt's manifest, kept in the
build's folder, says the table is.
"""

import json
from dataclasses import replace
from pathlib import Path

from covenant.contracts import Table, Tables
from covenant.sqltext import quote

# The database that dbt builds in (if it isn't the warehouse's own), the schema and the name.
Place = tuple[str | None, str, str]


def places(warehouse: Path) -> dict[str, Place]:
    """Each model and seed of the build that wrote `warehouse`, by name; none where its folder has
    no manifest of dbt's, as of a build that was pulled."""
    manifest = warehouse.parent / "dbt" / "manifest.json"  # build/steps.py, TARGET
    if not manifest.is_file():
        return {}
    nodes = json.loads(manifest.read_text(encoding="utf-8"))["nodes"].values()
    return {
        n["name"]: (
            None if n["database"] == warehouse.stem else n["database"],
            n["schema"],
            n["alias"],
        )
        for n in nodes
        if n["resource_type"] in ("model", "seed")
    }


def relation(table: Table) -> str:
    """The table in the warehouse: where dbt built it, once where_built has said so."""
    if table.built_at:
        return ".".join(quote(part) for part in table.built_at if part is not None)
    return f"{table.schema}.{quote(table.model_name)}"


def where_built(tables: Tables, warehouse: Path) -> Tables:
    """The tables, each saying the place where dbt built it. One that stands where covenant.yaml
    puts it, or that dbt names no place for, is as it was."""
    built = places(warehouse)
    found = dict(tables)
    for name, table in tables.items():
        if (at := built.get(table.model_name)) is None or table.is_ephemeral:
            continue
        guessed = (table.schema.lower(), table.model_name.lower())
        if at[0] is not None or (at[1].lower(), at[2].lower()) != guessed:
            found[name] = replace(table, built_at=at)
    return found
