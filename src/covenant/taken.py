"""What a column takes over from another table as it is: refused where the type makes another value
of it, or a value of another kind, and no `expression` says so."""

from collections.abc import Iterator, Mapping
from typing import Any

from covenant import joined
from covenant.column_types import carries, places
from covenant.contracts import Column, ContractError, Table
from covenant.joins import Resolver

KEPT = ("last", "first", "min", "max")  # the figures that are one of the column's own values


def check(table: Table, resolver: Resolver) -> None:
    held = list(
        _of_parts(table, resolver) if table.stacked is not None else _of_one(table, resolver)
    )
    if built := [(c, of, whose) for c, of, whose, _ in held if of.is_of_the_build]:
        column, of, whose = built[0]
        raise ContractError(
            f"{column.name} takes {whose}.{of.name}, which is the id of the build. Say it here "
            "too: {property: expression, value: $build_id}"
        )
    if said := [_refusal(table, *one) for one in held if not carries(one[1].kind, one[0].kind)]:
        raise ContractError("; ".join(said))


def _refusal(table: Table, column: Column, of: Column, whose: str, word: str) -> str:
    changed = f"cast({of.name} as {column.kind.lower()})"
    say = f"put expression: {changed}"
    if table.stacked is not None:
        say = f"put values: {{{column.name}: {{expression: {changed}}}}} in that part"
    elif column.name in (table.custom("grain") or []) or word:
        say = "change it in the model before"
    return (
        f"{column.name} is {column.kind}, and {whose}.{of.name}, which it takes over as it is"
        f"{f' by {word}' if word else ''}, is {of.kind}: a change of the values that nobody would "
        f"see. Make it {of.kind} here, or {say}"
    )


def _of_parts(table: Table, resolver: Resolver) -> Iterator[tuple[Column, Column, str, str]]:
    for part in table.stacked or []:
        source = resolver.model(str(part["model"]))
        columns, values = part.get("columns") or {}, part.get("values") or {}
        for column in table.columns:
            if column.name not in values:
                of = source.column(str(columns.get(column.name, column.name)))
                yield column, of, source.id, ""


def _of_one(table: Table, resolver: Resolver) -> Iterator[tuple[Column, Column, str, str]]:
    source = resolver.model(str(table.source))
    theirs = {c.name.lower(): c for c in source.columns}
    models = joined.models(table)

    def there(reference: str) -> tuple[Column, str]:
        model, name = reference.split(".", 1)
        target = resolver.model(models.get(model, model))
        return target.column(name), target.id

    given = table.custom("elements") or {}
    filled = {str(given[word]) for word in ("element", "position") if word in given}
    for column in table.columns:
        if column.name == table.fingerprint or column.name in filled:
            continue
        if reference := column.custom("from"):
            yield column, *there(str(reference)), "from"
        elif of := _source_column(column, theirs):
            yield column, of[0], source.id, of[1]
        for part in _defaults(column):
            if "from" in part:
                yield column, *there(str(part["from"])), "default"
            else:
                yield column, source.column(str(part["column"])), source.id, "default"


def _source_column(column: Column, theirs: Mapping[str, Column]) -> tuple[Column, str] | None:
    """The source's column whose values it holds, and the word that takes them."""
    for word in ("previous", "next"):
        if given := column.custom(word):
            return theirs[str(given["column"]).lower()], word
    if given := column.custom("measure"):
        return _measured(column, given, theirs)
    if text := column.custom("expression"):  # no more than a name
        named = theirs.get(str(text).strip().lower().removeprefix("src.").strip('"'))
        return (named, "") if named else None
    # A history fills columns that the source does not have.
    of = theirs.get(column.source_field.lower()) if column.is_handed_on else None
    return (of, "") if of else None


def _measured(
    column: Column, given: Mapping[str, Any], theirs: Mapping[str, Column]
) -> tuple[Column, str] | None:
    """The column whose own values a figure gives, or whose decimals a sum would round."""
    for figure in KEPT:
        if figure in given:
            return theirs[str(given[figure]).lower()], "measure"
    if "sum" not in given:
        return None
    # Its digits may grow, which a type that is too small stops at. Its decimals don't.
    summed, room = theirs[str(given["sum"]).lower()], places(column.kind)
    return (summed, "sum") if room is not None and (places(summed.kind) or 0) > room else None


def _defaults(column: Column) -> list[Mapping[str, Any]]:
    given = column.custom("default")
    parts = given if isinstance(given, list) else [given]
    return [part for part in parts if isinstance(part, dict)]
