"""`$build_id`: a column that says which build made its row.

    {name: release_build_id, ..., customProperties: [{property: expression, value: $build_id}]}

In a `source` of several models a part gives it, as `values: {release_build_id: {expression:
$build_id}}`. It is another value in each build. So nothing is worked out of it, no row is known by
it or kept with it, and what compares two builds leaves the column out.
"""

from collections.abc import Iterator
from typing import Any

from covenant.contracts import WAYS, ContractError, Table, is_build_id
from covenant.settings import BUILD_ID, names_in


def check(table: Table) -> None:
    """What the contract alone tells."""
    held = [column.name for column in table.columns if column.is_of_the_build]
    if table.custom("incremental") is not None and held:
        raise ContractError(
            f"{held[0]}: an incremental table keeps rows of earlier builds, and ${BUILD_ID} is "
            "that of one. Put the column in a table that reads this one"
        )
    if odd := [c for c in table.columns if c.is_of_the_build and c.kind != "VARCHAR"]:
        raise ContractError(f"{odd[0].name}: ${BUILD_ID} is a VARCHAR, not a {odd[0].kind}")
    if keys := [c.name for c in table.key if c.is_of_the_build]:
        raise ContractError(
            f"{keys[0]}: ${BUILD_ID} is another value in each build, so no row is known by it; "
            "take the column out of the primary key"
        )
    for where, value in _values(table):
        if BUILD_ID in names_in(value):
            raise ContractError(
                f"{where}: ${BUILD_ID} is another value in each build, so it stands alone, as the "
                "expression of a column, or of a value of one part, that holds it"
            )


def _values(table: Table) -> Iterator[tuple[str, Any]]:
    """What the words of a model are given, but not a reason or a text of the project's own."""
    for word in ("filter", "latest", "matching", "joins", "pairs"):
        yield word, table.custom(word)
    yield from _in_parts(table)
    for column in table.columns:
        for word in (*WAYS, "default"):
            if not (word == "expression" and column.is_of_the_build):
                yield column.name, column.custom(word)


def _in_parts(table: Table) -> Iterator[tuple[str, Any]]:
    """What the parts of a source of several models are given."""
    for part in table.stacked or []:
        yield "source", {name: held for name, held in part.items() if name != "values"}
        for name, value in (part.get("values") or {}).items():
            if not (isinstance(value, dict) and is_build_id(value.get("expression"))):
                yield f"source: {name}", value
