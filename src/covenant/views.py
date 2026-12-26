"""Configured views: a table reshaped by a few recurring patterns, with no SQL written by hand.

The file covenant.yaml names under `views:` lists models over one contract table each:

    models:
      stg_orders:
        table: orders             the contract table; the view reads its generated raw model
        description: ...
        columns:                  a contract column by name, or {name, from: <contract column>} for
                                  a rename, or {name, default: <literal> | {var: <dbt var>}} for
                                  coalesce; each may add a description and data_tests
        drop: [deleted]           columns left out. Every contract column is output or dropped,
                                  so a new one fails generation until this file decides about it
        not_null: [order_id]       rows with a null in any of these are left out
        match_vars: {run_date: run_date}   only rows whose column equals the build's dbt var
        latest: {key: [order_id], order: ["updated_at desc"]}   the first row per key by that order
        retracted: deleted        with latest: true on the latest row drops the key
        materialized, materialized_why     a table instead of a view, and the reason
        data_tests: [...]         more dbt tests

Use one where a table only needs renaming, filtering or its latest row, and promises nothing of
its own. A table with its own promises gets a contract with a `source` instead (contracts.py).

Ported from coffee-data-tracker's dbt_codegen.py.
"""

import re
from typing import Any

from covenant.changes import flatten
from covenant.contracts import (
    ORDER,
    Column,
    ContractError,
    Table,
    Tables,
    refuse_calls,
    refuse_templates,
)
from covenant.project import NAME, Project, read_yaml
from covenant.sqltext import directed, latest_row, literal, quote

_MODEL_KEYS = {
    *("table", "description", "columns", "drop", "not_null", "match_vars", "latest"),
    *("retracted", "materialized", "materialized_why", "data_tests"),
}
_COLUMN_KEYS = {"name", "from", "default", "description", "data_tests"}
_WORD = re.compile(r"\w+")


def _var(name: Any) -> str:
    if not _WORD.fullmatch(str(name)):
        raise ContractError(f"{name!r} is not the name of a dbt var")
    return f"'{{{{ var(\"{name}\") }}}}'"


def _default(value: Any) -> str:
    if isinstance(value, dict) and set(value) == {"var"}:
        return _var(value["var"])
    if isinstance(value, str | bool | int | float):
        return literal(value)
    raise ContractError(f"default {value!r}: a number, true/false, a string or {{var: <name>}}")


def _columns(spec: dict[str, Any], table: Table) -> list[dict[str, Any]]:
    """The output columns: name, contract column, default, description, extra tests."""
    out: list[dict[str, Any]] = []
    for given in spec.get("columns") or []:
        c = {"name": given} if isinstance(given, str) else dict(given)
        if unknown := set(c) - _COLUMN_KEYS:
            raise ContractError(f"{c.get('name')}: unknown keys {sorted(unknown)}")
        column = table.column(c.get("from", c["name"]))
        out.append(
            {
                "name": c["name"],
                "column": column,
                "default": _default(c["default"]) if "default" in c else None,
                "description": c.get("description") or column.description,
                "tests": list(c.get("data_tests") or []),
            }
        )
    names = [c["name"] for c in out]
    if not names or len(set(names)) != len(names):
        raise ContractError("columns are listed once each")
    refuse_calls(names)
    dropped = spec.get("drop") or []
    for name in dropped:
        table.column(name)
    used = {c["column"].name for c in out} | set(dropped)
    if missing := [c.name for c in table.columns if c.name not in used]:
        raise ContractError(f"contract columns neither output nor dropped: {missing}")
    return out


def _order(order: list[str], table: Table) -> list[str]:
    parts = []
    for item in order:
        match = ORDER.fullmatch(item)
        if not match:
            raise ContractError(f"order {item!r} is not '<column> [asc|desc] [nulls first|last]'")
        table.column(match[1])
        parts.append(f"{quote(match[1])} {directed(item[len(match[1]) :].strip())}")
    return parts


def _check(spec: dict[str, Any], table: Table) -> None:
    if unknown := set(spec) - _MODEL_KEYS:
        raise ContractError(f"unknown keys {sorted(unknown)}")
    refuse_templates(spec)
    if any(re.search(r"env_var\s*\(", str(value)) for value in flatten(spec).values()):
        raise ContractError("a view reads no environment variable, which its rows would then show")
    if spec.get("materialized") and not _WORD.fullmatch(str(spec["materialized"])):
        raise ContractError(f"materialized: {spec['materialized']!r} is not one of dbt's words")
    if spec.get("retracted") and not spec.get("latest"):
        raise ContractError("retracted needs latest: the latest record decides")
    if spec.get("materialized") and not spec.get("materialized_why"):
        raise ContractError("materialized needs materialized_why")
    named = [*(spec.get("not_null") or []), *(spec.get("match_vars") or {})]
    named += [spec["retracted"]] if spec.get("retracted") else []
    for name in named:
        table.column(name)
    _check_latest(spec, table)
    if not str(spec.get("description") or "").strip():
        raise ContractError("a view has a description")


def _check_latest(spec: dict[str, Any], table: Table) -> None:
    latest = spec.get("latest")
    if latest is None:
        return
    if not isinstance(latest, dict) or set(latest) != {"key", "order"} or not all(latest.values()):
        raise ContractError("latest takes exactly a key and an order")
    for name in latest["key"]:
        if not table.column(name).never_empty and name not in (spec.get("not_null") or []):
            raise ContractError(
                f"latest would take all rows without {name} for one, and keep one: list it under "
                "not_null"
            )


def view_sql(spec: dict[str, Any], table: Table, columns: list[dict[str, Any]], head: str) -> str:
    lines = [head]
    if spec.get("materialized"):
        lines.append(f"-- A {spec['materialized']}: {spec['materialized_why']}.")
        lines.append(f"{{{{ config(materialized='{spec['materialized']}') }}}}")
    selects = []
    for c in columns:
        value = quote(c["column"].name)
        if c["default"] is not None:
            value = f"coalesce({value}, {c['default']})"
        plain = value == quote(c["name"])
        selects.append(f"  {value}" if plain else f"  {value} AS {quote(c['name'])}")
    lines += ["select", ",\n".join(selects), f"from {{{{ ref('{table.model_name}') }}}}"]
    where = [f"{quote(name)} is not null" for name in spec.get("not_null") or []]
    where += [
        f"{quote(name)} = {_var(var)}" for name, var in (spec.get("match_vars") or {}).items()
    ]
    if where:
        lines.append("where " + "\n  and ".join(where))
    if latest := spec.get("latest"):
        named = {*latest["key"], *(item.partition(" ")[0] for item in latest["order"])}
        rest = [quote(c.name) for c in table.columns if c.name not in named]
        kept = latest_row(map(quote, latest["key"]), _order(latest["order"], table), rest)
        if spec.get("retracted"):
            kept += f" and not coalesce({quote(spec['retracted'])}, false)"
        lines.append(kept)
    return "\n".join([*lines, ""])


def _enum_test(column: Column) -> list[Any]:
    if not column.enum:
        return []
    values = [e.value for e in column.enum]
    return [{"accepted_values": {"arguments": {"values": values}}}]


def _column_entry(c: dict[str, Any], key: list[str], not_null: list[str]) -> dict[str, Any]:
    only_key, has_default = key == [c["name"]], c["default"] is not None
    tests: list[Any] = ["unique"] if only_key else []
    if only_key or has_default or c["column"].name in not_null:
        tests.append("not_null")
    if has_default:
        # A passed-through enum is the raw model's check; a default can add a value.
        tests += _enum_test(c["column"])
    tests += [t for t in c["tests"] if t not in tests]
    entry = {"name": c["name"], "description": c["description"]}
    return entry | ({"data_tests": tests} if tests else {})


def view_schema(
    name: str, spec: dict[str, Any], table: Table, columns: list[dict[str, Any]]
) -> dict[str, Any]:
    """The model's properties: tests from the patterns, then the configured ones."""
    out_of = {c["column"].name: c["name"] for c in columns}
    named = (spec.get("latest") or {}).get("key", [])
    if not set(named) <= set(out_of):
        raise ContractError("a latest key column must be output")
    key = [out_of[k] for k in named]
    entry: dict[str, Any] = {"name": name, "description": spec["description"].strip()}
    tests: list[Any] = [{"unique_key": {"arguments": {"columns": key}}}] if len(key) > 1 else []
    tests += spec.get("data_tests") or []
    if tests:
        entry["data_tests"] = tests
    entry["columns"] = [_column_entry(c, key, spec.get("not_null") or []) for c in columns]
    return entry


def files(project: Project, tables: Tables) -> dict[str, str]:
    """Path under the dbt project to content, for every configured view."""
    from covenant.generate import HEADER, dump

    path = project.root / str(project.config.views)
    configured = (read_yaml(path) or {}).get("models") or {}
    where, out, entries = project.relative(path), {}, []
    taken = {t.model_name for t in tables.values()}
    for name, spec in configured.items():
        try:
            if not re.fullmatch(NAME, name) or name in taken:
                raise ContractError("a view takes a snake_case name no contract has")
            if spec.get("table") not in tables:
                raise ContractError(f"no contract has a table {spec.get('table')}")
            table = tables[spec["table"]]
            _check(spec, table)
            columns = _columns(spec, table)
            head = HEADER.format(path=f"{where} ({name}) and {table.relative_path}")
            out[f"models/{project.config.views_dir}/{name}.sql"] = view_sql(
                spec, table, columns, head
            )
            entries.append(view_schema(name, spec, table, columns))
        except ContractError as exc:
            raise ContractError(f"{where}, {name}: {exc}") from exc
    if entries:
        body = {"version": 2, "models": entries}
        out[f"models/{project.config.views_dir}/_views.yml"] = dump(body, where)
    return out
