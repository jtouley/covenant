"""Columns that take the `last` or the `first` value by one order take it from one row.

    status: measure: {last: status, by: [updated_at]}
    amount: measure: {last: amount, by: [updated_at]}

Where rows tie in `by`, each column's own SQL ends the order with its own value (words.py), so the
two could come from two rows. So the model asks of each group whether the rows at that end differ
in what is taken, and stops the build where they do. Rows that tie and agree give one answer
whichever is taken. An order that holds the source's whole primary key can't tie, and asks nothing.

Columns belong together where `last` or `first`, `by` and `where` are the same. With another
`where`, as `has price` is, a column is of other rows and may rightly come from another one.
"""

from collections.abc import Iterator

from covenant import roads, words
from covenant.contracts import Column, Table, is_sure_of_its_key
from covenant.sqltext import literal

ENDS = ("last", "first")
# Of one figure, order and `where`: the columns of the table, and the source's that they take.
Group = tuple[str, tuple[str, ...], tuple[str, ...], list[Column], list[str]]


def _together(table: Table, source: Table) -> Iterator[Group]:
    """The groups in which two rows could give two columns their values."""
    grain = table.custom("grain")
    if grain is None:
        return
    # One value in all rows of a group, so it parts no two of them.
    own = [c for c in table.columns if c.name in grain]
    whole = {source.column(c.source_field).name for c in own if roads.is_taken_whole(c, source)}
    key = {c.name for c in source.key} if is_sure_of_its_key(source) else set()
    found: dict[tuple[str, tuple[str, ...], tuple[str, ...]], list[Column]] = {}
    for column in table.columns:
        given = column.custom("measure")
        if not isinstance(given, dict) or not (figure := next((e for e in ENDS if e in given), "")):
            continue
        by = tuple(source.column(name).name for name in given["by"])
        # `has` of a column that is never empty leaves no row out.
        vacuous = {f"{words.src(c.name)} is not null" for c in source.columns if c.never_empty}
        asked = set(words.asked_where(column.name, given)) - vacuous
        found.setdefault((figure, by, tuple(sorted(asked))), []).append(column)
    for (figure, by, where), columns in found.items():
        if key and key <= {*by, *whole}:
            continue
        names = (source.column(c.custom("measure")[figure]).name for c in columns)
        taken = [name for name in dict.fromkeys(names) if name not in {*by, *whole}]
        if len(taken) > 1:
            yield figure, by, where, columns, taken


def asks(table: Table, source: Table) -> bool:
    """Whether the model of a table stops on rows that tie."""
    return any(True for _ in _together(table, source))


def cases(table: Table, source: Table) -> list[str]:
    """For each such group of columns, `when <its rows tie and differ> then error(...)`."""
    return [_case(table, source, group) for group in _together(table, source)]


def _case(table: Table, source: Table, group: Group) -> str:
    figure, by, where, columns, taken = group
    value = f"row({', '.join(map(words.src, taken))})"
    order = ", ".join(f"{words.src(name)} asc" for name in by)
    only = f" filter (where {' and '.join(where)})" if where else ""
    # The two ends of the rows that tie, by all that is taken: one where they agree.
    one, other = (
        f"{figure}({value} order by {order}, {value} {way}){only}"
        for way in ("asc nulls last", "desc nulls first")
    )
    said = _said(table, source, group)
    return f"when {one}\n      is distinct from {other}\n      then error({said})"


def _said(table: Table, source: Table, group: Group) -> str:
    figure, by, _, columns, taken = group
    grain = [c.name for c in table.columns if c.name in table.custom("grain")]
    of_one = f" of one {', '.join(grain)}" if grain else ""
    missing = [c.name for c in source.key if c.name not in by]
    such = f", such as {', '.join(missing)}" if missing else ""
    return literal(
        f"{table.id}: {' and '.join(c.name for c in columns)} take the {figure} row by "
        f"{', '.join(by)}. Rows of {source.id}{of_one} tie there and differ in "
        f"{', '.join(taken)}, so no one row is the {figure}. Add to by a column that says "
        f"which is {figure}{such}."
    )
