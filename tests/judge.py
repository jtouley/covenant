"""What a contract's words mean of one value, worked out in Python alone: nothing of covenant's and
nothing of DuckDB's, so that the two can be held against it (test_judged.py). A value is a Python
one: int, Decimal, float (`Single` for a FLOAT), str, bool, `Moment`, list, dict (a STRUCT or an
object of a JSON), `Pairs` (a MAP), or None.

`Meaningless` is what has no one answer: a contract that says it ought to be refused.
A combination is supported only when this module can say what the promise means."""

import datetime as dt
import math
import operator
import re
from decimal import Decimal, InvalidOperation
from fractions import Fraction

NS = 10**9
DAY = 86400 * NS


IN_A_JSON = ("string", "integer", "number", "boolean", "array", "object", "map")
IN_A_JSON += ("date", "timestamp", "time")


class Meaningless(ValueError):
    pass


class Single(float):
    pass


class Moment(int):
    """Nanoseconds since 1970, or since midnight for a time of day."""


class Pairs(list):
    """The (key, value) pairs of a MAP."""


# ------------------------------------------------------------------- numbers


def single(value: Fraction) -> Fraction:
    """The FLOAT nearest to a number, ties to even, without rounding twice."""
    if value == 0:
        return value
    sign, value = (-1 if value < 0 else 1), abs(value)
    e = math.floor(math.log2(value)) if value.denominator < 2**900 else -149
    while Fraction(2) ** e > value:
        e -= 1
    while Fraction(2) ** (e + 1) <= value:
        e += 1
    unit = Fraction(2) ** (max(e, -126) - 23)
    whole, rest = divmod(value, unit)
    if rest * 2 > unit or (rest * 2 == unit and whole % 2):
        whole += 1
    return sign * whole * unit


def said(given) -> Fraction:
    """A number as the contract writes it: 0.1 is a tenth, whatever a float is."""
    return Fraction(Decimal(repr(given) if isinstance(given, float) else str(given)))


def beside(limit, value) -> Fraction:
    """The limit as the column's type holds it (documented: a DOUBLE is compared as such)."""
    if isinstance(value, Single):
        return single(said(limit))
    return Fraction(float(said(limit))) if isinstance(value, float) else said(limit)


def compare(value, limit) -> int | None:
    """-1, 0, 1, or None: NaN is neither below, nor above, nor at anything."""
    if isinstance(value, float) and not math.isfinite(value):
        return None if math.isnan(value) else (1 if value > 0 else -1)
    if isinstance(value, float | int | Decimal) and not isinstance(value, Moment):
        held, there = Fraction(value), beside(limit, value)
    else:
        held, there = value, limit
    return (held > there) - (held < there)


HOLDS = {
    "minimum": lambda c: c is not None and c >= 0,
    "maximum": lambda c: c is not None and c <= 0,
    "exclusiveMinimum": lambda c: c is not None and c > 0,
    "exclusiveMaximum": lambda c: c is not None and c < 0,
}

# --------------------------------------------------------------------- times

_DATE = r"(\d{4})-(\d\d)-(\d\d)"
_TIME = r"(\d\d):(\d\d)(?::(\d\d)(?:\.(\d{1,9}))?)?"
_ZONE = r"(Z|[+-]\d\d:\d\d)?"


def _day(y, m, d) -> int:
    return (dt.date(int(y), int(m), int(d)) - dt.date(1970, 1, 1)).days * DAY


def _clock(h, m, s, f) -> int:
    h, m, s = int(h), int(m), int(s or 0)
    if h > 23 or m > 59 or s > 59:
        raise ValueError("no time of day")
    return ((h * 60 + m) * 60 + s) * NS + int((f or "0").ljust(9, "0"))


def _shift(z) -> int | None:
    if not z:
        return None
    if z == "Z":
        return 0
    return (1 if z[0] == "+" else -1) * (int(z[1:3]) * 60 + int(z[4:6])) * 60 * NS


def moment(text: str, logical: str, zoned: bool) -> Moment:
    """An ISO text as nanoseconds. ValueError: it is none. Meaningless: a zone where the type has
    none, or a time of day where a day is due."""
    text = str(text)
    if logical == "time":
        if not (m := re.fullmatch(_TIME + _ZONE, text)):
            raise ValueError(text)
        if m[5] and not zoned:
            raise Meaningless("a zone, of a time without one")
        return Moment(_clock(*m.groups()[:4]) - (_shift(m[5]) or 0))
    if not (m := re.fullmatch(f"{_DATE}(?:[T ]{_TIME} ?{_ZONE})?", text)):
        raise ValueError(text)
    at = _day(*m.groups()[:3])
    if m[4] is None:
        return Moment(at)
    if logical == "date":
        raise Meaningless("a time of day, of a day")
    if m[8] and not zoned:
        raise Meaningless("a zone, of a timestamp without one")
    return Moment(at + _clock(*m.groups()[3:7]) - (_shift(m[8]) or 0))  # no zone: UTC


# --------------------------------------------------------------------- equal


def key(value):
    """Two values are one item of a list if these are equal. 1 is 1.0, and the order of an object's
    fields says nothing (JSON Schema). True is not 1."""
    if isinstance(value, bool):
        return "bool", value
    if isinstance(value, float) and not math.isfinite(value):
        return "number", str(float(value))
    if isinstance(value, int | float | Decimal):
        return "number", Fraction(value)
    if isinstance(value, Pairs):
        return "map", frozenset((key(k), key(v)) for k, v in value)
    if isinstance(value, dict):
        return "object", frozenset((k, key(v)) for k, v in value.items())
    if isinstance(value, list):
        return "list", tuple(map(key, value))
    return type(value).__name__, value


def same(value, listed, logical, zoned) -> bool:
    if isinstance(value, bool) or isinstance(listed, bool):
        return value is listed
    if isinstance(value, Moment):
        return value == moment(listed, logical, zoned)
    if isinstance(value, int | float | Decimal):
        if isinstance(value, float) and not math.isfinite(value):
            return False
        return Fraction(value) == beside(listed, value)
    if isinstance(listed, int | float):
        raise Meaningless("a number in a list of texts")
    return value == (listed.encode() if isinstance(value, bytes) else listed)


# ------------------------------------------------------------------- what can be asked

DIGITS = 38
_BOUNDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")


def _digits(given) -> int | None:
    """How many digits a written number has. None: it is no number."""
    try:
        text = format(Decimal(str(given)), "f")
    except (InvalidOperation, ValueError):
        return None
    whole, _, part = text.lstrip("-").partition(".")
    return len(whole.lstrip("0") + part.rstrip("0")) or 1


def supported(doc, kind: str) -> bool:
    """Whether each option of this column has one meaning the judge can decide."""
    logical = doc.get("logicalType")
    options = doc.get("logicalTypeOptions") or {}
    if any(
        name in options and (wide := _digits(options[name])) is not None and wide > DIGITS
        for name in _BOUNDS
    ):
        return False
    if "multipleOf" in options and (
        (_digits(options["multipleOf"]) or 0) > DIGITS or kind in ("FLOAT", "DOUBLE", "JSON")
    ):
        return False
    if (
        options.get("uniqueItems")
        and kind == "JSON"
        and (doc.get("items") or {}).get("logicalType") != "string"
    ):
        return False
    return not (
        logical == "date" and str(kind).startswith("TIMESTAMP") and set(options) & set(_BOUNDS)
    )


# ------------------------------------------------------------------- options


def option(name, given, value, logical, zoned) -> bool:
    """Whether a value that is there keeps one of the logicalTypeOptions."""
    if name in HOLDS:
        if isinstance(value, Moment):
            limit = moment(given, logical, zoned)
            if logical == "date":
                value = Moment(value - value % DAY)  # the day that a timestamp is on
            return HOLDS[name](compare(value, limit))
        return HOLDS[name](compare(value, given))
    if name == "multipleOf":
        return Fraction(value) % said(given) == 0
    if name == "pattern":
        value = value.decode() if isinstance(value, bytes) else value
        return re.search(re.sub(r"(?<!\\)\$", r"\\Z", given), value, re.ASCII) is not None
    if name == "uniqueItems":
        held = [key(v) for v in value if v is not None]
        return not given or len(set(held)) == len(held)
    if name == "required":
        held = dict(value)
        return all(held.get(one) is not None for one in given)
    return SIZES[name[:3]](len(value), given)


SIZES = {"min": operator.ge, "max": operator.le, "dim": operator.eq}  # of dimensions, all of them


def of_type(value, logical) -> bool:
    """Whether a value of a JSON is what its field says."""
    if logical in ("number", "integer"):
        number = isinstance(value, int | Decimal) and not isinstance(value, bool)
        return number and (logical == "number" or Fraction(value).denominator == 1)
    if logical in ("date", "timestamp", "time"):
        try:
            return isinstance(value, str) and moment(value, logical, True) is not None
        except (ValueError, Meaningless):
            return False
    kinds = {"string": str, "boolean": bool, "array": list, "object": dict, "map": dict}
    kinds["vector"] = list
    return isinstance(value, kinds[logical])


def as_typed(value, logical, json):
    """A value of a JSON as its field's type. A number there is a DOUBLE (documented)."""
    if not json:
        return value
    if logical in ("number", "integer"):
        return float(value)
    if logical in ("date", "timestamp", "time"):
        return moment(value, logical, True)
    return value


# ------------------------------------------------------------------ a column


def asked(doc, value, logical, json, zoned, fits=True) -> dict[str, bool]:
    """Each promise of one value: is it broken?"""
    options = {k: v for k, v in (doc.get("logicalTypeOptions") or {}).items()}
    names = [k for k in options if k not in ("timezone", "defaultTimezone")]
    if value is None or not fits:
        return dict.fromkeys(names, False) | ({"enum": False} if doc.get("enum") else {})
    found = {n: not option(n, options[n], value, logical, zoned) for n in names}
    if doc.get("enum"):
        found["enum"] = not any(same(value, e["value"], logical, zoned) for e in doc["enum"])
    return found


def inner(doc, value, json):
    """(step, doc, every value there) one level down, of one value that is there."""
    fits = {"properties": dict, "items": list, "map": (dict, Pairs)}
    for field in doc.get("properties") or []:
        ok = isinstance(value, fits["properties"])
        yield f".{field['name']}", field, [value.get(field["name"])] if ok else []
    if items := doc.get("items"):
        yield "[]", items, list(value) if isinstance(value, list) else []
    if sides := doc.get("map"):
        value = Pairs(value.items()) if isinstance(value, dict) else value
        pairs = value if isinstance(value, Pairs) else []
        yield "{key}", sides["key"], [k for k, _ in pairs]
        yield "{value}", sides["value"], [v for _, v in pairs]


def broken(doc, kind_json: bool, zoned: bool, value) -> dict[str, dict[str, bool]]:
    """By path, each promise and whether this row breaks it."""
    logical = doc["logicalType"]
    top = asked(doc, value, logical, kind_json, zoned, not kind_json or of_type(value, logical))
    if doc.get("required"):
        top["not_null"] = value is None
    if kind_json and value is not None:
        top["type"] = not of_type(value, logical)
    found = {doc["name"]: top}
    level = [(doc["name"], doc, [value])]
    while level:
        path, outer, values = level.pop(0)
        steps = [one for v in values if v is not None for one in inner(outer, v, kind_json)]
        for step, part in _steps(outer):
            there = [v for name, _, held in steps if name == step for v in held]
            # The names of an object are texts, and no values of a JSON.
            found[path + step] = _of_part(part, there, kind_json, step != "{key}", zoned)
            level.append((path + step, part, there))
    return found


def _of_part(part, there, kind_json, has_type, zoned) -> dict[str, bool]:
    """Each promise of one part, and whether one of its values breaks it."""
    tells = asked(part, None, part["logicalType"], kind_json, zoned)
    for value in there:
        if value is None:
            continue
        for name, says in _of_value(part, value, kind_json, has_type, zoned).items():
            tells[name] = tells.get(name, False) or says
    if part.get("required"):
        tells["required"] = any(value is None for value in there)
    return tells


def _of_value(part, value, kind_json, has_type, zoned) -> dict[str, bool]:
    of, reads = part["logicalType"], kind_json and has_type
    fits = not reads or of_type(value, of)
    read = as_typed(value, of, reads) if fits else value
    found = asked(part, read, of, kind_json, kind_json or zoned, fits)
    return found | ({"type": not fits} if reads else {})


def _steps(doc):
    for field in doc.get("properties") or []:
        yield f".{field['name']}", field
    if doc.get("items"):
        yield "[]", doc["items"]
    if sides := doc.get("map"):
        yield "{key}", sides["key"]
        yield "{value}", sides["value"]
