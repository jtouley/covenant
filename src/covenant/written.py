"""How a value of each type is written: what a text has to be for DuckDB to read just that value.

DuckDB's own casts also read 'nan', 'inf', '1e999' (as infinity) and '1_000', which nobody means as
a number, and round "1.5" to 2 as a whole number. They read 'epoch', '26-01-02' as the year 26, and
10:00 out of '10:00 PM'. A type without a zone drops the one it is sent, and with it the moment:
only UTC, which changes nothing, is let through. A type that holds the microsecond drops what is
finer, so zeros alone may stand there.
"""

import re
from functools import cache

_POWER = "([eE][-+]?([0-9]{1,2}|[0-2][0-9]{2}|30[0-8]))?"  # what a DOUBLE holds
_NUMBER = f"[-+]?([0-9]{{1,40}}([.][0-9]*)?|[.][0-9]+){_POWER}"
_WHOLE = "[-+]?[0-9]{1,40}([.]0*)?"
_DAY = "[0-9]{4}[-/][0-9]{1,2}[-/][0-9]{1,2}"
UTC = "( ?(Z|UTC|[-+]00(:?00)?))"
# A zone goes by its offset or its place. BST is British to one reader and Bangladesh to DuckDB.
_OFFSET = "[-+](0?[0-9]|1[0-5])(:?[0-5][0-9]){0,2}"
_ZONE = f"( ?(Z|UTC|GMT|{_OFFSET}|[A-Z][A-Za-z_]+(/[A-Za-z0-9_+-]+)+))"
FINEST = {"TIMESTAMP_S": 0, "TIMESTAMP_MS": 3, "TIMESTAMP_NS": 9, "TIME_NS": 9}
_NUMBERS = (
    (re.compile(r"U?(TINY|SMALL|BIG|HUGE)INT|U?INTEGER"), _WHOLE),
    (re.compile(r"FLOAT|DOUBLE|DECIMAL[^\[]*"), _NUMBER),
)


def clock(kind: str) -> str:
    """A time of day as fine as the type holds it."""
    return f"[0-9]{{1,2}}:[0-9]{{2}}(:[0-9]{{2}}([.][0-9]{{0,{FINEST.get(kind, 6)}}}0*)?)?"


@cache
def pattern(kind: str) -> str | None:
    """The pattern of a text that is a value of the type, for one of numbers, days or times."""
    if kind == "DATE":
        return _DAY
    if kind.startswith("TIMESTAMP") and not kind.endswith("]"):
        zone = _ZONE if kind.endswith("ZONE") else UTC
        return f"{_DAY}([T ]{clock(kind)}{zone}?)?"
    if kind in ("TIME", "TIME_NS"):
        return f"{clock(kind)}( ?(Z|[-+]00(:?00)?))?"  # it takes no UTC by name
    if kind == "TIME WITH TIME ZONE":
        return f"{clock(kind)}( ?(Z|UTC|{_OFFSET}))?"
    return next((said for types, said in _NUMBERS if types.fullmatch(kind)), None)


def is_a_moment(text: str, kind: str) -> bool:
    """Whether a text is a day or a time that the type holds as it is written. Of any other type
    it says nothing."""
    if kind != "DATE" and not kind.startswith("TIME"):
        return True
    said = pattern(kind)
    return said is None or re.fullmatch(said, text) is not None
