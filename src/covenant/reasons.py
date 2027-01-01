"""Why a value is missing: `reasonFor`, on the text column that holds the reason.

    - {name: cases, physicalType: BIGINT}
    - name: cases_why
      physicalType: VARCHAR
      enum: [{value: S, label: suppressed}, {value: U, label: unavailable}]
      customProperties: [{property: reasonFor, value: cases}]

In a contract of a publisher's text both read one cell: what is no value of `cases` stands in
`cases_why`. A later table that is made from `cases` takes `cases_why` too, or names it under
`leavesOut`, so that nobody takes a withheld figure for one that was never there. handed_on.py says
the word in that table by itself.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace

from covenant import joined
from covenant.contracts import READING, Column, ContractError, Table
from covenant.joins import Resolver
from covenant.readable import Query, columns_read
from covenant.stacked import parts
from covenant.words import HAS, rules

WORD = "reasonFor"


def _by_value(columns: Iterable[Column]) -> dict[str, Column]:
    """The column with the reason of each column that has one, by the name of the latter."""
    said = [(str(c.custom(WORD)), c) for c in columns if c.custom(WORD) is not None]
    return dict(said)


def in_one_cell(columns: list[Column]) -> list[Column]:
    """The columns of a publisher's text. A value and its reason know each other."""
    found, own = _by_value(columns), {c.name: c for c in columns}
    for name, reason in found.items():
        if name in own:  # check_said tells of any other
            codes = tuple(str(one.value).strip() for one in reason.enum)
            own[name] = replace(own[name], reasons=codes)
            own[reason.name] = replace(reason, explains=own[name])
    return [own[c.name] for c in columns]


# ------------------------------------------------------- what the contract says


def check_said(table: Table) -> None:
    """What one contract tells of its own columns."""
    found = _by_value(table.columns)
    for reason in (c for c in table.columns if c.custom(WORD) is not None):
        if why := _fault(table, reason, found):
            raise ContractError(f"{reason.name}: {WORD} {why}")


def _fault(table: Table, reason: Column, found: dict[str, Column]) -> str | None:
    name = str(reason.custom(WORD))
    of = next((c for c in table.columns if c.name == name), None)
    if of is None or of is reason or of.custom(WORD) is not None:
        return f"names another column of this table, one that holds a value, and {name} is none"
    if found[name] is not reason:
        return f"{name} is said by {found[name].name} too, and a missing value has one reason"
    if reason.kind != "VARCHAR":
        return f"is for a VARCHAR, which holds the publisher's code, and this is {reason.kind}"
    if filled := [c.name for c in (of, reason) if c.required or c.is_key]:
        return f"is for a value that may be missing, and {filled[0]} is required or a key"
    return _fault_of_text(reason, of) if table.reads_text else None


def _fault_of_text(reason: Column, of: Column) -> str | None:
    """Where both read the publisher's cell."""
    if idle := [name for name in ("sourceField", *READING) if reason.custom(name) is not None]:
        return (
            f"reads the cell of {of.name}, so {idle[0]} says nothing here. A reason in a field of "
            f"its own is a column as any other, with {WORD} in the first table after this one"
        )
    if of.custom("missingCodes") is not None:
        return f"says by its enum what is no {of.name}, so take missingCodes out of {of.name}"
    if of.kind == "BLOB":
        return f"is for a value that is read from text, and {of.name} is a BLOB"
    codes = [one.value for one in reason.enum]
    if not codes or any(not isinstance(c, str) or not c or c != c.strip() for c in codes):
        return (
            f"takes the codes that stand in the cell of {of.name} from its enum, each as the "
            "publisher writes it, in quotes and without blanks around it"
        )
    return None


# --------------------------------------------------- what a later table takes


@dataclass(frozen=True)
class _Taken:
    """What the columns of a table read of one other table, each name in small letters."""

    of: Table
    reads: dict[str, set[str]]
    whole: dict[str, str]  # a column, and the one that it holds as it is
    before: str = ""  # what stands before the name of a column: the join that reaches it


def check(table: Table, resolver: Resolver, query: Query | None) -> None:
    """Refuse a table that is made from a value and loses why one is missing."""
    left = {str(name).lower() for name in table.custom("leavesOut") or []}
    known = set[str]()
    for taken in _every(table, resolver, query):
        reasons = {v.lower(): r.name.lower() for v, r in _by_value(taken.of.columns).items()}
        known |= {taken.before + r for r in reasons.values()}
        if reasons:
            _check_taken(table, taken, reasons, left)
    if strange := sorted(name for name in left if "." in name and name not in known):
        raise ContractError(
            f"leavesOut: {strange[0]} is no column with the reason for a value that this table "
            "takes of a join"
        )


def _check_taken(table: Table, taken: _Taken, reasons: dict[str, str], left: set[str]) -> None:
    for column in table.columns:
        for name in sorted(taken.reads[column.name] & reasons.keys()):
            of, is_whole = f"{taken.of.id}.{name}", taken.whole.get(column.name) == name
            _check_known_only(column, name, of)
            _check_no_default(column, is_whole, of)
            given_up = taken.before + reasons[name] in left or column.custom("measure")
            if given_up or reasons[name] in _beside(table, column, taken, is_whole):
                continue
            reason, said = reasons[name], f", with {WORD}: {column.name}" if is_whole else ""
            raise ContractError(
                f"{column.name} is made from {of}, and {reason} there says why one is missing. "
                f"Take {reason} too{said}, or name {taken.before}{reason} under leavesOut"
            )


def _beside(table: Table, column: Column, taken: _Taken, is_whole: bool) -> set[str]:
    """Where the reason has to be read: in the one column that explains this, if it holds the value
    as it is, and anywhere in the table if it is worked out of it."""
    if not is_whole:
        return set[str]().union(*taken.reads.values())
    own = _by_value(table.columns).get(column.name)
    return taken.reads[own.name] if own else set()


def _check_known_only(column: Column, name: str, of: str) -> None:
    """A figure over values of which some are missing says that it is of the known ones. A count of
    them is by its name, and what `where` names is no figure."""
    given = column.custom("measure")
    if given:
        figure = next((str(given[f]) for f in given if f not in ("where", "by", "at")), "")
        is_of = figure.lower() == name and "count" not in given
        if is_of and (HAS, name) not in [(how, one.lower()) for how, one in rules(given)]:
            raise ContractError(
                f"{column.name}: a value of {of} may be withheld, and this figure passes over it. "
                f"Say that it is of the known ones alone: where: [has {figure}]"
            )


def _check_no_default(column: Column, is_whole: bool, of: str) -> None:
    if is_whole and column.custom("default") is not None:
        raise ContractError(
            f"{column.name}: a value of {of} may be withheld, and default would put another in "
            "its place. Leave it missing, and its reason beside it"
        )


def _every(table: Table, resolver: Resolver, query: Query | None) -> Iterator[_Taken]:
    if table.stacked is not None:
        for part in parts(table, resolver.model):
            if not _by_value(part.source.columns):
                continue
            reads = {name: columns_read(table, sql) for name, sql in part.columns.items()}
            yield _Taken(part.source, reads, part.whole)
        return
    source = resolver.model(str(table.source))
    if _by_value(source.columns):
        yield _of_source(table, source, query)
    yield from _of_joins(table, resolver)


def _of_source(table: Table, source: Table, query: Query | None) -> _Taken:
    there = {c.name.lower() for c in source.columns}
    # Of a history no SQL is read: each column is the source's, or is made by covenant.
    reads = {
        c.name: columns_read(table, query.selects[c.name]) if query else set[str]()
        for c in table.columns
    }
    whole = {}
    for column in table.columns:
        field = column.source_field.lower()
        if column.is_handed_on and column.custom("from") is None and field in there:
            whole[column.name] = field
        if column.name in whole or column.custom("mapped") is not None:
            reads[column.name] |= {field}
    return _Taken(source, reads, whole)


def _of_joins(table: Table, resolver: Resolver) -> Iterator[_Taken]:
    """What is taken of each join, and of each table that a declared key reaches."""
    named, whole, read = joined.models(table), {}, {}
    for column in table.columns:
        asked = [name.lower() for name in joined.read_by(table, column)]
        given = column.custom("default")
        listed = given if isinstance(given, list) else [given]
        asked += [str(p["from"]).lower() for p in listed if isinstance(p, dict) and "from" in p]
        if taken := column.custom("from"):
            whole[column.name] = str(taken).lower()
            asked.append(str(taken).lower())
        read[column.name] = asked
    models = {one.lower(): model for one, model in named.items()}
    for join in sorted({name.split(".", 1)[0] for asked in read.values() for name in asked}):
        before = f"{join}."
        yield _Taken(
            resolver.model(models.get(join, join)),
            {
                c: {n.removeprefix(before) for n in a if n.startswith(before)}
                for c, a in read.items()
            },
            {c: n.removeprefix(before) for c, n in whole.items() if n.startswith(before)},
            before,
        )
