"""The ODCS comparison of one measured number, for SQL and for the result of a build."""

import math
import operator
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from functools import cache
from typing import Any

from covenant.sqltext import exact, number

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
    import duckdb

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
