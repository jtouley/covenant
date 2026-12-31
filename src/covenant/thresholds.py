"""Contract numbers for measured rules, columns, lists, bands and measures."""

import datetime as dt
import math
import operator
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from functools import cache
from typing import Any

import duckdb

from covenant.column_types import digits, is_number, places
from covenant.sqltext import (
    DIGITS,
    IN_UTC,
    WIDER,
    UnsupportedPrecision,
    exact,
    figures,
    literal,
    number,
    plainly,
)
from covenant.written import is_a_moment, pattern

Number = int | float | Decimal
_SIGNS: dict[str, tuple[str, Callable[[Any, Any], bool]]] = {
    "mustBe": ("=", operator.eq),
    "mustNotBe": ("<>", operator.ne),
    "mustBeGreaterThan": (">", operator.gt),
    "mustBeGreaterOrEqualTo": (">=", operator.ge),
    "mustBeLessThan": ("<", operator.lt),
    "mustBeLessOrEqualTo": ("<=", operator.le),
}
_RANGES = {"mustBeBetween": True, "mustNotBeBetween": False}
OPERATORS = (*_SIGNS, *_RANGES)


class Single(float):
    """A number of a FLOAT column."""


def _limit_beside(value: Number, limit: Number, written: str) -> Number:
    """Compare exact values digit by digit. A FLOAT needs DuckDB's conversion of the
    written number, since going through a Python double can round twice."""
    if not isinstance(value, float):
        return Decimal(str(limit))
    if not isinstance(value, Single):
        return float(limit)
    return _single(written)


@cache
def _single(written: str) -> float:
    with duckdb.connect() as con:
        ((near,),) = con.execute(f"SELECT CAST({written} AS FLOAT)").fetchall()
    return float(near)


@dataclass(frozen=True)
class Comparison:
    """An operator and the limits that both SQL and Python use."""

    name: str
    values: tuple[Number, ...]
    written: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        if self.name not in OPERATORS:
            raise ValueError(f"unknown comparison {self.name}")
        if len(self.values) != (2 if self.name in _RANGES else 1):
            raise ValueError("takes [low, high]" if self.name in _RANGES else "takes a number")
        if any(
            isinstance(v, bool) or (not isinstance(v, int) and not math.isfinite(v))
            for v in self.values
        ):
            raise ValueError("takes a number")
        object.__setattr__(self, "written", tuple(map(number, self.values)))
        if self.name in _RANGES:
            # A Python float for 1e23 lies below the integer one less than its SQL spelling.
            low, high = map(Decimal, self.written)
            if low >= high:
                raise ValueError("between takes [low, high], low first")

    @classmethod
    def read(cls, name: str, bound: Any) -> "Comparison":
        """A quoted decimal keeps all its digits. A boolean is never a numeric limit."""
        if isinstance(bound, list | tuple) and name not in _RANGES:
            raise ValueError("takes a number")
        given = bound if isinstance(bound, list | tuple) else (bound,)
        try:
            values = tuple(v if isinstance(v, bool) else exact(v) for v in given)
        except (ArithmeticError, TypeError, ValueError):
            raise ValueError("takes a number") from None
        return cls(name, values)

    @property
    def condition(self) -> str:
        if self.name in _RANGES:
            low, high = self.written
            inside = f"value > {low} AND value < {high}"
            return inside if _RANGES[self.name] else f"NOT ({inside})"
        return f"value {_SIGNS[self.name][0]} {self.written[0]}"

    def holds(self, value: Number) -> bool:
        limits = [
            _limit_beside(value, limit, text)
            for limit, text in zip(self.values, self.written, strict=True)
        ]
        if self.name in _RANGES:
            low, high = limits
            return (low < value < high) == _RANGES[self.name]
        return _SIGNS[self.name][1](value, limits[0])


def _digits(said: Decimal) -> tuple[int, int]:
    """How many digits a number of the contract has before the point, and behind it without the
    zeros at its end."""
    _, digits, power = said.as_tuple()
    text = "".join(map(str, digits))
    kept = text.rstrip("0")
    power = int(power) + len(text) - len(kept)
    return max(len(kept) + power, 1), max(-power, 0)


@dataclass(frozen=True)
class Factor:
    """A band's exact multiplier, paired with one at the same scale for both sides."""

    whole: int
    scale: int
    sql: str
    one: str

    @classmethod
    def read(cls, given: Decimal, multiplier: Decimal) -> "Factor":
        # Count before arithmetic. Decimal multiplication normally keeps only 28 digits.
        _check_factor(sum(_digits(given)))
        with localcontext(prec=DIGITS):
            text = plainly(given * multiplier)
        whole, _, part = text.partition(".")
        width, scale = len(whole), len(part)
        _check_factor(width + scale)
        return cls(
            width,
            scale,
            f"{text}::decimal({width + scale}, {scale})",
            f"1::decimal({scale + 1}, {scale})",
        )


def _check_factor(digits: int) -> None:
    if digits > DIGITS // 2:
        raise ValueError(f"a factor of {digits} digits is more than a band can say")


def double(given: Any, logical: str, kind: str) -> str:
    near = float(given)
    if not math.isfinite(near):
        raise ValueError(f"{given} is no number to compare with")
    if isinstance(given, int) and near != given:
        raise ValueError(f"{given}: a DOUBLE holds {near:.0f} in its place")
    if kind == "JSON" and logical == "integer" and abs(near) >= 2**53:
        raise ValueError(
            f"{given}: a number inside a JSON is read as a DOUBLE, which is exact below 2^53. "
            "Leave it out, or give the field as text and a pattern"
        )
    return repr(near)


def _may_be(code: Any, kind: str) -> bool:
    """Whether a column of the type can hold a code. DuckDB reads 'no' as false, 'epoch' as 1970,
    and stops at a backslash in a BLOB."""
    if kind == "BOOLEAN":
        return isinstance(code, bool) or code in ("true", "false")
    if isinstance(code, str) and (said := pattern(kind)) and not is_number(kind):
        return re.fullmatch(said, code) is not None
    return kind != "BLOB" or "\\" not in str(code)


def codes(values: Iterable[Any], kind: str, missing: bool) -> tuple[str, ...]:
    """Resolve the entire list together before SQL generation, including absent-value codes."""
    given = [v for v in values if v is not None and (not missing or _may_be(v, kind))]
    listed = among(given, kind)
    if not missing or kind == "VARCHAR":
        return tuple(listed)
    return tuple(f"TRY_CAST({v} AS {kind})" if v.startswith("'") else v for v in listed)


def among(values: Iterable[Any], kind: str) -> list[str]:
    """Values that a contract lists, as SQL to look for one of a column's among them. DuckDB makes
    one type of a list and the column, so each number is held beside the longest of them all."""
    values = list(values)
    if (held := _held(kind)) is None:
        return [_beside(value, kind) for value in values]
    decimals, before = held
    if kind == "UHUGEINT" and (below := [v for v in values if counts(v) and v < 0]):
        raise ValueError(f"{below[0]} is no {kind}, and DuckDB compares the two as DOUBLE")
    # A text is cast to the column's type, which would round one with more decimals.
    sizes = [figures(v) for v in values if counts(v) or _rounds(v, decimals)]
    longest = max([decimals, *(len(part) for _, part in sizes)])
    before = max([before, *(len(whole) for whole, _ in sizes)])

    def said(value: Any) -> str:
        if not counts(value) and not _rounds(value, decimals):
            return literal(value)
        text = number(value, longest, before)
        return literal(value) if isinstance(value, int) else text

    return [said(value) for value in values]


def _beside(value: Any, kind: str) -> str:
    """One value as SQL, for a type in which each stands by itself."""
    if counts(value) and is_number(kind):
        return number(value) if kind == "FLOAT" else double(value, "number", kind)
    if value != "" and not is_a_moment(str(value), kind):
        raise ValueError(f"{value} is no {kind}, which would take it for another moment")
    return literal(value)


def counts(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _rounds(value: Any, decimals: int) -> bool:
    """Whether a text is a number with more decimals than that."""
    try:
        return isinstance(value, str) and len(figures(value)[1]) > decimals
    except (InvalidOperation, ValueError):
        return False


def _held(kind: str) -> tuple[int, int] | None:
    """How many decimals a type holds exactly, and digits before the point. None: it holds a number
    only nearly."""
    held = str(duckdb.type(kind))
    decimals = places(held)
    return None if decimals is None else (decimals, digits(held) - decimals)


def in_test(text: str) -> int | float | str:
    """A bound of a column as the argument of a dbt test, which writes it into its SQL: a float
    past 16 digits would be written as 1e+16, and that is a DOUBLE. dbt's manifest holds no whole
    number of more than 64 bits, so a longer one is its digits as text."""
    near = float(text)
    if text == repr(near):
        return near
    return int(text) if "." not in text and -(2**63) <= int(text) < 2**64 else text


def off_multiple(value: str, given: Any, kind: str) -> str:
    """That a value is no multiple. Only an exact number has multiples: a DOUBLE near one may be
    a number that is none."""
    step, held = Fraction(str(given)), _held(kind)
    if held is None:
        raise ValueError(
            f"multipleOf {given} is asked of whole numbers and decimals, and a number "
            + ("inside a JSON is read as a DOUBLE" if kind == "JSON" else f"of type {kind} is near")
            + ". Give it a DECIMAL or a whole type, or write a rule"
        )
    decimals, _ = held
    # The multiples that this many decimals can hold are those of the least one. A step with more
    # decimals than the column would have DuckDB divide wide columns as DOUBLE.
    ones = 10**decimals
    least = math.lcm(step.numerator * ones, step.denominator) // step.denominator
    said = plainly(Decimal(f"{least}e-{decimals}"))
    _check_exact(f"CAST(NULL AS {duckdb.type(kind)}) % {said}", given, kind)
    return f"{value} % {said} <> 0"


def _check_exact(sql: str, given: Any, kind: str) -> None:
    """DuckDB says by the type of what it would work out whether that is exact."""
    ((made,),) = bare().execute(f"SELECT typeof({sql})").fetchall()
    if made == "DOUBLE":
        raise UnsupportedPrecision(
            f"a multiple of {given} in a {kind} takes more than the {DIGITS} digits that a DECIMAL "
            f"of DuckDB has ({WIDER})"
        )


@cache
def bare() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(config={"enable_external_access": "false"})
    con.execute(IN_UTC)
    return con


def numeric_bound(given: Any, logical: str, kind: str) -> str:
    if (held := _held(kind)) is not None:
        return number(given, *held)
    # DuckDB makes a FLOAT of a limit in digits, as of a rule's, and a DOUBLE of 1e-05. 0.00001
    # as a FLOAT is less than that, so the value at the bound would break it.
    return number(given) if kind == "FLOAT" else double(given, logical, kind)


@cache
def _cast(text: str, kind: str) -> str | None:
    try:
        ((found,),) = bare().execute(f"SELECT CAST(CAST({text} AS {kind}) AS VARCHAR)").fetchall()
    except duckdb.Error:
        return None
    return str(found)


def _said(value: float) -> str:
    """A number of a contract with every digit: DuckDB makes a DOUBLE of 1e+23, which is less."""
    try:
        return number(value) if isinstance(value, float) else repr(value)
    except ValueError:  # it has more digits than a DECIMAL, as a DOUBLE of 1e300 has
        return repr(value)


def _same(held: str, value: float) -> bool:
    try:
        # What a DOUBLE holds is written another way: 1e+23 comes back as 9.999999999999999e+22.
        same = float(held) == value if isinstance(value, float) and "e" in held.lower() else False
        return Decimal(held) == Decimal(repr(value)) or same
    except InvalidOperation:
        return False


def fixed_sql(value: Any, kind: str) -> str | None:
    """The cast and its round-trip check use the same literal."""
    asked = {"VARCHAR": str, "BOOLEAN": bool}.get(kind)
    if asked is not None:
        return literal(value) if isinstance(value, asked) else None
    if counts(value) and is_number(kind):
        text = _said(value)
        held = _cast(text, kind)
        if held is None or not _same(held, value):
            return None
    elif isinstance(value, str | dt.date) and not is_number(kind):
        text = literal(value)
        if not is_a_moment(str(value), kind) or _cast(text, kind) is None:
            return None
    else:
        return None
    return f"CAST({text} AS {kind})"


def measure_value(value: Any) -> str:
    """A where literal keeps the spelling of whole numbers after the precision check."""
    if not counts(value):
        return literal(value)
    written = number(value)
    return str(value) if isinstance(value, int) else written


def quantile(at: float) -> str:
    """DuckDB's quantile argument is a DOUBLE."""
    return repr(at)


def share_text(share: Decimal) -> str:
    """A fractional allowance in reports and generated SQL."""
    return plainly(share)
