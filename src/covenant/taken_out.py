"""`takenOut`: rows that a served table lost because whoever they are of was to be left out.

    takenOut: {list: int_opted_out, on: {roaster_id: roaster_id}, names: 25, reason: ...}

`list` is a model that names who was taken out; `on` its column, and this table's. A row that is
gone, and whose name is there, does not count towards what the table may lose. All else does. More
than `names` of them in one build excuse nothing, since a fault can put everybody on a list. It is
a number, or a setting such as `$opt_outs_a_week`, whose value each build is given (settings.py)
and writes down in its manifest, by which it is judged from then on.

The build side is build/rows.py, which counts, and build/release.py, which judges. Why it is as it
is: docs/decisions/0003-rows-that-had-to-go.md.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from covenant.contracts import Table, Tables

WORD = "takenOut"
_PARTS = {"list", "on", "names", "reason"}


@dataclass(frozen=True)
class TakenOut:
    """What a served table says of it. `model` is the list's, and `relation` where it stands in
    the warehouse; `theirs` is its column, and `own` that of the table. `names` is None where it is
    a setting that says no number in this build, and `unsaid` is why."""

    model: str
    relation: str
    theirs: str
    own: str
    names: int | None
    reason: str
    unsaid: str | None = None


def settings_named(tables: "Tables") -> dict[str, "Table"]:
    """The settings that a `takenOut` names, each with a table that does."""
    from covenant import settings  # which needs contracts.py, and that this one

    return {
        name: table
        for table in tables.values()
        if WORD in table.customs and (name := settings.named(table.custom(WORD)["names"]))
    }


def counts(tables: "Tables", variables: Mapping[str, Any]) -> dict[str, int | str]:
    """What each setting that a table names says among the dbt variables of a build: how many, or
    why none. The build writes it down."""
    from covenant import settings  # which needs contracts.py, and that this one

    return {
        name: settings.count(name, table.project.config.settings, variables)
        for name, table in settings_named(tables).items()
    }


def of(tables: "Tables", recorded: Mapping[str, int | str] | None = None) -> dict[str, TakenOut]:
    """What each table says that has the word, by its place in the warehouse. `recorded` is what
    the build that is judged wrote down of the settings (`counts`)."""
    from covenant import settings  # which needs contracts.py, and that this one

    models = {table.model_name: table for table in tables.values()}
    found = {}
    for table in tables.values():
        if (given := table.custom(WORD)) is None:
            continue
        ((theirs, own),) = given["on"].items()
        there = models[given["list"]]
        setting = settings.named(given["names"])
        most = given["names"]
        if setting:
            none = f"this build wrote down no value of the setting {setting}"
            most = (recorded or {}).get(setting, none)
        found[f"{table.schema}.{table.model_name}"] = TakenOut(
            there.model_name,
            f"{there.schema}.{there.relation_name}",
            theirs,
            own,
            most if isinstance(most, int) else None,
            given["reason"].strip(),
            None if isinstance(most, int) else most,
        )
    return found


def faults(tables: "Tables") -> list[str]:
    """What is wrong with each contract that has the word."""
    models = {table.model_name: table for table in tables.values()}
    return [
        f"{table.relative_path}, {table.id}: {WORD}: {why}"
        for table in tables.values()
        if WORD in table.customs and (why := _refused(table, table.custom(WORD), models))
    ]


def _is_sound(given: Any) -> bool:
    from covenant import settings  # which needs contracts.py, and that this one

    if not isinstance(given, Mapping) or {*given} != _PARTS:
        return False
    on, names, reason = given["on"], given["names"], given["reason"]
    return (
        isinstance(given["list"], str)
        and isinstance(on, Mapping)
        and len(on) == 1
        and all(isinstance(name, str) for name in (*on, *on.values()))
        and (settings.named(names) is not None or (type(names) is int and names > 0))
        and isinstance(reason, str)
        and bool(reason.strip())
    )


def _refused(table: "Table", given: Any, models: Mapping[str, "Table"]) -> str | None:
    """Why this table can't have the word as it is written."""
    from covenant import settings  # which needs contracts.py, and that this one

    if not _is_sound(given):
        return (
            "give {list: a model, on: {its column: this table's}, names: the most that one build "
            "may take out, 1 or more, or a $setting, reason: ...}"
        )
    if setting := settings.named(given["names"]):
        try:
            settings.as_type(setting, "BIGINT", table.project.config.settings)
        except ValueError as fault:
            return f"names: {fault}"
    if not table.is_served:
        return "it is for a served table, since only those are compared with the build before"
    if not table.key:
        return "the table needs a primary key, or nothing tells which of its rows are gone"
    there = models.get(given["list"])
    if there is None:
        return f"no contract defines the model {given['list']}"
    if there is table:
        return "a table can't list what was taken out of itself"
    if there.is_raw or there.is_ephemeral:
        return f"{given['list']} is {'raw' if there.is_raw else 'never stored'}; name a model"
    return _unlike(table, there, *next(iter(given["on"].items())))


def _unlike(table: "Table", there: "Table", theirs: str, own: str) -> str | None:
    """What is wrong with the two columns."""
    for one, name in ((there, theirs), (table, own)):
        if name not in {column.name for column in one.columns}:
            return f"{one.id} has no column {name}; `on` gives the list's column first"
    if own in table.expected_to_change:
        return f"{own} is expected to change, so it can't say whose a row is"
    kinds = there.column(theirs).kind, table.column(own).kind
    if kinds[0] != kinds[1]:
        return f"{theirs} is {kinds[0]} and {own} is {kinds[1]}; give them one type"
    return None
