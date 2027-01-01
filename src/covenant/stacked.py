"""A `source` of several models: the rows of each part, one below the other.

    source:
    - model: int_shops
      filter: address is null                          which of its rows, for this part alone
      matching: [{model, on, rows}]                    as on a table
      columns: {place: city}                           what is called otherwise there
      values:                                          what the model does not hold
        kind: shop                                     a fixed value, a setting or null
        said: {expression: name || ' is closed'}       SQL over the columns of this part's model

One model may stand in several parts, each with a filter of its own.
"""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from covenant.contracts import Column, ContractError, Table
from covenant.sqlread import parsed
from covenant.words import Model, Row, conditions, fixed, src

_SHAPE = (
    "each source of a list is {model: <model>}, with columns: {<own>: <its column>} for those that "
    "have another name there, values: {<own>: <value, null or {expression: SQL}>}, and filter and "
    "matching for the rows of that model alone"
)


@dataclass(frozen=True)
class Part:
    """One model whose rows the table holds."""

    source: Table
    where: str  # what a message calls it
    columns: dict[str, str]  # the SQL of each column of the table
    conditions: list[str]
    said: dict[str, str]  # the SQL that the contract gives, by what it is for
    whole: dict[str, str]  # a column, and the one of the model that it holds as it is


def _listed(table: Table) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each part of the contract, with what a message calls it."""
    given = table.stacked or []
    for one in given:
        if (
            not isinstance(one, dict)
            or not {"model"} <= set(one) <= {"model", "columns", "values", "filter", "matching"}
            or not all(isinstance(one.get(name) or {}, dict) for name in ("columns", "values"))
        ):
            raise ContractError(_SHAPE)
    models = [str(one["model"]) for one in given]
    for at, (name, one) in enumerate(zip(models, given, strict=True), 1):
        yield f"source {name}" if models.count(name) == 1 else f"source {at}, {name}", one


def check(table: Table) -> None:
    """What the contract alone tells."""
    if len([*_listed(table)]) < 2:
        raise ContractError("source lists two models or more; one is named by itself")


def parts(table: Table, model: Model) -> list[Part]:
    return [_part(table, where, one, model) for where, one in _listed(table)]


def _part(table: Table, where: str, one: Mapping[str, Any], model: Model) -> Part:
    source = model(str(one["model"]))
    columns, values = one.get("columns") or {}, one.get("values") or {}
    _check_named(where, [c.name for c in table.columns], columns, values)
    try:
        kept = table.project.rules.asked_of_dbt(str(one.get("filter") or ""))
        asked = conditions(kept, one.get("matching"), Row(source), model)
    except ContractError as exc:
        raise ContractError(f"{where}: {exc}") from exc
    return Part(
        source,
        where,
        {c.name: _of(c, source, columns, values, where) for c in table.columns},
        asked,
        _said(one),
        {
            c.name: str(columns.get(c.name, c.name)).lower()
            for c in table.columns
            if c.name not in values
        },
    )


def _said(one: Mapping[str, Any]) -> dict[str, str]:
    given = {"filter": one.get("filter")}
    given |= {n: v["expression"] for n, v in (one.get("values") or {}).items() if _is_sql(v)}
    return {name: str(sql) for name, sql in given.items() if sql}


def _is_sql(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {"expression"}


def expressions(table: Table) -> dict[str, str]:
    """The SQL that the parts of a contract hold, by where it stands."""
    return {f"{at}: {name}": sql for at, one in _listed(table) for name, sql in _said(one).items()}


def _check_named(
    where: str, names: list[str], columns: Mapping[str, Any], values: Mapping[str, Any]
) -> None:
    if unknown := [name for name in (*columns, *values) if name not in names]:
        raise ContractError(f"{where} names {unknown[0]}, which is no column of this table")
    if both := {*columns} & {*values}:
        raise ContractError(f"{where}: {min(both)} is a column or a value, not both")
    if idle := [own for own, theirs in columns.items() if own == theirs]:
        raise ContractError(f"{where}: {idle[0]} is taken by its own name anyway; take it out")


def _of(
    column: Column,
    source: Table,
    columns: Mapping[str, Any],
    values: Mapping[str, Any],
    part: str,
) -> str:
    where = f"{part}: {column.name}"
    if column.name in values:
        given = values[column.name]
        if given is None:
            return f"CAST(null AS {column.type})"
        if isinstance(given, dict):
            text = source.project.rules.asked_of_dbt(_expression(where, column, given))
            return f"CAST(({text}) AS {column.type})"
        known = source.project.config.settings
        return f"CAST({fixed(given, column.kind, where, known)} AS {column.type})"
    theirs = str(columns.get(column.name, column.name))
    if theirs not in [c.name for c in source.columns]:
        raise ContractError(
            f"{where}: {source.id} has no column {theirs}. Name the one it is in columns, or give "
            "its value, or null, in values"
        )
    return f"CAST({src(theirs)} AS {column.type})"


def _expression(where: str, column: Column, given: Mapping[str, Any]) -> str:
    """The SQL of a value that is worked out, unless `columns` or a fixed value says it."""
    text = given.get("expression")
    if not _is_sql(given) or not isinstance(text, str) or not text.strip():
        raise ContractError(
            f"{where}: a value is fixed, null, or {{expression: <SQL over that model's columns>}}"
        )
    (tree, *more) = parsed(f"select {text}").get("select_list") or [{}]
    if not more and tree.get("class") == "COLUMN_REF":
        name = tree["column_names"][-1]
        put = f"put it in columns: {{{column.name}: {name}}}"
        put = "take it out of values" if name == column.name else put
        raise ContractError(f"{where}: {text!r} is a column as it stands; {put}")
    if not more and tree.get("class") == "CONSTANT":
        raise ContractError(f"{where}: {text!r} is a fixed value; give it without expression")
    return text


def models(table: Table) -> Iterator[str]:
    """The models that the parts name, and those that their rows are held to."""
    for _, one in _listed(table):
        yield str(one["model"])
        listed = one.get("matching")
        for match in listed if isinstance(listed, list) else []:
            if isinstance(match, dict) and "model" in match:
                yield str(match["model"])
