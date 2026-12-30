"""`latest`: one row of each key wins, whole.

    latest: {key: [roaster_id], order: [decided_at desc, {column: status, ranking: [ok, draft]}]}

Where the source has a primary key, the order has to complete it, so no two rows tie. Where it has
none, two rows may tie, and covenant picks neither:

    select distinct ...                       the rows that tie, and are the same here, are one
    qualify rank() over (...) = 1             and all that win stay

Those that differ stand there twice, and the primary key of this table, which is the key of
`latest`, stops the build. `order` names columns of the source, or of this table where the source
has none of that name.
"""

from collections.abc import Iterator, Mapping
from typing import Any

from covenant import words
from covenant.contracts import ORDER, Column, ContractError, Table, is_sure_of_its_key
from covenant.keep import is_window
from covenant.sqlread import parsed
from covenant.sqltext import directed, quote

SHAPE = (
    "latest gives a key and an order, each a list of columns: "
    '"<column> [asc|desc] [nulls first|last]", or {column: <column>, ranking: '
    "[values, the best first]}"
)


def check(table: Table) -> None:
    """What the contract alone tells."""
    latest = table.custom("latest")
    if latest is None:
        return
    if (
        not isinstance(latest, dict)
        or set(latest) != {"key", "order"}
        or not all(isinstance(named, list) and named for named in latest.values())
        or not all(isinstance(name, str) for name in latest["key"])
        or not all(map(_is_order, latest["order"]))
    ):
        raise ContractError(SHAPE)


def _is_order(item: Any) -> bool:
    if isinstance(item, dict):
        ranks = item.get("ranking")
        return set(item) == {"column", "ranking"} and isinstance(ranks, list) and bool(ranks)
    return ORDER.fullmatch(str(item)) is not None


def names(latest: Mapping[str, Any]) -> list[str]:
    """The columns that the order names."""
    return [
        str(item["column"]) if isinstance(item, dict) else str(item).partition(" ")[0]
        for item in latest["order"]
    ]


def own_names(table: Table, source: Table) -> list[str]:
    """Those of them that this table joins or works out."""
    theirs = {c.name for c in source.columns}
    latest = table.custom("latest")
    return [name for name in names(latest) if name not in theirs] if latest else []


def may_tie(table: Table, source: Table) -> bool:
    """Whether only the build can tell that the order decides."""
    return table.custom("latest") is not None and not is_sure_of_its_key(source)


def sql(table: Table, source: Table) -> str:
    """The clause that keeps the winners."""
    latest = table.custom("latest")
    _check_empty(table, source)
    tie = may_tie(table, source)
    if tie:
        _check_told(table, source)
    else:
        plain = [str(i).partition(" ")[0] for i in latest["order"] if not isinstance(i, dict)]
        words.decides("latest", "order", [*latest["key"], *plain], source)
    key = ", ".join(f"src.{quote(source.column(name).name)}" for name in latest["key"])
    order = ", ".join(_ranked(item, table, source) for item in latest["order"])
    call = "rank" if tie else "row_number"
    return (
        f"qualify\n  {call}() over (\n    partition by {key}\n    order by\n      {order}\n  ) = 1"
    )


def _own(table: Table, name: str) -> Iterator[Column]:
    """The columns of this table that hold a part of the key as it is."""
    for column in table.columns:
        as_it_is = column.is_handed_on and column.custom("default") is None
        if as_it_is and column.source_field == name:
            yield column


def _filled(table: Table) -> set[str]:
    """The source's columns that each row the filter keeps has: `<column> is not null`, by itself or
    beside others with `and`."""
    tree = parsed(f"select 1 where {table.custom('filter') or 'true'}")
    left, found = [tree.get("where_clause")], set()
    while left:
        part = left.pop() or {}
        if part.get("type") == "CONJUNCTION_AND":
            left += part["children"]
        elif part.get("type") == "OPERATOR_IS_NOT_NULL":
            names = part["children"][0].get("column_names") or []
            if len(names) == 1 or names[:-1] == ["src"]:
                found.add(names[-1].lower())
    return found


def _check_empty(table: Table, source: Table) -> None:
    filled = _filled(table)
    for name in table.custom("latest")["key"]:
        said = any(column.may_be_empty for column in _own(table, name))
        if not (source.column(name).never_empty or said or name.lower() in filled):
            raise ContractError(
                f"latest would take all rows of {source.id} without {name} for one, and keep one. "
                f"Make {name} required there, leave them out with filter: {name} is not null, or "
                "say keyMayBeEmpty, and why, on the column of this table that holds it"
            )


def _check_told(table: Table, source: Table) -> None:
    """Two rows that tie are told by the primary key of this table."""
    key, held = table.custom("latest")["key"], {c.name for c in table.key}
    own = [{c.name for c in _own(table, name)} & held for name in key]
    if not all(own) or len(held) != len(key):
        raise ContractError(
            f"latest: {source.id} has no primary key that a build enforces, so its rows can tie. "
            f"The primary key of this table tells it: make that the columns that hold "
            f"{', '.join(key)}, and no other"
        )
    if table.severity("primaryKey") != "error":
        raise ContractError(
            f"latest: rows of {source.id} can tie, and only the primary key of this table tells "
            "it, which promises makes a warning. Take primaryKey out of promises"
        )


def _ranked(item: Any, table: Table, source: Table) -> str:
    name = names({"order": [item]})[0]
    column, sql = _ordering(name, table, source)
    if not isinstance(item, dict):
        return f"{sql} {directed(str(item).partition(' ')[2])}"
    where = f"latest: ranking of {name}"
    known = source.project.config.settings
    ranks = [words.fixed(value, column.kind, where, known) for value in item["ranking"]]
    if len(set(ranks)) != len(ranks):
        raise ContractError(f"{where} names a value twice")
    if column.enum:
        words.check_values(where, column, dict.fromkeys(item["ranking"]), closed=False)
    cases = " ".join(f"when {sql} = {value} then {n}" for n, value in enumerate(ranks, 1))
    return f"case {cases} else {len(ranks) + 1} end asc"


def _ordering(name: str, table: Table, source: Table) -> tuple[Column, str]:
    """The column that the order names, and its SQL."""
    if name not in own_names(table, source):
        return source.column(name), words.src(name)
    column = next((c for c in table.columns if c.name == name), None)
    if column is None:
        raise ContractError(f"latest: neither {source.id} nor this table has a column {name}")
    text = words.text(column)
    if text and is_window(text):
        raise ContractError(
            f"latest: {name} looks along the rows, and the order says which row stays. Work it "
            "out in a model before"
        )
    return column, quote(name)
