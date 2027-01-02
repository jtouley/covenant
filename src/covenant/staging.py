"""Typed reads of the publisher's text, and a list of what they could not read.

Every value is read with TRY_CAST, so one bad cell never stops dbt with a bare cast error: the
cell is empty, the row is kept, and problem_select lists it (column, reason, value as sent,
file). generate.py writes the typed reads into each staging model and quality.py makes the list
an error-severity check, so an unreadable value holds the build instead of becoming an empty
cell in a mart.

From QuantFlux's staging.py, itself ported from health-data-registry's.
"""

import re
from collections.abc import Collection, Mapping, Sequence

import duckdb
from duckdb.sqltypes import DuckDBPyType

from covenant.column_types import is_number
from covenant.contracts import Column, Table
from covenant.sqltext import literal, quote
from covenant.written import FINEST, UTC, clock, pattern

_ISO_DATE = "%Y-%m-%d"
_ZONED = ":[0-9.]+ ?([-+][0-9:]+|[A-Za-z].*)$"
# Text these types always read, asked first: a cast to a wide DECIMAL is far slower.
_PLAIN = {
    "BIGINT": "[0-9]{1,18}",
    "DOUBLE": "[0-9]{1,18}([.][0-9]+)?",
    "DECIMAL(38,6)": "[0-9]{1,18}([.][0-9]+)?",
}
# DuckDB reads text into a DECIMAL wider than 18 digits about 60 times slower than into
# DECIMAL(18, 6), to the same values. So plain amounts that fit the narrow type go through it.
_WIDE, _NARROW = "DECIMAL(38,6)", "DECIMAL(18, 6)"
_FITS_NARROW = "[0-9]{1,12}([.][0-9]{1,6})?"
# A number with thousandsSeparator: a sign or none, one to three digits of which the first is not
# 0, then groups of a comma and three digits, then decimals or none. Anything else keeps its commas,
# and so is no number: 1,00 is never 100.
_GROUPED = "[-+]?[1-9][0-9]{0,2}(,[0-9]{3})+([.][0-9]+)?"
_EXPECTED = {
    "integer": "a whole number",
    "number": "a number",
    "date": "a date",
    "boolean": "a flag that booleanValues lists",
    "timestamp": "a date and time",
    "time": "a time of day",
}


def _text(column: Column) -> str:
    """The publisher's text, trimmed; empty text and the declared missing codes are NULL. Then a
    number that is grouped by the column's thousandsSeparator goes without it."""
    own = quote(column.name)
    raw = f"NULLIF({own if column.kind == 'BLOB' else f'trim({own})'}, '')"  # a blank is a byte
    for code in column.missing_codes:
        raw = f"NULLIF({raw}, {literal(code)})"
    if column.custom("thousandsSeparator") is None:
        return raw
    grouped = f"regexp_full_match({raw}, {literal(_GROUPED)})"
    return f"CASE WHEN {grouped} THEN replace({raw}, ',', '') ELSE {raw} END"


def typed(column: Column) -> str:
    """The typed read of one publisher field, empty where the text does not fit."""
    return _read(column) if column.explains is None else _reason(column.explains)


def _read(column: Column) -> str:
    raw, kind = _text(column), column.kind
    if kind == "BOOLEAN":
        return _flag(raw, column.flags)
    if kind == "DATE":
        return _date(raw, column.custom("dateFormat") or _ISO_DATE)
    if column.nested:
        # Lists and objects arrive as JSON text.
        value = f"TRY_CAST({raw} AS JSON)"
        if kind == "JSON":
            return value
        whole, inside = duckdb.type(kind), _inside(duckdb.type(kind))
        strict = inside - _NEARLY
        if strict and inside & _NEARLY:
            # A list of one, for its name: written out, the text would be read once for each item.
            # The value goes in too, or a column of the name would be hidden by it.
            text, other = _rounded(raw, {"varchar"}), _rounded(raw, set())
            once = f"[{{'json': {value}, 'text': {text}, 'other': {other}}}]"
            asked = _fits(_of_whole("json"), whole, True)
            fits = f"list_transform({once}, lambda {_WHOLE}: {asked})[1]"
        else:
            fits = _fits(value, whole, False)
            if strict:
                fits = f"len({_rounded(raw, inside)}) = 0 AND {fits}"
        return f"CASE WHEN {fits} THEN TRY_CAST({value} AS {kind}) END"
    read = _scalar(raw, kind, column.type)
    if kind != _WIDE:
        return read
    return (
        f"CASE WHEN regexp_full_match({raw}, {literal(_FITS_NARROW)}) "
        f"THEN CAST(TRY_CAST({raw} AS {_NARROW}) AS {column.type}) ELSE {read} END"
    )


def _reason(of: Column) -> str:
    """What stands in the cell of a value and is none: a code, or what can't be read."""
    return f"CASE WHEN ({_read(of)}) IS NULL THEN NULLIF(trim({quote(of.name)}), '') END"


def _flag(raw: str, flags: Mapping[str, Sequence[object]]) -> str:
    true, false = (", ".join(literal(str(v)) for v in flags[flag]) for flag in ("true", "false"))
    return f"CASE WHEN {raw} IN ({true}) THEN true WHEN {raw} IN ({false}) THEN false END"


def _date(raw: str, layout: str) -> str:
    # strptime reads 26 as a year of %Y, and 'epoch' and 'infinity' by any layout. The year 0024 is
    # a slip of whoever wrote it, and what the publisher sent: four digits, where the year goes.
    day = f"CAST(try_strptime({raw}, {literal(layout)}) AS DATE)"
    year = f"year({day})"
    written = f"regexp_extract({raw}, {literal(_with_a_whole_year(layout))}, 1)"
    whole = ""
    if _runs_together(layout):
        whole = f" AND regexp_full_match({raw}, {literal(_laid_out(layout))})"
    if _says_a_time(layout):  # a day holds no time: any but midnight would be cut off
        whole += f" AND try_strptime({raw}, {literal(layout)}) = {day}"
    return (
        f"CASE WHEN {year} BETWEEN 1 AND 9999 "
        f"AND ({year} >= 1000 OR {written} = lpad(CAST({year} AS VARCHAR), 4, '0')) "
        f"AND {raw} NOT ILIKE 'epoch'{whole} THEN {day} END"
    )


def keeps_the_moment(name: str, kind: str) -> str:
    """Whether a value reads as the same moment, or time of day, in a type that holds no zone."""
    sent = f"CAST({name} AS VARCHAR)"
    if kind.startswith("TIMESTAMP"):
        zoned, utc = literal(_ZONED), literal(f"{UTC}$")
        return f"(NOT regexp_matches({sent}, {zoned}) OR regexp_matches({sent}, {utc}))"
    return f"regexp_full_match({sent}, {literal(f'{clock(kind)}{UTC}?')})"


def is_written(name: str, kind: str) -> str | None:
    """Whether a value that a file holds as text is written as one of the type, if a pattern says
    that of the type."""
    said = pattern(kind)
    return said and f"regexp_full_match(trim(CAST({name} AS VARCHAR)), {literal(said)})"


# What a TIMESTAMP reads as it is (written.py): the year first, and a clock of 24 hours.
_AS_A_TIMESTAMP = re.compile(r"%Y([-/])%m\1%d[ T]%H:%M(:%S([.](%f|%g|0+))?)?")


def _keeps_the_time(name: str, layout: str) -> str:
    """What to write in a contract for a day that is sent with a time, which a DATE refuses."""
    if _AS_A_TIMESTAMP.fullmatch(layout):
        return "make the column a TIMESTAMP without a dateFormat"
    day = f"CAST(strptime({quote(name)}, {literal(layout)}) AS DATE)"
    return (
        f"make the column a VARCHAR without a dateFormat, and read its day in the model that "
        f"reads it: {day}"
    )


def _says_a_time(layout: str) -> bool:
    return re.search("%[HIMSp]", layout) is not None


def _runs_together(layout: str) -> bool:
    """Whether two of its numbers stand side by side, as in %Y%m%d."""
    return re.search("%[YmydHMSI]%[YmydHMSI]", layout) is not None


def _laid_out(layout: str) -> str:
    """A pattern of text laid out so in which each number that has another right beside it has all
    of its digits: strptime reads 2026011 by %Y%m%d as the first of January."""
    parts = [part for part in re.split("(%.)", layout) if part]
    number = {"%Y": "4", **{f"%{one}": "2" for one in "mydHMSI"}}
    said = []
    for at, part in enumerate(parts):
        beside = {*parts[max(at - 1, 0) : at], *parts[at + 1 : at + 2]} & {*number}
        most = number.get(part)
        fixed = most if beside or part == "%Y" else f"1,{most}"
        other = ".+" if part.startswith("%") else re.escape(part)
        said.append(f"[0-9]{{{fixed}}}" if most else other)
    return "".join(said)


def _with_a_whole_year(layout: str) -> str:
    """A pattern of text laid out so whose %Y has four digits, which are its group."""
    parts = re.split(r"(%.)", layout)
    read = {"%Y": "([0-9]{4})"} | {f"%{one}": "[0-9]{1,2}" for one in "dmyHIMS"}
    return "^{}$".format(
        "".join(read.get(part, ".+") if part.startswith("%") else re.escape(part) for part in parts)
    )


def _scalar(raw: str, kind: str, spelled: str = "") -> str:
    """Text as a type DuckDB casts to, where it is written as such a value is."""
    if kind == "VARCHAR":
        return raw
    if said := pattern(kind):
        raw = f"CASE WHEN regexp_full_match({raw}, {literal(said)}) THEN {raw} END"
    read = f"TRY_CAST({raw} AS {spelled or kind})"
    # 1e39 is a number, and infinity as a FLOAT, as 9e308 is as a DOUBLE.
    finite = kind in ("FLOAT", "DOUBLE")
    return f"CASE WHEN isfinite({read}) THEN {read} END" if finite else read


_SHAPE = {"list": "ARRAY", "array": "ARRAY", "map": "OBJECT", "struct": "OBJECT"}


def _fits(value: str, kind: DuckDBPyType, some: bool, depth: int = 1) -> str:
    """Whether a JSON value is one of the type in every part. DuckDB's cast empties an item it
    cannot read, rounds 1.5 to 2 and drops a field the type does not have. `some` of its numbers
    may be rounded where the type has a DOUBLE beside other parts."""
    if kind.id not in _SHAPE:
        return _is(value, kind, some)
    named = dict(kind.children)
    of = {name: part for name, part in named.items() if isinstance(part, DuckDBPyType)}
    said = [f"json_type({value}) = '{_SHAPE[kind.id]}'"]
    if kind.id == "struct":
        said.append(f"list_has_all([{', '.join(map(literal, of))}], json_keys({value}))")
        fields = {name: f"json_extract({value}, {literal(f'$.{quote(name)}')})" for name in of}
        said += [
            f"({_absent(at)} OR {_fits(at, of[name], some, depth)})" for name, at in fields.items()
        ]
    else:
        held = [(f"json_extract({value}, '$[*]')", of.get("child"))]
        if kind.id == "map":
            held = [
                (f"json_extract({value}, '$.*')", of["value"]),
                (_names(value, of["key"]), of["key"]),
            ]
        one = f"v{depth}"
        for parts, part in held:
            if part is None or (part is of.get("key") and part.id == "varchar"):
                continue
            wrong = f"NOT ({_absent(one)} OR {_fits(one, part, some, depth + 1)})"
            said.append(f"len(list_filter({parts}, lambda {one}: {wrong})) = 0")
    if kind.id == "array":
        said.append(f"json_array_length({value}) = {named['size']}")
    return f"({' AND '.join(said)})"


def _names(value: str, kind: DuckDBPyType) -> str:
    """The keys of a map, as JSON. A name is always a text there, also where it is true or false."""
    said = "to_json(k)"
    if kind.id == "boolean":
        said = f"CASE WHEN k IN ('true', 'false') THEN k::JSON ELSE {said} END"
    return f"list_transform(json_keys({value}), lambda k: {said})"


_NEARLY = {"double", "float"}
_WHOLE = "whole"  # one value of the column, and the numbers in it that may be rounded


def _of_whole(part: str) -> str:
    """One of those. With a point, DuckDB would look for a column of that name first."""
    return f"struct_extract({_WHOLE}, '{part}')"


def _inside(kind: DuckDBPyType) -> set[str]:
    """The types of the values in a list or an object, but for the names in one."""
    if kind.id not in _SHAPE:
        return {kind.id}
    parts = [part for name, part in kind.children if name != "key" or kind.id != "map"]
    return {one for part in parts if isinstance(part, DuckDBPyType) for one in _inside(part)}


def _rounded(raw: str, inside: set[str]) -> str:
    """The numbers in JSON text that have more digits than a DOUBLE surely holds, each as DuckDB
    reads it. It takes every one with a fraction for a DOUBLE, before any cast to a decimal, and
    keeps nothing of how it was written. Where all that is `inside` stays text, only those that
    DuckDB writes with other digits are meant."""

    def digits(number: str) -> str:
        # 1.000 has one digit, and 1000.0 has four.
        bare = f"split_part(lower({number}), 'e', 1)"
        said = f"regexp_replace({bare}, {literal(_LAST_NOUGHTS)}, '\\1')"
        return f"ltrim(replace({said}, '.', ''), '0')"

    long = f"length({digits('n')}) > 15"
    if inside == {"varchar"}:  # as DuckDB calls a JSON too
        long += f" AND {digits('n')} <> {digits('CAST(CAST(n AS DOUBLE) AS VARCHAR)')}"
    found = f"list_filter({_fractions(raw)}, lambda n: {long})"
    return f"list_transform({found}, lambda n: abs(CAST(n AS DOUBLE)))"


def _fractions(text: str) -> str:
    """The numbers with a fraction or an exponent in JSON text, as they are written."""
    bare = f"regexp_replace({text}, {literal(_IN_QUOTES)}, '', 'g')"
    return f"regexp_extract_all({bare}, {literal(_FRACTION)})"


_LAST_NOUGHTS = "([.][0-9]*?)0+$"
_IN_QUOTES = r'"([^"\\]|\\.)*"'
_FRACTION = "[0-9]+([.][0-9]+([eE][-+]?[0-9]+)?|[eE][-+]?[0-9]+)"


def _absent(value: str) -> str:
    return f"coalesce(json_type({value}), 'NULL') = 'NULL'"


def _is(value: str, kind: DuckDBPyType, some: bool) -> str:
    """Whether a JSON value that is no list or object can be read as the type."""
    if kind.id == "boolean":
        return f"json_type({value}) = 'BOOLEAN'"
    whole = ""
    if some and kind.id not in _NEARLY:
        # Those of a list or an object too, where the type keeps it as JSON or text.
        held = f"list_transform({_fractions(f'CAST({value} AS VARCHAR)')}, lambda n: n::DOUBLE)"
        long = _of_whole("text" if kind.id == "varchar" else "other")
        apart = f"json_type({value}) IN ('DOUBLE', 'ARRAY', 'OBJECT')"  # what may hold one
        whole = f" AND NOT ({apart} AND coalesce(list_has_any({long}, {held}), false))"
    text = f"json_extract_string({value}, '$')"
    read = _date(text, _ISO_DATE) if kind.id == "date" else _scalar(text, str(kind))
    if kind.id == "varchar":
        return f"({read}) IS NOT NULL{whole}"
    # The value itself is made of the JSON, by a cast that reads less than one of text does: "007".
    return f"({read}) IS NOT NULL AND TRY_CAST({value} AS {kind}) IS NOT NULL{whole}"


def _problem(column: Column, expected: bool) -> tuple[str, str] | None:
    """The one way a column's value can be unreadable: (reason, condition). Where one is
    `expected`, an empty value is one too."""
    raw, empty = f"trim({quote(column.name)})", f"({typed(column)}) IS NULL"
    if column.kind in _PLAIN and not column.missing_codes:
        plain = literal(_PLAIN[column.kind])
        empty = f"CASE WHEN regexp_full_match({raw}, {plain}) THEN false ELSE {empty} END"
    if expected:
        want = "" if column.kind == "VARCHAR" else f" that is {_expected(column)}"
        return f"a value is always expected here, and the publisher sent none{want}", empty
    if column.kind == "VARCHAR":
        return None
    said = f"the publisher sent something here that isn't {_expected(column)}"
    sent = f"{raw} <> ''"
    if column.missing_codes:
        sent = f"{_text(column)} IS NOT NULL"
    if column.reasons and (is_number(column.kind) or column.kind.startswith(("DATE", "TIME"))):
        # Without a digit it is no value in another form, but a reason that the contract doesn't
        # list yet. It is kept as one, and the check of that list tells of it.
        sent += f" AND regexp_matches({raw}, '\\p{{N}}')"
    return said, f"{sent} AND {empty}"


def unreadable(column: Column) -> tuple[str, str] | None:
    """What a value of the column that can't be read is, and the condition that finds one."""
    return _problem(column, expected=False)


def _expected(column: Column) -> str:
    if column.nested and column.kind != "JSON":
        return f"JSON whose every part fits {column.type}"
    if column.kind.startswith("TIMESTAMP") and "ZONE" not in column.kind:
        finest = FINEST.get(column.kind, 6)
        return (
            f"a date and time without a zone and with {finest or 'no'} decimals of a second"
            f"{' at most' if finest else ''}; a TIMESTAMPTZ column reads a zone"
        )
    if column.kind == "DATE":
        layout = column.custom("dateFormat")
        if layout and _says_a_time(layout):
            said = f"a date written {layout}, at midnight: a DATE holds no other time of day"
            return f"{said}. Where one is sent, {_keeps_the_time(column.name, layout)}"
        return f"a date written {layout or '%Y-%m-%d, or as its dateFormat says'}"
    return _EXPECTED.get(column.logical, f"a {column.type}")


# What a row of the publisher's text says of the file it came with.
META = {"_snapshot_id": "VARCHAR", "_raw_sha256": "VARCHAR", "_period": "VARCHAR"}
EVERY_LOAD = "_every_load"  # after a raw table's name: its rows in every load of each period


def raw_relation(table: Table, name: str | None = None) -> str:
    """The publisher's text as the covenant dbt plugin loaded it (dbt_plugin.py), or the raw table
    of another `name` that has its loads for a history."""
    return f"raw.{quote(name or table.id)}"


def problem_select(
    table: Table,
    tolerated: bool,
    in_every_load: Collection[str] | None = None,
    loads: str | None = None,
) -> str | None:
    """One row per value staging could not read, or None when none could be.

    `tolerated` picks the columns that declare tolerateUnreadable, or the rest. One scan of the
    raw table, whatever the number of columns.

    `in_every_load` asks it of these columns in the raw table `loads`, which has every load that a
    history reads, and names the load. An older one may lack a column, so an empty value is no
    problem there.
    """
    cases, wheres = [], []
    every = in_every_load is not None
    for column in table.columns:
        if in_every_load is not None and column.name not in in_every_load:
            continue
        found = _problem(column, expected=column.never_empty and not every)
        if found is None or bool(column.custom("tolerateUnreadable")) != tolerated:
            continue
        reason, where = found
        wheres.append(f"({where})")
        cases.append(
            f"CASE WHEN {where} THEN struct_pack(column_name := {literal(column.name)}, "
            f"reason := {literal(reason)}, value_as_sent := {quote(column.name)}) END"
        )
    if not cases:
        return None
    listed = ",\n    ".join(cases)
    any_problem = "\n    OR ".join(wheres)
    period = "_period || ', load ' || _snapshot_id AS _period" if every else "_period"
    return (
        "select unread.*, _raw_sha256, _period from (\n"
        f"  select unnest([\n    {listed}\n  ]) as unread, _raw_sha256, {period}\n"
        f"  from {raw_relation(table, loads)}\n  where {any_problem}\n"
        ") where unread is not null"
    )
