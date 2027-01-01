"""`served`: a table as people read it now, for a contract to compare this build's rows with.

    source: {served: public_coffee}

The rows are those of the build in use when this one began. They come in as a table of their own,
covenant_served__public_coffee, with the columns that public_coffee has today: one that the earlier
build lacks is empty. A second one, covenant_served, says for each table and column what was found:

    first build    nothing was ever served, so there are no rows
    there          it was read, though it may be empty
    missing        the build in use lacks it
    gone           the copy should be there and is not, and the contract said mayBeGone

Without `mayBeGone: <why>` a copy that is gone stops the build: no rows would mean that everything
is new. The build side is build/earlier.py.
"""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from covenant.sqltext import quote

if TYPE_CHECKING:
    from covenant.contracts import Column, Table, Tables

STATE = "covenant_served"
# What the document that is made here says, and no contract may.
MARK = "covenantServed"
_TAKEN = ("physicalType", "logicalType", "items", "properties", "description", "classification")
_KEY = ("primaryKey", "primaryKeyPosition", "required")
_STATE_COLUMNS = (
    ("item", "string", "VARCHAR", "The table, or the table and its column with a dot between."),
    ("table_name", "string", "VARCHAR", "The table that was to be read."),
    ("column_name", "string", "VARCHAR", "Its column, or empty in the row of the table itself."),
    ("state", "string", "VARCHAR", "What was found: first build, there, missing or gone."),
    ("build_id", "string", "VARCHAR", "The build it is of. Empty where nothing was ever served."),
    (
        "built_at",
        "timestamp",
        "TIMESTAMPTZ",
        "When that build was made. Empty where nothing here says.",
    ),
)


def asked(source: Any) -> str | None:
    """The table that a contract's `source` takes as it is served now, if it is one of those."""
    return str(source["served"]) if isinstance(source, Mapping) and "served" in source else None


def model(name: str) -> str:
    """The model that holds that table's rows."""
    return f"{STATE}__{name}"


def is_sound(source: Mapping[str, Any]) -> bool:
    why = source.get("mayBeGone", "said")
    return (
        {*source} <= {"served", "mayBeGone"}
        and isinstance(source.get("served"), str)
        and isinstance(why, str)
        and bool(why.strip())
    )


def _document(version: str, table: dict[str, Any], of: str) -> dict[str, Any]:
    mark = {"customProperties": [{"property": MARK, "value": of}]}
    return {"id": table["name"], "version": version, "schema": [table | mark]}


def state_document() -> dict[str, Any]:
    """The contract of covenant_served."""
    columns: list[dict[str, Any]] = [
        {"name": name, "logicalType": logical, "physicalType": kind, "description": said}
        for name, logical, kind, said in _STATE_COLUMNS
    ]
    columns[0] |= {"required": True, "primaryKey": True, "primaryKeyPosition": 1}
    said = "What was found of each served table that a contract compares with."
    return _document("1.0.0", {"name": STATE, "description": said, "properties": columns}, STATE)


def _reason(column: "Column") -> dict[str, Any]:
    """Whose missing values it explains, which is no promise: it says what the column holds."""
    if (of := column.custom("reasonFor")) is None:
        return {}
    return {"customProperties": [{"property": "reasonFor", "value": of}]}


def _copy(table: "Table") -> dict[str, Any]:
    """The contract of a table's served rows: its columns and its key, and none of its promises,
    which were not made for rows of an earlier build."""
    columns = [
        {word: column.doc[word] for word in _TAKEN if word in column.doc}
        | {"name": column.name}
        | _reason(column)
        | ({word: column.doc[word] for word in _KEY if word in column.doc} if column.is_key else {})
        for column in table.columns
    ]
    said = f"{table.id} as it was served when this build began."
    made = {"name": model(table.model_name), "description": said, "properties": columns}
    return _document(table.version, made, table.model_name)


def readers(tables: "Tables") -> dict[str, list["Table"]]:
    """The contracts that read each served table, by its model."""
    found: dict[str, list[Table]] = {}
    for table in tables.values():
        if name := asked(table.custom("source")):
            found.setdefault(name, []).append(table)
    return dict(sorted(found.items()))


def compared(tables: "Tables") -> dict[str, "Table"]:
    """Each served table that a contract reads, by its model, as its contract is now."""
    models = {table.model_name: table for table in tables.values()}
    return {name: models[name] for name in readers(tables)}


def may_be_gone(tables: "Tables", name: str) -> bool:
    """Whether every contract that reads it can do without."""
    return all("mayBeGone" in table.custom("source") for table in readers(tables)[name])


def made(tables: "Tables") -> tuple["Tables", list[str]]:
    """The tables that hold what is served now, and what is wrong with the contracts that ask."""
    from covenant.contracts import tables_in  # which reads this module

    found: Tables = {}
    faults = []
    models = {table.model_name: table for table in tables.values()}
    for name, asking in readers(tables).items():
        first, table = asking[0], models.get(name)
        if why := _refused(name, table):
            faults.append(f"{first.relative_path}, {first.id}: {why}")
        elif table is not None:
            found |= {t.id: t for t in tables_in(_copy(table), table.path, table.project)}
            if STATE not in found:
                documents = tables_in(state_document(), first.path, first.project)
                found |= {t.id: t for t in documents}
    return found, faults


def _refused(name: str, table: "Table | None") -> str:
    if table is None:
        return f"source: no contract defines the model {name}"
    if not table.is_served:
        return (
            f"source: {name} is in the layer {table.layer}, which is not served, so no build in "
            "use has it for people to read. Name a table of a served layer"
        )
    if table.custom("keepNoCopy") is not None:
        return f"source: {name} says keepNoCopy, so no copy of it is kept to compare with"
    if not table.key:
        return f"source: {name} has no primary key, so nothing says which of its rows are the same"
    return ""


def check(tables: "Tables") -> None:
    """Refuse an incremental table that is made from what was served: a row that it kept would be
    compared with a build that is no longer in use."""
    from covenant.contracts import ContractError
    from covenant.layers import reads
    from covenant.products import refs

    models = {table.model_name: table for table in tables.values()} | {**tables}
    for table in tables.values():
        if table.custom("incremental") is None:
            continue
        pending, seen = [table], {table.id}
        while pending:
            one = pending.pop()
            if one.custom(MARK) is not None:
                raise ContractError(
                    f"{table.relative_path}, {table.id}: incremental, and made from {one.id}, "
                    "which is another table in each build. Take incremental out, or compare with "
                    "what was served in a model after"
                )
            named = [*reads(one), *(refs(one) if one.hand_written else [])]
            above = [models[name] for name in named if name in models]
            pending += [each for each in above if each.id not in seen]
            seen |= {each.id for each in above}


def sql(table: "Table") -> str:
    """The query that reads what the build has laid out, or no rows where dbt runs by itself."""
    from covenant.generate import HEADER

    said = (
        "What was found of each served table that a contract reads."
        if table.id == STATE
        else f"The rows of {table.custom(MARK)} as they were served when this build began."
    )
    columns = [f"  cast({quote(c.name)} as {c.type}) as {quote(c.name)}" for c in table.columns]
    names = ", ".join(f"'{column.name}'" for column in table.columns)
    lines = [HEADER.format(path=table.relative_path), f"-- {said}", "select"]
    lines.append(",\n".join(columns))
    lines.append(f"from {{{{ covenant_served_file('{table.model_name}', [{names}]) }}}}")
    return "\n".join([*lines, ""])
