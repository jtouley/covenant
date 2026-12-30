"""Names, values and the few clauses written into SQL in more than one place."""

import math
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
# The digits that a DECIMAL has at most in an expression of this DuckDB, with which every cast and
# literal here is written. What a file or an Arrow table can hold is another matter: see
# covenant.parquet, and tests/test_precision.py for what is to change once DuckDB has wider ones.
DIGITS = 38
_LEAST = Decimal(1).scaleb(-DIGITS)  # above zero that a DECIMAL holds
_PAST_WHOLE = 10 ** (DIGITS + 1)  # a UHUGEINT goes up to 3.4e38, and has a digit more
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


def file_literal(path: Any) -> str:
    """One file's path for read_parquet and the like. They take `[`, `*` and `?` for a pattern, also
    where a file of that very name is there: of shop[1]/a they read shop1/a."""
    return literal(re.sub(r"[\[*?]", r"[\g<0>]", str(path)))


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


def number(value: Any, decimals: int = 0) -> str:
    """A number as SQL that DuckDB reads as that very number, to compare with an exact column of
    that many decimals. A float's own words are kept where they say the same. One that DuckDB could
    only compare as a DOUBLE is refused, as two numbers that are apart can be one there."""
    near, said = repr(float(value)), Decimal(str(value))
    if not said.is_finite() or _is_far(said, float(near)):
        return near
    whole, part = _digits(said)
    # DuckDB counts a zero before the point, and reads a DOUBLE where that is one digit too many. As
    # text it keeps them all, but beside another type DuckDB would make the value one of these too,
    # and none of them is as large as 1.
    longest = len(part) == DIGITS and not whole
    if len(whole) + max(len(part), decimals) > DIGITS or (longest and decimals != DIGITS):
        beside = f", with the {decimals} decimals of its column" if decimals else ""
        raise ValueError(
            f"{value} has more than the {DIGITS} digits that are compared exactly{beside}"
        )
    if "e" not in near and Decimal(near) == said:
        return near
    written = f"{'-' if said.is_signed() else ''}{whole or 0}{part and '.'}{part}"
    return f"CAST('{written}' AS DECIMAL({DIGITS}, {DIGITS}))" if longest else written


def _is_far(said: Decimal, near: float) -> bool:
    """Whether no exact number of DuckDB comes near it, so that a DOUBLE tells it from them all. It
    is the DOUBLE that is compared, and one just under the least DECIMAL can be rounded up to it."""
    size, written = said.copy_abs(), Decimal(repr(near)).copy_abs()  # `abs` rounds to 28 digits
    far = size >= _PAST_WHOLE or written < _LEAST
    return far and near != 0 and math.isfinite(near)


def _digits(said: Decimal) -> tuple[str, str]:
    """The digits that count before its point and behind it."""
    whole, _, part = f"{said.copy_abs():f}".partition(".")
    return "" if whole == "0" else whole, re.sub("0+$", "", part)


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
