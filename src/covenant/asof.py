"""`asofJoin`: each row takes the nearest row of another model before or after a date.

    asofJoin: {model: int_connectors, equal: [roaster_id], before: run_date, key: probed_on}

    after           the first later one         on_or_after     that day's, or the first later one
    before          the last earlier one        on_or_before    that day's, or the last earlier one

`unmatched: keep` leaves the columns of a row that finds none empty, and is the default.
`unmatched: drop` leaves that row out. `on_or_after` says which: a row that waits for the next
file is often no row yet. `equal: []` is for a model with one row for each date.

`key` is a date, or any value that has an order, such as the first address of a range. With `equal`
it holds the other model's whole primary key, or a column there that is `unique` and required: so a
row finds one or none.

A table that takes the nearest row more than once names each join, under `joins`:

    joins:
      opening: {model: int_ranges, equal: [], on_or_before: last_page, key: first_page}
      closing: {model: int_ranges, equal: [], after: first_page, key: last_page}
"""

from typing import Any

from covenant.contracts import ContractError, Table, one_row_per_key

# How the row's date compares with the key. DuckDB takes the nearest row that fits.
WAYS = {"after": " < ", "on_or_after": " <= ", "before": " > ", "on_or_before": " >= "}
UNMATCHED = ("keep", "drop")
SHAPE = (
    "asofJoin is {model: <model>, equal: [columns], key: <its date>} with one of "
    f"{', '.join(WAYS)}: <the source's date>, and unmatched: keep or drop for a row that finds none"
)


def check(table: Table) -> None:
    """What the contract alone tells."""
    asof = table.custom("asofJoin")
    if asof is not None:
        check_shape(asof, "asofJoin")


def is_one(join: Any) -> bool:
    """Whether a join of `joins` asks for the nearest row, and not for the one of a key."""
    return isinstance(join, dict) and "on" not in join and not {*join}.isdisjoint(WAYS)


def check_shape(asof: Any, where: str) -> None:
    """`where` is the word that holds it, for the message."""
    ways = {*asof} & {*WAYS} if isinstance(asof, dict) else set()
    if (
        len(ways) != 1
        or set(asof) - ways - {"unmatched"} != {"model", "equal", "key"}
        or not isinstance(asof["equal"], list)
        or not all(isinstance(asof[one], str) for one in ("model", "key", *ways))
        or asof.get("unmatched", "keep") not in UNMATCHED
    ):
        raise ContractError(SHAPE if where == "asofJoin" else f"{where}: {SHAPE}")
    if "on_or_after" in asof and "unmatched" not in asof:
        raise ContractError(
            f"{where}: on_or_after says what becomes of a row that finds none. unmatched: drop "
            "leaves it out until there is one to take, and unmatched: keep keeps it with nothing "
            "taken"
            + (
                ". Up to v0.4 covenant left it out: `covenant lint --fix contracts` puts drop"
                if where == "asofJoin"
                else ""
            )
        )


def kind(asof: dict[str, Any]) -> tuple[str, str]:
    """The join, and how the source's date compares with the target's key."""
    (way,) = {*asof} & {*WAYS}
    return "asof join" if asof.get("unmatched") == "drop" else "asof left join", WAYS[way]


def pairs(
    asof: dict[str, Any], source: Table, target: Table, where: str = "asofJoin"
) -> list[tuple[str, str]]:
    """Equal-column pairs, plus (date, key) last."""
    (way,) = {*asof} & {*WAYS}
    found = [*((c, c) for c in asof["equal"]), (asof[way], asof["key"])]
    for own, to in found:
        if source.column(own).kind != target.column(to).kind:
            raise ContractError(
                f"{where} compares {source.id}.{own}, a {source.column(own).kind}, with "
                f"{target.id}.{to}, a {target.column(to).kind}; give both one type"
            )
    key, used = {c.name for c in target.key}, {to for _, to in found}
    if _by_a_unique_column(target, used):
        return found
    if not key or not key <= used:
        missing = ", ".join(sorted(key - used)) or "it declares none"
        raise ContractError(
            f"{where} takes one row of {target.id} by its whole primary key, in equal and key "
            f"(missing: {missing}), or by a column there that is unique and required"
        )
    one_row_per_key(target)
    return found


def _by_a_unique_column(target: Table, used: set[str]) -> bool:
    """Whether two rows can't tie, as the target's contract promises that of one column by itself.
    A promise that only warns is none, and neither is one of a file that no test reads."""
    return not target.is_read_from_files and any(
        c.unique and c.never_empty and c.severity("unique") == "error"
        for c in target.columns
        if c.name in used
    )
