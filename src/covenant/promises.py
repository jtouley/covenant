"""What a contract's own fields promise of a column's values, as SQL that is true where one breaks.

A column's logicalTypeOptions limit its values, and `required`, `enum` and the same options under
`properties`, `items` and `map` limit the parts of a list or an object. Each becomes a condition
here, and quality.py makes the checks. What this module does not understand is a ValueError that
names it, so a contract never promises what no build looks at.
"""

import datetime as dt
import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import cache
from typing import Any
from uuid import UUID

import duckdb
from duckdb.sqltypes import DuckDBPyType

from covenant.column_types import (
    agrees,
    digits,
    duckdb_type,
    holds_json,
    is_nested,
    is_number,
    places,
)
from covenant.sqltext import (
    DIGITS,
    IN_UTC,
    WIDER,
    UnsupportedPrecision,
    figures,
    literal,
    number,
    plainly,
    quote,
)
from covenant.written import is_a_moment, pattern

Doc = Mapping[str, Any]

# Options that describe the values and ask nothing of them.
DESCRIBES = frozenset(
    "timezone defaultTimezone elementType distanceMetric embeddingModel embeddingModelVersion "
    "normalized".split()
)
_BOUNDS = {
    "minimum": ("<", "at least"),
    "maximum": (">", "at most"),
    "exclusiveMinimum": ("<=", "above"),
    "exclusiveMaximum": (">=", "below"),
}
# Of a list, a text or an object: how its size is counted, and what is counted.
_SIZES = {
    "minLength": ("<", "at least", "characters"),
    "maxLength": (">", "at most", "characters"),
    "minItems": ("<", "at least", "items"),
    "maxItems": (">", "at most", "items"),
    "dimensions": ("<>", "exactly", "numbers"),
    "minProperties": ("<", "at least", "fields"),
    "maxProperties": (">", "at most", "fields"),
}
_NUMBERS, _TIMES = ("integer", "number"), ("date", "timestamp", "time")
_HOLDS = {
    **dict.fromkeys(_NUMBERS, {*_BOUNDS, "multipleOf"}),
    **dict.fromkeys(_TIMES, set(_BOUNDS)),
    "string": {"minLength", "maxLength", "pattern"},
    "array": {"minItems", "maxItems", "uniqueItems"},
    "vector": {"dimensions"},
    "object": {"minProperties", "maxProperties", "required"},
}
_ORDER = [*_BOUNDS, *_SIZES, "multipleOf", "pattern", "uniqueItems", "required"]
# Of a part of a list or an object, what no check is made of.
_TOLD = ("properties", "items", "map")
_TOP_ONLY = ("unique", "primaryKey", "relationships", "quality")


@dataclass(frozen=True)
class Limit:
    option: str
    broken: str
    said: str  # completes "Every <column>"
    argument: int | float | str | None = None  # numeric bound for dbt


@dataclass(frozen=True)
class Part:
    """A field or the items inside a column, and what its contract promises of them."""

    path: str
    values: str  # SQL: a list of every value it has in one row
    listed: str | None  # the condition of a value its enum does not list
    limits: tuple[Limit, ...]
    customs: tuple[str, ...]

    def broken(self, condition: str) -> str:
        return f"len(list_filter({self.values}, lambda part: {condition})) > 0"


def logical_type(doc: Doc, kind: str) -> str:
    """The contract's logicalType, or the one its DuckDB type has."""
    if doc.get("logicalType"):
        return str(doc["logicalType"])
    known = {"DOUBLE": "number", "FLOAT": "number", "BOOLEAN": "boolean", "DATE": "date"}
    if kind in known:
        return known[kind]
    if kind.endswith("]"):
        return "array"
    starts = {"DECIMAL": "number", "TIMESTAMP": "timestamp", "TIME": "time"}
    starts |= {"STRUCT": "object", "MAP": "object", "JSON": "object"}
    found = next((logical for start, logical in starts.items() if kind.startswith(start)), None)
    return found or ("integer" if kind.endswith(("INT", "INTEGER")) else "string")


# ------------------------------------------------------------------ one value's limits


def _double(given: Any, logical: str, kind: str) -> str:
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


def among(values: Iterable[Any], kind: str) -> list[str]:
    """Values that a contract lists, as SQL to look for one of a column's among them. DuckDB makes
    one type of a list and the column, so each number is held beside the longest of them all."""
    values = list(values)
    if (held := _held(kind)) is None:
        return [_beside(value, kind) for value in values]
    decimals, before = held
    if kind == "UHUGEINT" and (below := [v for v in values if _counts(v) and v < 0]):
        raise ValueError(f"{below[0]} is no {kind}, and DuckDB compares the two as DOUBLE")
    # A text is cast to the column's type, which would round one with more decimals.
    sizes = [figures(v) for v in values if _counts(v) or _rounds(v, decimals)]
    longest = max([decimals, *(len(part) for _, part in sizes)])
    before = max([before, *(len(whole) for whole, _ in sizes)])

    def said(value: Any) -> str:
        if not _counts(value) and not _rounds(value, decimals):
            return literal(value)
        text = number(value, longest, before)
        return literal(value) if isinstance(value, int) else text

    return [said(value) for value in values]


def _beside(value: Any, kind: str) -> str:
    """One value as SQL, for a type in which each stands by itself."""
    if _counts(value) and is_number(kind):
        return number(value) if kind == "FLOAT" else _double(value, "number", kind)
    if value != "" and not is_a_moment(str(value), kind):
        raise ValueError(f"{value} is no {kind}, which would take it for another moment")
    return literal(value)


def _counts(value: Any) -> bool:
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


def _at(given: Any, logical: str, kind: str) -> str:
    """A bound as SQL of the column's own type."""
    if logical in _NUMBERS:
        if (held := _held(kind)) is not None:
            return number(given, *held)
        # DuckDB makes a FLOAT of a limit in digits, as of a rule's, and a DOUBLE of 1e-05. 0.00001
        # as a FLOAT is less than that, so the value at the bound would break it.
        return number(given) if kind == "FLOAT" else _double(given, logical, kind)
    read: Any = {"date": dt.date, "timestamp": dt.datetime, "time": dt.time}[logical]
    read.fromisoformat(str(given))
    of = _JSON_TYPES[logical][0] if kind == "JSON" else str(duckdb.type(kind))
    if not is_a_moment(str(given), of):
        raise ValueError(f"{given} is no {of}, which would take it for another moment")
    if logical == "timestamp" and is_a_moment(str(given), "DATE"):
        raise ValueError(
            f"{given} is a day, and a {of} would take it for its midnight. Give the time too, "
            f"such as {given}T00:00:00"
        )
    return f"CAST({literal(str(given))} AS {of})"


def _size(option: str, value: str, kind: str) -> str:
    if option.endswith("Length"):
        return f"length({value})"
    if option.endswith("Properties"):
        if kind != "JSON" and not kind.startswith("MAP"):
            raise ValueError(f"{option} is counted on a JSON or a MAP column")
        return f"len(json_keys({value}))" if kind == "JSON" else f"cardinality({value})"
    return f"json_array_length({value})" if kind == "JSON" else f"len({value})"


def _off_multiple(value: str, given: Any, kind: str) -> str:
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
    ((made,),) = _bare().execute(f"SELECT typeof({sql})").fetchall()
    if made == "DOUBLE":
        raise UnsupportedPrecision(
            f"a multiple of {given} in a {kind} takes more than the {DIGITS} digits that a DECIMAL "
            f"of DuckDB has ({WIDER})"
        )


def _limit(option: str, given: Any, logical: str, value: str, kind: str) -> Limit:
    if option in _BOUNDS:
        sign, said = _BOUNDS[option]
        written = _at(given, logical, kind)
        broken = f"{value} {sign} {written}"
        if sign.startswith("<") and kind in ("DOUBLE", "FLOAT"):
            # For DuckDB what is no number at all, as 0/0 is, is more than any other.
            broken = f"({broken} OR isnan({value}))"
        argument = in_test(written) if logical in _NUMBERS else None
        return Limit(option, broken, f"is {said} {given}", argument)
    if option in _SIZES:
        sign, said, counted = _SIZES[option]
        broken = f"{_size(option, value, kind)} {sign} {int(given)}"
        return Limit(option, broken, f"has {said} {int(given)} {counted}")
    if option == "multipleOf":
        return Limit(option, _off_multiple(value, given, kind), f"is a multiple of {given}")
    if option == "pattern":
        return Limit(option, f"NOT regexp_matches({value}, {literal(given)})", f"matches {given}")
    if option == "uniqueItems":
        items = f"json_extract_string({value}, '$[*]')" if kind == "JSON" else value
        broken = f"len(list_filter({items}, lambda i: i IS NOT NULL)) <> list_unique({items})"
        return Limit(option, broken if given else "false", "holds no item twice")
    lacking = " OR ".join(f"{_field(value, name, kind)} IS NULL" for name in given)
    return Limit(option, f"{value} IS NOT NULL AND ({lacking})", f"has {', '.join(given)}")


def limits(doc: Doc, value: str, kind: str) -> tuple[Limit, ...]:
    """The condition of each option of a column or a part. A missing value breaks none."""
    logical = logical_type(doc, kind)
    options = {k: v for k, v in (doc.get("logicalTypeOptions") or {}).items() if k not in DESCRIBES}
    if kind.endswith(f"[{options.get('dimensions')}]"):
        del options["dimensions"]  # the type itself holds it
    if unknown := sorted(set(options) - _HOLDS.get(logical, set())):
        hint = ": write a pattern, or a rule" if unknown == ["format"] else ""
        raise ValueError(f"{', '.join(unknown)} of a {logical} is not checked here{hint}")
    _check_sense(doc, options, logical, kind)
    try:
        return tuple(
            _limit(option, options[option], logical, value, kind)
            for option in sorted(options, key=_ORDER.index)
        )
    except (TypeError, ValueError) as exc:
        raise ValueError(f"logicalTypeOptions: {exc}") from None


def _check_sense(doc: Doc, options: Doc, logical: str, kind: str) -> None:
    """Refuse an option that would be asked, and mean something else than it says."""
    of = (doc.get("items") or {}).get("logicalType")
    if options.get("uniqueItems") and holds_json(kind) and (kind, of) != ("JSON", "string"):
        raise ValueError(
            "logicalTypeOptions: uniqueItems in a JSON is asked of texts, as 1 and 1.0 are one "
            "number and the fields of an object have no order. Give its items logicalType: string, "
            "or write a rule"
        )
    if logical == "date" and kind.startswith("TIMESTAMP") and set(options) & set(_BOUNDS):
        raise ValueError(
            f"logicalTypeOptions: a day as the bound of a {kind} is its midnight, so a maximum "
            "would refuse the rest of it. Give logicalType: timestamp, and the time"
        )


# ----------------------------------------------------------------- the parts of a column


# One step down: what it adds to the path, its document, the SQL that takes it from `part`, whether
# that gives many values, and their type.
_Step = tuple[str, Doc, str, bool, str]


def there(value: str, kind: str) -> str:
    """A column's value, where a `null` that a JSON holds is no value at all, also with blanks
    beside it, which DuckDB keeps."""
    if kind != "JSON":
        return value
    return f"CASE WHEN json_type({value}) = 'NULL' THEN NULL ELSE {value} END"


def _field(value: str, name: str, kind: str) -> str:
    if kind != "JSON":
        return f"{value}.{quote(name)}"
    return f"NULLIF(json_extract({value}, {literal(f'$.{quote(name)}')}), 'null')"


def _inside(doc: Doc, path: str, values: str, kind: str) -> Iterator[tuple[str, Doc, str, str]]:
    """Each part one level down: its path, its document, its values and its type."""
    held = f"list_filter({values}, lambda part: part IS NOT NULL)"
    if not any(doc.get(told) for told in _TOLD):
        return
    if kind != "JSON" and not is_nested(kind):
        raise ValueError(f"{path}: a {kind} has no parts to describe")
    down = _in_json(doc) if kind == "JSON" else _in_type(doc, path, kind)
    for step, part, took, many, of in down:
        found = f"list_transform({held}, lambda part: {took})"
        yield f"{path}{step}", part, f"flatten({found})" if many else found, of


def _each(path: str) -> str:
    """Every item, with no value where the JSON has a null, as a typed list has."""
    return f"list_transform(json_extract(part, '{path}'), lambda one: NULLIF(one, 'null'))"


def _in_json(doc: Doc) -> Iterator[_Step]:
    for field in doc.get("properties") or []:
        yield f".{field['name']}", field, _field("part", field["name"], "JSON"), False, "JSON"
    if items := doc.get("items"):
        yield "[]", items, _each("$[*]"), True, "JSON"
    sides = doc.get("map") or {}
    if key := sides.get("key"):
        kind, logical = key.get("physicalType"), key.get("logicalType")
        text = kind is None or duckdb_type({"physicalType": kind}) == "VARCHAR"
        if not text or logical not in (None, "string"):
            raise ValueError(
                f"a key of a map inside a JSON is a text, and not of type {logical or kind}. Give "
                "logicalType: string, and a pattern where only some texts are keys"
            )
        yield "{key}", key, "json_keys(part)", True, "VARCHAR"
    if value := sides.get("value"):
        yield "{value}", value, _each("$.*"), True, "JSON"


def _in_type(doc: Doc, path: str, kind: str) -> Iterator[_Step]:
    children = dict(duckdb.type(kind).children)
    of = {name: str(part) for name, part in children.items() if isinstance(part, DuckDBPyType)}
    fields = [(str(f["name"]), f) for f in doc.get("properties") or []]
    steps = [(name, f".{name}", part, _field("part", name, kind)) for name, part in fields]
    if items := doc.get("items"):
        steps.append(("child", "[]", items, "part"))
    for side, part in (doc.get("map") or {}).items():
        steps.append((side, f"{{{side}}}", part, f"map_{side}s(part)"))
    for name, step, part, took in steps:
        if name not in of:
            raise ValueError(f"{path}{step}: {kind} has no such part")
        if not agrees(part, of[name]):
            said = part.get("physicalType") or part.get("logicalType")
            raise ValueError(f"{path}{step}: said to be {said}, and {kind} holds {of[name]} there")
        yield step, part, took, not step.startswith("."), of[name]


# What a value inside a JSON is read as, by the type its contract gives it, and what JSON has to
# call it. A time without a zone is one of UTC there.
_JSON_NUMBERS = ("BIGINT", "UBIGINT", "HUGEINT", "UHUGEINT", "DOUBLE")
_JSON_TYPES = {
    "string": ("VARCHAR", ("VARCHAR",)),
    "integer": ("DOUBLE", _JSON_NUMBERS),
    "number": ("DOUBLE", _JSON_NUMBERS),
    "boolean": ("BOOLEAN", ("BOOLEAN",)),
    "date": ("DATE", ("VARCHAR",)),
    "timestamp": ("TIMESTAMP WITH TIME ZONE", ("VARCHAR",)),
    "time": ("TIME", ("VARCHAR",)),
    "array": ("JSON", ("ARRAY",)),
    "object": ("JSON", ("OBJECT",)),
    "map": ("JSON", ("OBJECT",)),
    "vector": ("JSON", ("ARRAY",)),
}


def _read(logical: str) -> tuple[str, str]:
    """A part of a JSON as the type its contract gives it, and that it is no such value."""
    kind, called = _JSON_TYPES[logical]
    is_one = f"json_type(part) IN ({', '.join(map(literal, called))})"
    if kind == "JSON":
        return "part", f"NOT {is_one}"
    text = "json_extract_string(part, '$')"
    if kind != "DOUBLE" and (said := pattern(kind)):
        is_one += f" AND regexp_full_match({text}, {literal(said)})"
    value = f"CASE WHEN {is_one} THEN TRY_CAST({text} AS {kind}) END"
    broken = f"{value} IS NULL"
    return value, f"({broken} OR {value} % 1 <> 0)" if logical == "integer" else broken


def _of_json(doc: Doc) -> tuple[str, str, Limit | None]:
    """A part of a JSON to compare, its type, and what its contract promises by naming one."""
    if doc.get("physicalType") not in (None, "JSON"):
        raise ValueError(
            f"physicalType: {doc['physicalType']} is no type inside a JSON. Give logicalType, and "
            "bounds where it has any"
        )
    if (logical := doc.get("logicalType")) is None:
        if doc.get("enum") or doc.get("logicalTypeOptions"):
            raise ValueError("enum and logicalTypeOptions inside a JSON need its logicalType")
        return "part", "object", None
    if logical not in _JSON_TYPES:
        raise ValueError(f"logicalType: {logical} is not checked inside a JSON")
    value, unread = _read(logical)
    said = f"is {'an' if logical[0] in 'aio' else 'a'} {logical}"
    return value, logical, Limit("type", f"part IS NOT NULL AND {unread}", said)


def _listed(doc: Doc, logical: str, kind: str) -> str:
    values = [one["value"] for one in doc.get("enum") or []]
    if values and kind == "JSON":
        if logical == "integer":
            for value in values:
                _double(value, logical, kind)
        kind = _JSON_TYPES[logical][0]
    check_listed(values, logical, "enum")
    return ", ".join(among(values, kind))


# Of each type a value, to ask a condition of: DuckDB works nothing out where no row has one.
_SOME = (
    *("0", "2000-01-01", "10:00:00", "true", "", "[]", "[0]", "{}", "{0=0}", str(UUID(int=0))),
    *(str(2**bits - 1) for bits in (8, 16, 32, 64)),
)


@cache
def _bare() -> duckdb.DuckDBPyConnection:
    con = duckdb.connect(config={"enable_external_access": "false"})
    con.execute(IN_UTC)
    return con


@cache
def fault_of(condition: str, column: str, kind: str) -> str | None:
    """What DuckDB says of a condition on a column that it can't ask, whatever its rows hold."""
    given = f"unnest([{', '.join(f'TRY_CAST({literal(one)} AS {kind})' for one in _SOME)}])"
    try:
        _bare().execute(f"SELECT {condition} FROM (SELECT {given} AS {column})").fetchall()
    except duckdb.Error as exc:
        return str(exc).splitlines()[0]
    return None


def check_listed(values: Iterable[Any], logical: str, what: str) -> None:
    """Refuse a value of another kind than the column's: YAML keeps 1, true and "1" apart."""
    kind: Any = {**dict.fromkeys(_NUMBERS, "a number"), "boolean": "a flag"}.get(logical, "a text")
    for value in values:
        held = "a flag" if isinstance(value, bool) else "a number" if _counts(value) else "a text"
        if held != kind:
            raise ValueError(
                f"{what} values are not of the column's type: {value!r} is no {logical}"
            )


def _part(path: str, doc: Doc, values: str, kind: str) -> Part:
    if asked := [name for name in _TOP_ONLY if doc.get(name)]:
        raise ValueError(f"{path}: {', '.join(asked)} is checked on a column, not inside one")
    value, logical, promised = "part", logical_type(doc, kind), list[Limit]()
    try:
        if kind == "JSON":
            # A value inside JSON has only the type its contract gives it.
            value, logical, typed = _of_json(doc)
            promised += [typed] if typed else []
        found = limits({**doc, "logicalType": logical}, value, kind)
        listed = _listed(doc, logical, kind)
    except ValueError as exc:
        raise ValueError(f"{path}: {exc}") from None
    if doc.get("required"):
        found = (Limit("required", "part IS NULL", "is there"), *found)
    outside = f"part IS NOT NULL AND {value} NOT IN ({listed})" if listed else None
    customs = tuple(str(c["property"]) for c in doc.get("customProperties") or [])
    return Part(path, values, outside, (*promised, *found), customs)


def parts(doc: Doc, column: str, kind: str) -> Iterator[Part]:
    """Every field and item inside a column that its contract describes, at any depth."""
    column = there(column, kind)
    pending = [(str(doc["name"]), doc, f"[{column}]", kind)]
    if kind == "JSON":
        # That it is an array, or an object, and that a required one is no null of JSON.
        whole = {k: doc[k] for k in ("logicalType", "required", *_TOLD) if doc.get(k)}
        if whole and whole.get("logicalType") != "string":
            yield _part(str(doc["name"]), whole, f"[{column}]", kind)
    while pending:
        path, inner, values, of = pending.pop(0)
        for found in _inside(inner, path, values, of):
            yield _part(*found)
            pending.append(found)
