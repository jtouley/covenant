"""Typed reads of the publisher's text, and a list of what they could not read.

Every value is read with TRY_CAST, so one bad cell never stops dbt with a bare cast error: the
cell is empty, the row is kept, and problem_select lists it (column, reason, value as sent,
file). generate.py writes the typed reads into each staging model and quality.py makes the list
an error-severity check, so an unreadable value holds the build instead of becoming an empty
cell in a mart.

From QuantFlux's staging.py, itself ported from health-data-registry's.
"""

import re

from covenant.contracts import Column, Table
from covenant.sqltext import literal, quote

# Numbers as a publisher writes them. DuckDB's own casts also read 'nan', 'inf', '1e999' (as
# infinity) and '1_000', which no publisher means as a number, and round "1.5" to 2 as a whole
# number.
_NUMBER = "[-+]?([0-9]{1,30}([.][0-9]*)?|[.][0-9]+)([eE][-+]?[0-9]{1,2})?"
_WHOLE = "[-+]?[0-9]{1,30}([.]0*)?"
_ISO_DATE = "%Y-%m-%d"
_INTEGERS = re.compile(r"U?(TINY|SMALL|BIG|HUGE)INT|U?INTEGER")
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
_EXPECTED = {
    "integer": "a whole number",
    "number": "a number",
    "date": "a date",
    "boolean": "a known flag",
    "timestamp": "a date and time",
}


def _text(column: Column) -> str:
    """The publisher's text, trimmed; empty text and the declared missing codes are NULL."""
    raw = f"NULLIF(trim({quote(column.name)}), '')"
    for code in column.custom("missingCodes") or []:
        raw = f"NULLIF({raw}, {literal(str(code))})"
    return raw


def typed(column: Column) -> str:
    """The typed read of one publisher field, empty where the text does not fit."""
    raw, kind = _text(column), column.kind
    if kind == "VARCHAR":
        return raw
    if kind == "BOOLEAN":
        values = column.custom("booleanValues") or {"true": ["true"], "false": ["false"]}
        true, false = (
            ", ".join(literal(str(v)) for v in values[flag]) for flag in ("true", "false")
        )
        return f"CASE WHEN {raw} IN ({true}) THEN true WHEN {raw} IN ({false}) THEN false END"
    if kind == "DATE":
        layout = literal(column.custom("dateFormat") or _ISO_DATE)
        return f"CAST(try_strptime({raw}, {layout}) AS DATE)"
    if column.nested:
        # Lists and objects arrive as JSON text.
        value = f"TRY_CAST({raw} AS JSON)"
        return value if kind == "JSON" else f"TRY_CAST({value} AS {column.type})"
    value = raw
    whole = bool(_INTEGERS.fullmatch(kind))
    if whole or column.logical in ("integer", "number"):
        value = f"CASE WHEN regexp_full_match({raw}, {literal(_WHOLE if whole else _NUMBER)})"
        value += f" THEN {raw} END"
    read = f"TRY_CAST({value} AS {column.type})"
    if kind != _WIDE:
        return read
    return (
        f"CASE WHEN regexp_full_match({raw}, {literal(_FITS_NARROW)}) "
        f"THEN CAST(TRY_CAST({raw} AS {_NARROW}) AS {column.type}) ELSE {read} END"
    )


def _problem(column: Column) -> tuple[str, str] | None:
    """The one way a column's value can be unreadable: (reason, condition)."""
    raw, empty = f"trim({quote(column.name)})", f"({typed(column)}) IS NULL"
    if column.kind in _PLAIN and not column.custom("missingCodes"):
        plain = literal(_PLAIN[column.kind])
        empty = f"CASE WHEN regexp_full_match({raw}, {plain}) THEN false ELSE {empty} END"
    if column.required:
        return (
            "a value is always expected here, and the publisher sent none that can be read",
            empty,
        )
    if column.kind == "VARCHAR":
        return None
    said = f"the publisher sent something here that isn't {_expected(column)}"
    sent = f"{raw} <> ''"
    if column.custom("missingCodes"):
        sent = f"{_text(column)} IS NOT NULL"
    return said, f"{sent} AND {empty}"


def _expected(column: Column) -> str:
    return _EXPECTED.get(column.logical, f"a {column.type}")


def raw_relation(table: Table) -> str:
    """The publisher's text as the covenant dbt plugin loaded it (dbt_plugin.py)."""
    return f"raw.{quote(table.id)}"


def problem_select(table: Table, tolerated: bool) -> str | None:
    """One row per value staging could not read, or None when none could be.

    `tolerated` picks the columns that declare tolerateUnreadable, or the rest. One scan of the
    raw table, whatever the number of columns.
    """
    cases, wheres = [], []
    for column in table.columns:
        found = _problem(column)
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
    return (
        "select unread.*, _raw_sha256, _period from (\n"
        f"  select unnest([\n    {listed}\n  ]) as unread, _raw_sha256, _period\n"
        f"  from {raw_relation(table)}\n  where {any_problem}\n"
        ") where unread is not null"
    )
