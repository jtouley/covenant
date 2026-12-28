"""`asofJoin`: each row takes the nearest row of another model before or after a date.

    asofJoin: {model: int_connectors, equal: [roaster_id], before: run_date, key: probed_on}

    after           the first later one         on_or_after     that day's, or the first later one
    before          the last earlier one        on_or_before    that day's, or the last earlier one

`unmatched: keep` leaves the columns of a row that finds none empty, and is the default.
`unmatched: drop` leaves that row out. `on_or_after` says which: a row that waits for the next
file is often no row yet. `equal: []` is for a model with one row for each date.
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
    if asof is None:
        return
    ways = {*asof} & {*WAYS} if isinstance(asof, dict) else set()
    if (
        len(ways) != 1
        or set(asof) - ways - {"unmatched"} != {"model", "equal", "key"}
        or not isinstance(asof["equal"], list)
        or not all(isinstance(asof[one], str) for one in ("model", "key", *ways))
        or asof.get("unmatched", "keep") not in UNMATCHED
    ):
        raise ContractError(SHAPE)
    if "on_or_after" in asof and "unmatched" not in asof:
        raise ContractError(
            "asofJoin: on_or_after says what becomes of a row that finds none. unmatched: drop "
            "leaves it out until there is one to take, as covenant did up to v0.4, and unmatched: "
            "keep keeps it with nothing taken. `covenant lint --fix contracts` puts drop"
        )


def kind(asof: dict[str, Any]) -> tuple[str, str]:
    """The join, and how the source's date compares with the target's key."""
    (way,) = {*asof} & {*WAYS}
    return "asof join" if asof.get("unmatched") == "drop" else "asof left join", WAYS[way]


def pairs(table: Table, source: Table, target: Table) -> list[tuple[str, str]]:
    """Equal-column pairs, plus (date, key) last."""
    asof = table.custom("asofJoin")
    (way,) = {*asof} & {*WAYS}
    found = [*((c, c) for c in asof["equal"]), (asof[way], asof["key"])]
    for own, to in found:
        if source.column(own).kind != target.column(to).kind:
            raise ContractError(
                f"asofJoin compares {source.id}.{own}, a {source.column(own).kind}, with "
                f"{target.id}.{to}, a {target.column(to).kind}; give both one type"
            )
    key, used = {c.name for c in target.key}, {to for _, to in found}
    if not key or not key <= used:
        missing = ", ".join(sorted(key - used)) or "it declares none"
        raise ContractError(
            f"asofJoin takes one row of {target.id} by its whole primary key, in equal and key "
            f"(missing: {missing})"
        )
    one_row_per_key(target)
    return found
