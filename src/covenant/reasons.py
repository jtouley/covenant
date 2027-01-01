"""Why a value is missing: `reasonFor`, on the text column that holds the reason.

    - {name: cases, physicalType: BIGINT}
    - name: cases_why
      physicalType: VARCHAR
      enum: [{value: S, label: suppressed}, {value: U, label: unavailable}]
      customProperties: [{property: reasonFor, value: cases}]

In a contract of a publisher's text both read one cell: what is no value of `cases` stands in
`cases_why`. A later table that is made from `cases` takes `cases_why` too, or names it under
`leavesOut`, so that nobody takes a withheld figure for one that was never there. handed_on.py
says the word by itself where both are taken as they are. What a table works out of such a
value takes the reason beside it, and says one of two things: it may be missing with that reason,
so the word names it too (`reasonFor: [cases, rate]`), or it is `required: true` and never
missing. A count, and a measure that says `has`, are of the known values: what is made from them
asks nothing.
"""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace

from covenant import joined, readable
from covenant.contracts import READING, Column, ContractError, Table
from covenant.joins import Resolver
from covenant.readable import Query
from covenant.settings import asked_of_dbt
from covenant.sqlread import parsed
from covenant.sqltree import walk
from covenant.stacked import parts
from covenant.words import HAS, rules

WORD = "reasonFor"
_ASKS_IF_THERE = ("OPERATOR_IS_NULL", "OPERATOR_IS_NOT_NULL")


def _by_value(columns: Iterable[Column]) -> dict[str, list[Column]]:
    """The columns with the reasons of each column that has one, by the name of the latter. What is
    worked out of two values can be missing for either."""
    found: dict[str, list[Column]] = {}
    for column in columns:
        for of in column.reason_for:
            found.setdefault(of, []).append(column)
    return found


def in_one_cell(columns: list[Column]) -> list[Column]:
    """The columns of a publisher's text. A value and its reason know each other."""
    found, own = _by_value(columns), {c.name: c for c in columns}
    for name, (reason, *_) in found.items():
        if name in own:  # check_said tells of any other, and of a second reason
            codes = tuple(str(one.value).strip() for one in reason.enum)
            own[name] = replace(own[name], reasons=codes)
            own[reason.name] = replace(reason, explains=own[name])
    return [own[c.name] for c in columns]


# ------------------------------------------------------- what the contract says


def check_said(table: Table) -> None:
    """What one contract tells of its own columns."""
    found = _by_value(table.columns)
    for reason in (c for c in table.columns if c.custom(WORD) is not None):
        if not reason.reason_for:
            raise ContractError(f"{reason.name}: {WORD} names a column, or a list of them")
        for name in reason.reason_for:
            if why := _fault(table, reason, name, found[name]):
                raise ContractError(f"{reason.name}: {WORD} {why}")


def _fault(table: Table, reason: Column, name: str, said: list[Column]) -> str | None:
    of = next((c for c in table.columns if c.name == name), None)
    if of is None or of is reason or of.custom(WORD) is not None:
        return f"names another column of this table, one that holds a value, and {name} is none"
    if reason.kind != "VARCHAR":
        return f"is for a VARCHAR, which holds the publisher's code, and this is {reason.kind}"
    if filled := [c.name for c in (of, reason) if c.required or c.is_key]:
        return f"is for a value that may be missing, and {filled[0]} is required or a key"
    if not table.reads_text:
        return None
    if len(reason.reason_for) > 1 or len(said) > 1:
        return f"is of one value here, and of {name} once: both read one cell"
    return _fault_of_text(reason, of)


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
    flags = {str(word).lower() for words in of.flags.values() for word in words}
    if of.kind == "BOOLEAN" and (both := [c for c in codes if c.lower() in flags]):
        return f"has {both[0]} in its enum, which is a value of {of.name} by its booleanValues"
    return None


# --------------------------------------------------- what a later table takes


@dataclass(frozen=True)
class _Taken:
    """What the columns of a table read of one other table, each name in small letters."""

    of: Table
    reads: dict[str, set[str]]
    whole: dict[str, str]  # a column, and the one that it holds as it is
    before: str = ""  # what stands before the name of a column: the join that reaches it
    keys: dict[str, set[str]] = field(default_factory=dict)  # what a column finds its row by

    def of_any_kind(self, column: str) -> set[str]:
        """What a column reads the value of, or finds its row by."""
        return self.reads[column] | self.keys.get(column, set())


def check(table: Table, resolver: Resolver, query: Query | None) -> None:
    """Refuse a table that is made from a value and loses why one is missing."""
    left = {str(name).lower() for name in table.custom("leavesOut") or []}
    known = set[str]()
    if table.stacked is None:
        known |= {c.name.lower() for c in resolver.model(str(table.source)).columns}
    for taken in _every(table, resolver, query):
        reasons = {
            value.lower(): [one.name.lower() for one in said]
            for value, said in _by_value(taken.of.columns).items()
        }
        known |= {taken.before + one for said in reasons.values() for one in said}
        if reasons:
            _check_taken(table, taken, reasons, left)
    if strange := sorted(name for name in left if "." in name and name not in known):
        raise ContractError(
            f"leavesOut: {strange[0]} is no column with the reason for a value that this table "
            "takes of a join"
        )


def _check_taken(
    table: Table, taken: _Taken, reasons: dict[str, list[str]], left: set[str]
) -> None:
    beside = {
        name: set[str]().union(*(taken.reads[one.name] for one in said))
        for name, said in _by_value(table.columns).items()
    }
    held = set(taken.whole.values()).union(*beside.values())  # the reasons that are taken
    out_of_it = {one.removeprefix(taken.before) for one in left if one.startswith(taken.before)}
    for column in table.columns:
        _check_values(column, taken, reasons)
        worked_out = column.name not in taken.whole or column.custom("default") is not None
        there = beside.get(column.name, set()) | out_of_it
        if worked_out and column.never_empty:
            there = there | held
        for name in sorted(taken.of_any_kind(column.name) & reasons.keys()):
            missed = [one for one in reasons[name] if one not in there]
            if missed and not column.custom("measure"):
                raise ContractError(_lost(table, column, taken, name, missed[0], worked_out))


def _check_values(column: Column, taken: _Taken, reasons: dict[str, list[str]]) -> None:
    """What a column may not do with a value that it reads. What it finds a row by is none."""
    for name in sorted(taken.reads[column.name] & reasons.keys()):
        of = f"{taken.of.id}.{name}"
        _check_known_only(column, name, of)
        is_whole = taken.whole.get(column.name) == name and not column.never_empty
        _check_no_default(column, is_whole, of)


def _lost(
    table: Table, column: Column, taken: _Taken, name: str, reason: str, worked_out: bool
) -> str:
    """The ways to keep the reason for `name`, a value that the column reads."""
    it, value, why = column.name, taken.before + name, taken.before + reason
    said = f"{it} is made from {taken.of.id}.{name}, and {reason} there says why one is missing. "
    if worked_out and column.never_empty:
        said += f"Take {reason} too: {it} is required, so nothing more is asked of it"
    else:
        said += f"Take {reason} too, with {it} under its {WORD}"
        if worked_out:
            said += f", or say required: true on {it} if it is never missing"
    said += "" if table.custom("history") else f", or name {why} under leavesOut"
    if worked_out and not column.never_empty:
        said += (
            f". Where only some withheld values leave {it} missing, as with `and`, `or` and "
            f"`coalesce`, give it a reason of its own, `case when {it} is null then {why} end` "
            f"under {WORD}: {it}, or leave it missing with each of them, `case when {value} is "
            f"not null then ... end`, under {WORD}"
        )
    if _asked_in_where(table, value):
        said += f". A measure asks for {value} in its where: say [{value}, has {value}] there"
    return said


def _asked_in_where(table: Table, value: str) -> bool:
    """Whether the `where` of a measure asks what a value is, and not only whether there is one."""
    asked = (rule for c in table.columns for rule in rules(c.custom("measure") or {}))
    found = {how for how, name in asked if name.lower() == value}
    return bool(found) and HAS not in found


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
    """A fixed value would stand where a withheld one is, also behind what is worked out of it. A
    count of the known ones is never missing. Of a required column, another column may stand in."""
    given = column.custom("default")
    parts = given if isinstance(given, list) else [given]
    fixed = given is not None and (is_whole or not all(isinstance(p, dict) for p in parts))
    if fixed and "count" not in (column.custom("measure") or {}):
        raise ContractError(
            f"{column.name}: a value of {of} may be withheld, and default would put another in "
            "its place. Leave it missing, and its reason beside it"
        )


def _every(table: Table, resolver: Resolver, query: Query | None) -> Iterator[_Taken]:
    if table.stacked is not None:
        for part in parts(table, resolver.model):
            if not _by_value(part.source.columns):
                continue
            there = {c.name.lower() for c in part.source.columns}
            reads = {name: _values_read(table, there, sql) for name, sql in part.columns.items()}
            yield _Taken(part.source, reads, part.whole)
        return
    source = resolver.model(str(table.source))
    if _by_value(source.columns):
        yield _of_source(table, source, query)
    yield from _of_joins(table, source, resolver)


def _values_read(table: Table, theirs: set[str], sql: str) -> set[str]:
    """Which of these columns, each in small letters, the SQL reads the value of: not those of which
    it only asks whether they have one. What takes the whole row, as `src` by itself and a star do,
    reads each."""
    text = table.project.rules.rendered(asked_of_dbt(sql, table.project.config.settings))
    found, idle = set[str](), set[int]()
    for part in walk(parsed(f"select {text}")):
        if part.get("type") in _ASKS_IF_THERE:
            idle |= {id(one) for one in part.get("children") or ()}
        if part.get("class") == "STAR":
            return theirs
        named = [str(one).lower() for one in part.get("column_names") or ()]
        if named == ["src"] and "src" not in theirs:
            return theirs
        if named and id(part) not in idle:
            found.add(_column_named(named))
    return found & theirs


def _column_named(named: list[str]) -> str:
    """The column of a name in parts: its table stands before it, a field of an object behind."""
    return named[1] if named[0] == "src" and len(named) > 1 else named[0]


def _own_reads(table: Table, source: Table, column: Column) -> list[str]:
    """The columns of its own table whose values a column reads."""
    found = readable.read_by(column, table, source)
    if not found or not (text := column.custom("expression")):
        return found
    own = {c.name.lower() for c in table.columns}
    values = _values_read(table, own, str(text))
    return [name for name in found if name.lower() in values]


def _passed_on(column: Column, read: set[str]) -> set[str]:
    """What is made from a column reads of it in turn. Nothing of one that is never missing, or of a
    count, and of a measure not what it says `has` of: those are said to be of the known ones."""
    given = column.custom("measure") or {}
    if column.never_empty or "count" in given:
        return set()
    return read - {name.lower() for how, name in rules(given) if how == HAS}


def _through(table: Table, source: Table, reads: dict[str, set[str]]) -> dict[str, set[str]]:
    """The same with what each column reads by way of another column of its own table."""
    if table.custom("history"):
        return reads
    own = {c.name: _own_reads(table, source, c) for c in table.columns}
    columns = {c.name: c for c in table.columns}
    found = {name: set(read) for name, read in reads.items()}
    for _ in own:  # as many steps as a way can have
        for name, by in own.items():
            theirs = (_passed_on(columns[one], found[one]) for one in by)
            found[name] = found[name].union(*theirs)
    return found


def _joined(table: Table, column: Column) -> list[tuple[str, str | None]]:
    """Each `join.column` that a column reads, in small letters, with the `via` that it says."""
    found: list[tuple[str, str | None]]
    found = [(name.lower(), None) for name in joined.read_by(table, column)]
    given = column.custom("default")
    for part in given if isinstance(given, list) else [given]:
        if isinstance(part, dict) and "from" in part:
            found.append((str(part["from"]).lower(), part.get("via")))
    if taken := column.custom("from"):
        found.append((str(taken).lower(), column.custom("via")))
    return found


def _found_by(table: Table, source: Table, column: Column, query: Query | None) -> set[str]:
    """The columns of the source that a column finds a row of another model by: of a join that it
    reads, and of `matching`. Where one is withheld, no row is found."""
    there = {c.name.lower() for c in source.columns}
    found = set[str]()
    if query is not None:
        for name, via in _joined(table, column):
            for sql in query.keys.get((name.split(".", 1)[0], via), ()):
                found |= _values_read(table, there, sql)
    if isinstance(matched := column.custom("matching"), dict):
        on = matched.get("on")
        keys = on.values() if isinstance(on, dict) else ()
        found |= {key.lower() for key in keys if isinstance(key, str)} & there
    return found


def _of_source(table: Table, source: Table, query: Query | None) -> _Taken:
    there = {c.name.lower() for c in source.columns}
    reads, whole, keys = {}, {}, {}
    for column in table.columns:
        # Of a history no SQL is read: each column is the source's, or is made by covenant.
        asked = [query.selects[column.name], query.made.get(column.name, "")] if query else []
        read = [_values_read(table, there, sql) for sql in asked if sql]
        field_ = column.source_field.lower()
        if column.is_handed_on and column.custom("from") is None and field_ in there:
            whole[column.name] = field_
        if column.name in whole or column.custom("mapped") is not None:
            read.append({field_})
        reads[column.name] = set[str]().union(*read)
        keys[column.name] = _found_by(table, source, column, query)
    reads, keys = _through(table, source, reads), _through(table, source, keys)
    return _Taken(source, reads, whole, keys=keys)


def _of_joins(table: Table, source: Table, resolver: Resolver) -> Iterator[_Taken]:
    """What is taken of each join, and of each table that a declared key reaches."""
    named, whole, read = joined.models(table), {}, {}
    for column in table.columns:
        read[column.name] = {name for name, _ in _joined(table, column)}
        if taken := column.custom("from"):
            whole[column.name] = str(taken).lower()
    read = _through(table, source, read)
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
