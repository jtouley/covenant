"""The contracts against the Arrow schemas the project's own code writes (`arrow:` in
covenant.yaml), compared by `covenant check`.

The setting names a mapping of table name to pyarrow.Schema. Each difference is named: a column one
side lacks, another type, at any depth, and whether a column may be empty. The order of columns says
nothing. A contract that spells a type as Arrow does is held to the same unit of time; one that
spells it as DuckDB does, to what DuckDB reads from a Parquet file of that schema. VARCHAR[] says
nothing of whether an item may be empty, so there only an `items` or a field that gives `required`
is compared.
"""

import re
from collections.abc import Iterator, Mapping
from typing import Any

from covenant.column_types import ARROW, ARROW_TIMESTAMP, duckdb_type
from covenant.contracts import ContractError, Table, every_table
from covenant.project import CONFIG_FILE, Project, load_named

LISTS = ("list<", "large_list<")


def _schemas(project: Project, target: str) -> dict[str, Any]:
    try:
        import pyarrow
    except ImportError:
        raise ValueError(
            f"{CONFIG_FILE}, arrow: pyarrow is not installed here, so {target} can't be read; add "
            "pyarrow to this environment"
        ) from None
    found = load_named(target, "arrow.schemas")
    if not isinstance(found, Mapping) or not all(
        isinstance(name, str) and isinstance(held, pyarrow.Schema) for name, held in found.items()
    ):
        raise ValueError(
            f"{CONFIG_FILE}, arrow.schemas: {target} is no mapping of table names to pyarrow.Schema"
        )
    return dict(found)


def _as_read(kind: Any) -> str:
    """DuckDB's type for a column of a Parquet file with this Arrow type."""
    import duckdb
    import pyarrow

    empty = pyarrow.schema([("c", kind)]).empty_table()
    with duckdb.connect() as connection:
        try:
            connection.register("held", empty)
            ((_, read, *_),) = connection.execute("describe held").fetchall()
        except (duckdb.Error, pyarrow.ArrowException):
            return f"{kind}, which DuckDB does not read"
    # Parquet has no seconds, and DuckDB reads its milliseconds as microseconds.
    return re.sub(r"TIMESTAMP_M?S\b", "TIMESTAMP", str(read))


def _same_type(doc: Mapping[str, Any], kind: Any) -> bool:
    asked, given = str(doc.get("physicalType") or ""), str(kind)
    if ARROW_TIMESTAMP.fullmatch(asked):
        return asked == given
    if asked in ARROW:
        return ARROW[asked] == ARROW.get(given)
    # A file has no JSON type: it holds text.
    return {duckdb_type(doc), _as_read(kind)} in ({"JSON", "VARCHAR"}, {duckdb_type(doc)})


def _inside(at: str, doc: Mapping[str, Any], kind: Any, nullable: bool) -> Iterator[str]:
    """How a type differs, where the contract spells it as Arrow does part by part."""
    from pyarrow import types

    asked = str(doc.get("physicalType") or "")
    if asked.startswith(LISTS) and (types.is_list(kind) or types.is_large_list(kind)):
        yield from _field(f"{at}[]", doc.get("items") or {}, kind.value_field, nullable)
    elif asked.startswith("struct<") and types.is_struct(kind):
        yield from _fields(f"{at}.", doc.get("properties") or [], list(kind), nullable)
    elif not _same_type(doc, kind):
        yield f"{at} is {asked} in the contract and {kind} in the code"
    elif nullable:
        yield from _told_inside(at, doc, kind)


def _told_inside(at: str, doc: Mapping[str, Any], kind: Any) -> Iterator[str]:
    """Whether a part may be empty, where a type spelled as DuckDB does says so of the part."""
    from pyarrow import types

    if types.is_struct(kind):
        held = {field.name: field for field in kind}
        told = [(f"{at}.{p['name']}", p, held.get(p["name"])) for p in doc.get("properties") or []]
    elif types.is_list(kind) or types.is_large_list(kind) or types.is_fixed_size_list(kind):
        told = [(f"{at}[]", doc.get("items") or {}, kind.value_field)]
    else:
        return
    for where, part, field in told:
        if field is not None:
            yield from _may_be_empty(where, part, field) if "required" in part else ()
            yield from _told_inside(where, part, field.type)


def _field(at: str, doc: Mapping[str, Any], field: Any, nullable: bool) -> Iterator[str]:
    yield from _inside(at, doc, field.type, nullable)
    if nullable:
        yield from _may_be_empty(at, doc, field)


def _may_be_empty(at: str, doc: Mapping[str, Any], field: Any) -> Iterator[str]:
    if bool(doc.get("required")) == field.nullable:
        sides = ("required", "nullable") if field.nullable else ("not required", "not nullable")
        yield f"{at} is {sides[0]} in the contract and {sides[1]} in the code"


def _fields(at: str, docs: list[Any], fields: list[Any], nullable: bool) -> Iterator[str]:
    asked, held = {str(doc["name"]): doc for doc in docs}, {field.name: field for field in fields}
    yield from (f"the code has no {at}{name}" for name in asked if name not in held)
    yield from (f"the contract has no {at}{name}" for name in held if name not in asked)
    for name in (name for name in asked if name in held):
        yield from _field(f"{at}{name}", asked[name], held[name], nullable)


def _written(tables: list[Table], name: str) -> list[Table]:
    """The tables of that name the code can have written: dbt writes a model, and a copy of one or a
    raw table comes from elsewhere."""
    named = [table for table in tables if table.id == name]
    return [table for table in named if table.is_export or table.is_raw] or named


def compared(project: Project) -> tuple[list[str], list[str]]:
    """Each difference between a contract and the code, and what neither side can be judged by."""
    if (config := project.config.arrow) is None:
        return [], []
    schemas, tables = _schemas(project, config.schemas), every_table(project)
    found, met = [], set()
    for name, schema in schemas.items():
        for table in _written(tables, name):
            met.add(name)
            where = f"{table.relative_path}, {table.id}"
            docs = [column.doc for column in table.columns]
            try:
                wrong = list(_fields("", docs, list(schema), config.nullable == "compare"))
            except (ValueError, KeyError) as exc:
                raise ContractError(f"{where}: {exc}") from None
            found += [f"{where}: {what} ({config.schemas})" for what in wrong]
    if not met:
        raise ValueError(
            f"{CONFIG_FILE}, arrow.schemas: {config.schemas} names no contract's table"
        )
    left = {t.id for t in tables if t.is_raw or t.is_export} - met
    apart = [f"no schema for the contract of {name}" for name in sorted(left)]
    return found, apart + [f"no contract for the schema of {n}" for n in sorted(set(schemas) - met)]
