"""Names, values and the few clauses written into SQL in more than one place."""

import re
from collections.abc import Iterable
from decimal import Decimal
from functools import cache
from typing import Any

import duckdb

# What is no SQL: a comment of dbt's or of SQL's, and what stands in quotes of either kind.
APART = re.compile(r"""\{#.*?#\}|/\*.*?\*/|--[^\n]*|'(?:[^']|'')*'|"(?:[^"]|"")*\"""", re.DOTALL)

# The kinds of DuckDB's errors that speak of the SQL alone. Any other may repeat a value of a row.
OF_THE_SQL = ("Binder", "Catalog", "Parser")
# How dbt itself opens the message of a node that did not build.
DBTS_KINDS = ("Runtime", "Database", "Compilation")
# Those of DuckDB, of which its message names one before all else. Any other word that stands before
# "Error" may come from a row.
DUCKDBS_KINDS = frozenset(
    "Binder|Catalog|Connection|Constraint|Conversion|Decimal|Dependency|Divide by Zero|Executor|"
    "Expression|Extension Autoloading|FATAL|HTTP|INTERNAL|INTERRUPT|IO|Index|Invalid|"
    "Invalid Configuration|Invalid Input|Invalid type|Mismatch Type|Missing Extension|Network|"
    "Not implemented|NullPointer|Object Size|Optimizer|Out of Memory|Out of Range|"
    "Parameter Not Allowed|Parameter Not Resolved|Parser|Permission|Planner|Scheduler|Sequence|"
    "Serialization|Settings|Stat|Syntax|TransactionContext|Unknown Type".split("|")
)
KIND = re.compile(r"\b((?:[A-Z]\w*[ ])(?:\w+[ ]){0,3}?)Error\b")
# TODO(jtouley/covenant#90): a DECIMAL of DuckDB has 38 digits. Wider ones are merged there and not
# released (duckdb/duckdb#26955). Until they are, what takes more is refused by `check_digits`, as
# DuckDB rounds it without a word (duckdb/duckdb#27195) or fails (duckdb/duckdb#29396). The first
# test in tests/contracts/test_precision.py fails once that is over.
DIGITS = 38
WIDER = "https://github.com/jtouley/covenant/issues/90"
# How dbt-duckdb opens what a model in Python raised, with every line of it.
IN_PYTHON = "Python model failed"
# What the checks of a contract raise themselves (macros/odcs_check.sql, quality.py).
NO_VALUE = "Not evaluated: no row has a value to judge"
NO_NUMBER = "The check returned no number"
# A test's own message, which holds a number.
COUNTED = re.compile(r"Got [\d,]+ results?, configured to (?:fail|warn) if [^\n]*")
AT_COLUMN = re.compile(
    r"when casting from source column (\w+)$|NOT NULL constraint failed: ([\w.]+)$"
    r'|Duplicate key "(\w+):',
    re.MULTILINE,
)


# A time without a zone, and the day of one with it, are what they are in the zone of the session,
# which is the machine's own unless it is said. Each connection that reads data says it first.
IN_UTC = "SET TimeZone = 'UTC'"


# How DuckDB says that it ran out of room, and what is told of it. It puts what does not fit in
# memory on the disk, up to max_temp_directory_size, and calls it out of memory where that is
# reached. Unset, the limit is 90% of the free disk, and the words are the same.
DISK_FULL, MEMORY_FULL = "the disk is full", "the memory is full"
SPILL_FULL = "DuckDB's max_temp_directory_size was reached"
_NO_ROOM = (
    (re.compile(r"\bOut of Memory Error: failed to offload data block\b"), SPILL_FULL),
    (re.compile(r"\bIO Error: .*\bNo space left on device\b"), DISK_FULL),
    (re.compile(r"\bOut of Memory Error\b"), MEMORY_FULL),
)


def no_room(message: str) -> str | None:
    """What was full, if a statement failed for that. It reads its own words again too."""
    told = (DISK_FULL, MEMORY_FULL, SPILL_FULL)
    if own := next((full for full in told if f"Error: {full}" in message), None):
        return own
    return next((full for said, full in _NO_ROOM if said.search(message)), None)


def without_values(message: str) -> str:
    """What dbt or DuckDB says of a node, without any value of a row: the kind of error and the
    column. What speaks of the SQL alone stays whole."""
    if not message or COUNTED.fullmatch(message.strip()):
        return message
    if f"{IN_PYTHON}:" in message:
        return IN_PYTHON
    kinds = [kind.strip() for kind in KIND.findall(message)]
    kind = next((k for k in kinds if k not in DBTS_KINDS), None)
    if kind in OF_THE_SQL:
        return message
    kind = kind if kind in DUCKDBS_KINDS else None
    columns = [next(filter(None, found)) for found in AT_COLUMN.findall(message)]
    said = f"{kind or next(iter(kinds), 'Unknown')} Error"
    if kind in ("IO", "Out of Memory") and (full := no_room(message)):
        return f"{said}: {full}"
    return f"{said} in the column {columns[-1]}" if columns else said


def uncommented(sql: str) -> str:
    """SQL as it was written, less its comments."""
    return APART.sub(lambda found: found[0] if found[0][0] in "'\"" else " ", sql)


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@cache
def plain(name: str) -> bool:
    """Whether SQL reads the name without quotes: `order`, `from` and `2nd` it does not."""
    try:
        return len(duckdb.extract_statements(f"create table t ({name} integer)")) == 1
    except duckdb.Error:
        return False


def literal(value: Any) -> str:
    if value is None:
        raise ValueError("a missing value has no literal; ask IS NULL")
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def file_pattern(path: Any) -> str:
    """The pattern that finds one file and no other. read_parquet and the like take `[`, `*` and `?`
    for a pattern, also where a file of that very name is there: of shop[1]/a they read shop1/a."""
    return re.sub(r"[\[*?]", r"[\g<0>]", str(path))


def file_literal(path: Any) -> str:
    """One file's path, as SQL gives it to read_parquet and the like."""
    return literal(file_pattern(path))


def exact(value: Any) -> int | float | Decimal:
    """A number without a digit lost, to compare: a whole one stays whole, as two that are apart can
    be one float, and a decimal stays one. Only what was a float to begin with is one here."""
    if isinstance(value, int | float):
        return int(value) if isinstance(value, bool) else value
    value = Decimal(value)  # what stands in quotes keeps its digits too
    return int(value) if value == value.to_integral_value() else value


def recorded(value: float | Decimal) -> float | Decimal:
    """A number for a record, once it is judged: a decimal as a float, as JSON has no other, where
    that is written with the same digits."""
    if not isinstance(value, Decimal):
        return value
    near = float(value)
    return near if Decimal(repr(near)) == value else value


def shown(value: float | Decimal) -> str:
    """A number for a person, with all of its digits: what was judged, and not one near it."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        value = int(value)
    if isinstance(value, Decimal) and value.is_finite():
        whole, dot, behind = plainly(value).partition(".")
        return f"{Decimal(whole):,}{dot}{behind}" if whole != "-0" else f"-0{dot}{behind}"
    return f"{value:,}"


def plainly(value: Decimal) -> str:
    """An exact number as it is written in SQL and read by a person, without zeros at its end. Not
    by `normalize`, as Python's arithmetic keeps 28 digits and rounds what is longer."""
    whole, _, behind = f"{value:f}".partition(".")
    behind = behind.rstrip("0")
    return f"{whole}.{behind}" if behind else "0" if whole == "-0" else whole


class UnsupportedPrecision(ValueError):
    """What is asked for takes a wider decimal than DuckDB has."""


def check_digits(digits: int, what: str) -> None:
    """Refuse what DuckDB can't work out exactly. Everything that is exact here asks this first."""
    if digits > DIGITS:
        raise UnsupportedPrecision(
            f"{what} takes {digits} digits, and a DECIMAL of DuckDB has at most {DIGITS} digits "
            f"({WIDER})"
        )


def figures(value: Any) -> tuple[str, str]:
    """The digits of a number before its point, and those behind it that count."""
    said = Decimal(str(value))
    if not said.is_finite():
        raise ValueError(f"{value} is no number to compare with")
    whole, _, part = f"{said.copy_abs():f}".partition(".")
    return "" if whole == "0" else whole, re.sub("0+$", "", part)


def number(value: Any, decimals: int = 0, before: int = 1) -> str:
    """A number as SQL that DuckDB reads as that very number, to compare with an exact column of
    that many decimals, and digits before the point. A float's own words are kept where they say
    the same."""
    said = Decimal(str(value))
    whole, part = figures(value)
    # DuckDB counts a zero before the point as a digit.
    check_digits(len(whole or "0") + len(part), f"{value}")
    before, behind = max(len(whole), before), max(len(part), decimals)
    if behind:  # whole numbers are compared as such, and a HUGEINT has 39 digits
        check_digits(before + behind, f"{value} beside one with {decimals} decimals")
    near = repr(float(value))
    # 100.0 has a decimal, which doesn't fit beside a whole number of 38 digits.
    if "e" not in near and Decimal(near) == said and (behind or before < DIGITS):
        return near
    return f"{'-' if said.is_signed() else ''}{whole or 0}{part and '.'}{part}"


def directed(how: str) -> str:
    """How a column is ordered, with the direction that may be left out."""
    return how if how.lower().startswith(("asc", "desc")) else f"asc {how}".strip()


def latest_row(key: Iterable[str], order: Iterable[str], rest: Iterable[str]) -> str:
    """The first row per key by an order. Rows that tie are decided alike in every build."""
    last = ", ".join(f"{name} asc" for name in rest)
    return (
        f"qualify\n  row_number() over (\n    partition by {', '.join(key)}\n"
        f"    order by\n      {', '.join(order)}"
        + (f",\n      -- where those tie\n      {last}" if last else "")
        + "\n  ) = 1"
    )
