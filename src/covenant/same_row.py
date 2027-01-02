"""Columns that take the `last` or the `first` value by one order take it from one row.

    status: measure: {last: status, by: [updated_at]}
    amount: measure: {last: amount, by: [updated_at]}

Where rows tie in `by`, each column's own SQL ends the order with its own value (words.py), so the
two could come from two rows. So the model asks each group, and stops the build:

- of columns with one `where`: where the rows at that end differ in what is taken;
- of columns with another `where` each, as `has` of itself: where no order of the rows that tie,
  the same for all columns, gives each the value it takes. Rows that fill each other's gaps do.

An order that holds the source's whole primary key can't tie, and asks nothing.
"""

from collections.abc import Iterator
from dataclasses import dataclass

from covenant import roads, words
from covenant.contracts import Column, Table, is_sure_of_its_key
from covenant.sqltext import literal

ENDS = ("last", "first")


@dataclass(frozen=True)
class _Taken:
    """A column, the source's column that it takes, and what its `where` asks."""

    column: Column
    of: str
    where: tuple[str, ...]

    @property
    def only(self) -> str:
        return f" filter (where {' and '.join(self.where)})" if self.where else ""


@dataclass(frozen=True)
class _Group:
    """Columns of one figure and order, in which two rows could give them their values."""

    figure: str
    by: tuple[str, ...]
    taken: tuple[_Taken, ...]

    @property
    def order(self) -> str:
        return ", ".join(f"{words.src(name)} asc" for name in self.by)


def _by_order(table: Table, source: Table) -> Iterator[_Group]:
    """The columns of each figure and order that a tie could part."""
    grain = table.custom("grain")
    if grain is None:
        return
    # One value in all rows of a group, so it parts no two of them.
    own = [c for c in table.columns if c.name in grain]
    whole = {source.column(c.source_field).name for c in own if roads.is_taken_whole(c, source)}
    key = {c.name for c in source.key} if is_sure_of_its_key(source) else set()
    # `has` of a column that is never empty leaves no row out.
    vacuous = {f"{words.src(c.name)} is not null" for c in source.columns if c.never_empty}
    found: dict[tuple[str, tuple[str, ...]], list[_Taken]] = {}
    for column in table.columns:
        given = column.custom("measure")
        if not isinstance(given, dict) or not (figure := next((e for e in ENDS if e in given), "")):
            continue
        by = tuple(source.column(name).name for name in given["by"])
        of = source.column(given[figure]).name
        asked = set(words.asked_where(column.name, given)) - vacuous
        # A column that the order or the grain holds is the same in all rows that tie.
        if not (key and key <= {*by, *whole}) and of not in {*by, *whole}:
            found.setdefault((figure, by), []).append(_Taken(column, of, tuple(sorted(asked))))
    for (figure, by), taken in found.items():
        yield _Group(figure, by, tuple(taken))


def _alike(group: _Group) -> Iterator[_Group]:
    """Its columns of one `where` that take more than one column of the source."""
    found: dict[tuple[str, ...], list[_Taken]] = {}
    for one in group.taken:
        found.setdefault(one.where, []).append(one)
    for taken in found.values():
        if len({one.of for one in taken}) > 1:
            yield _Group(group.figure, group.by, tuple(taken))


def _apart(group: _Group) -> bool:
    return len({one.where for one in group.taken}) > 1


def asks(table: Table, source: Table) -> bool:
    """Whether the model of a table stops on rows that tie."""
    return any(_apart(g) or any(_alike(g)) for g in _by_order(table, source))


def cases(table: Table, source: Table) -> list[str]:
    """`when <rows tie so that no one row is taken> then error(...)`, for each such question."""
    found = []
    for group in _by_order(table, source):
        found += [_differ(table, source, alike) for alike in _alike(group)]
        if _apart(group):
            found.append(_no_order(table, source, group))
    return found


def _differ(table: Table, source: Table, group: _Group) -> str:
    """The two ends of the rows that tie, by all that is taken: one where they agree."""
    names = list(dict.fromkeys(one.of for one in group.taken))
    value = f"row({', '.join(map(words.src, names))})"
    one, other = (
        f"{group.figure}({value} order by {group.order}, {value} {way}){group.taken[0].only}"
        for way in ("asc nulls last", "desc nulls first")
    )
    why = f"tie there and differ in {', '.join(names)}, so no one row is the {group.figure}"
    return (
        f"when {one}\n      is distinct from {other}\n      "
        f"then error({_said(table, source, group, why)})"
    )


def _no_order(table: Table, source: Table, group: _Group) -> str:
    """Three orders of the rows that tie, each the same for all columns: one where a row that
    holds all that is taken comes at the end, and two where a row with a gap does, so that the
    others fill it. Where none gives each column its value, the values may stand in no row. That
    finds every such row of two columns; of three or more it can stop where another order would
    have done.

    Each aggregate stands once and ends its order with what it takes, as the SQL gate asks of the
    rest of the model. `row(x), x` orders as `x` does, and is not the order of the column's own."""
    taken = list(dict.fromkeys((one.of, one.where, one.only) for one in group.taken))
    # Empty where `where` leaves the row out, which is a gap; a row that holds nothing is not.
    held = [
        f"case when {' and '.join(where)} then row({words.src(of)}) end"
        if where
        else f"row({words.src(of)})"
        for of, where, _ in taken
    ]
    gaps_lose, gaps_win = ("first", "last") if group.figure == "last" else ("last", "first")

    def values(between: list[str]) -> str:
        each = (
            f"{group.figure}({words.src(of)} order by {group.order}, {tied}, "
            f"{words.src(of)} asc){only}"
            for (of, _, only), tied in zip(taken, between, strict=True)
        )
        return f"row({', '.join(each)})"

    own = values([f"row({words.src(of)}) asc" for of, _, _ in taken])
    given = []
    for keys, nulls in ((held, gaps_lose), (held, gaps_win), (held[::-1], gaps_win)):
        tied = ", ".join(f"{key} asc nulls {nulls}" for key in keys)
        given.append(values([tied] * len(taken)))
    orders = ", ".join(given)
    why = (
        "tie there, and no one of them holds the values that these would take together, each "
        "with its own where"
    )
    return (
        f"when not list_contains([{orders}], {own})\n      "
        f"then error({_said(table, source, group, why)})"
    )


def _said(table: Table, source: Table, group: _Group, why: str) -> str:
    grain = [c.name for c in table.columns if c.name in table.custom("grain")]
    of_one = f" of one {', '.join(grain)}" if grain else ""
    missing = [c.name for c in source.key if c.name not in group.by]
    such = f", such as {', '.join(missing)}" if missing else ""
    return literal(
        f"{table.id}: {' and '.join(one.column.name for one in group.taken)} take the "
        f"{group.figure} row by {', '.join(group.by)}. Rows of {source.id}{of_one} {why}. Add "
        f"to by a column that says which is {group.figure}{such}."
    )
