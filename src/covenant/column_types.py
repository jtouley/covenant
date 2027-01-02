"""The DuckDB type a contract column has.

A contract may write a DuckDB type (VARCHAR, DECIMAL(18, 2), VARCHAR[], FLOAT[256], JSON) or the
Arrow spelling of a Parquet column (string, list<item: string>, timestamp[us, tz=UTC]). Nested
Arrow types are read from the column's own items and properties, as the contract declares them.

The Arrow table is ported from coffee-data-tracker's dbt_codegen.py.
"""

import json
import re
from collections.abc import Mapping
from functools import cache
from typing import Any

import duckdb
from duckdb.sqltypes import DuckDBPyType

from covenant.sqltext import quote

ARROW = {
    "int8": "TINYINT", "int16": "SMALLINT", "int32": "INTEGER", "int64": "BIGINT",
    "uint8": "UTINYINT", "uint16": "USMALLINT", "uint32": "UINTEGER", "uint64": "UBIGINT",
    "halffloat": "FLOAT", "float": "FLOAT", "double": "DOUBLE",
    "string": "VARCHAR", "large_string": "VARCHAR", "bool": "BOOLEAN", "binary": "BLOB",
    "date32[day]": "DATE",
}  # fmt: skip
ARROW_TIMESTAMP = re.compile(r"timestamp\[(s|ms|us|ns)(, tz=[^\]]+)?\]")
# A type's own words, so the text can be handed to DuckDB to judge: no quote-breaking, no comment.
_TYPE_TEXT = re.compile(r"""[A-Za-z][A-Za-z0-9_ ,()\[\]"]*""")

# ODCS logical types and the DuckDB types that may carry each.
_FITS = {
    "integer": r"(U?(TINY|SMALL|BIG|HUGE)INT|U?INTEGER)",
    "number": r"(DOUBLE|FLOAT|DECIMAL\(.*\)|U?(TINY|SMALL|BIG|HUGE)INT|U?INTEGER)",
    "boolean": r"BOOLEAN",
    "date": r"(DATE|TIMESTAMP.*)",
    "timestamp": r"TIMESTAMP.*",
    "time": r"TIME.*",
    "string": r"(VARCHAR|UUID|ENUM.*|BLOB)",
    "array": r"(.*\]|JSON)",
    "vector": r"(.*\]|JSON)",
    "object": r"(STRUCT.*|MAP.*|JSON|VARCHAR|.*\])",
}


@cache
def canonical(text: str) -> str:
    """DuckDB's own spelling of a type, or ValueError when it is not one."""
    # One that reaches nothing outside itself.
    with duckdb.connect(config={"enable_external_access": "false"}) as con:
        try:
            if is_type_alone(con, text):
                described = con.execute(f"DESCRIBE SELECT CAST(NULL AS {text}) AS c").fetchall()
                return str(described[0][1])
        except duckdb.Error:
            pass
    raise ValueError(f"{text!r} is not a DuckDB type")


def is_type_alone(con: duckdb.DuckDBPyConnection, text: str) -> bool:
    """Whether a text, put into SQL where a type goes, is read as a type and nothing more. Whether
    there is such a type, `canonical` says."""
    return bool(_TYPE_TEXT.fullmatch(text)) and _is_all_of(con, f"CAST(NULL AS {text})")


def _is_all_of(con: duckdb.DuckDBPyConnection, cast: str) -> bool:
    """Whether a text is one cast from its first letter to its last, so that what it casts to is a
    type and nothing more."""
    ((told,),) = con.execute("SELECT json_serialize_sql(?)", [f"SELECT {cast}"]).fetchall()
    read = json.loads(told)
    if read["error"]:
        return False
    (whole, *_) = read["statements"][0]["node"].get("select_list") or [{}]
    return bool(whole.get("class") == "CAST" and whole["query_location_length"] == len(cast))


def duckdb_type(prop: Mapping[str, Any]) -> str:
    """The DuckDB type of one ODCS property (canonical spelling)."""
    physical = str(prop.get("physicalType") or "")
    logical = prop.get("logicalType")
    if physical in ARROW:
        return ARROW[physical]
    if match := ARROW_TIMESTAMP.fullmatch(physical):
        return "TIMESTAMP WITH TIME ZONE" if match[2] else "TIMESTAMP"
    if physical.startswith(("list<", "large_list<")):
        return duckdb_type(prop["items"]) + "[]"
    if physical.startswith("struct<"):
        fields = ", ".join(f"{quote(p['name'])} {duckdb_type(p)}" for p in prop["properties"])
        return canonical(f"STRUCT({fields})")
    if not physical:
        raise ValueError("no physicalType")
    kind = canonical(physical)
    if logical in _FITS and not re.fullmatch(_FITS[logical], kind):
        raise ValueError(f"logicalType {logical} does not match physicalType {physical}")
    return kind


def agrees(prop: Mapping[str, Any], kind: str) -> bool:
    """Whether what a contract says of a field inside a column is the type the column gives it."""
    if prop.get("physicalType"):
        return duckdb_type(prop) == kind
    fits = _FITS.get(str(prop.get("logicalType")))
    return fits is None or re.fullmatch(fits, kind) is not None


def is_nested(kind: str) -> bool:
    return kind.endswith("]") or kind.startswith(("STRUCT", "MAP"))


@cache
def holds_json(kind: str) -> bool:
    """Whether a value of the type is a JSON or has one in it, which DuckDB compares as its text."""
    if not is_nested(kind):
        return kind == "JSON"
    inside = duckdb.type(kind).children
    return any(holds_json(str(one)) for _, one in inside if isinstance(one, DuckDBPyType))


def hashed(name: str, kind: str) -> str:
    """A column as it is given to hash(). DuckDB hashes an empty list, or a struct of nothing, as it
    does no value at all, and 30 days as a month, so those are hashed as they are written."""
    if kind == "INTERVAL" or is_nested(kind):
        return f"cast({quote(name)} as varchar)"
    return quote(name)


def compared_exactly(one: str, other: str) -> bool:
    """Whether DuckDB compares two types value by value: one type, or two of whole numbers. Of a
    text and a number it casts the text, so that 2.4 is 2, and of a DOUBLE and a BIGINT the second.
    It has no exact type for a UHUGEINT beside a number below 0."""
    whole = {one, other} <= {*_WHOLE, *(f"U{kind}" for kind in _WHOLE)} - {"UHUGEINT"}
    return one == other or whole


_DIGITS_OF = {"TINYINT": 3, "SMALLINT": 5, "INTEGER": 10, "BIGINT": 20, "HUGEINT": 39}
_WHOLE = tuple(_DIGITS_OF)


def holds_every(given: str, asked: str) -> bool:
    """Whether every value of one type is a value of its own in another."""
    if given == asked or (given, asked) == ("DATE", "TIMESTAMP"):
        return True
    if given in _WHOLE and asked in _WHOLE:
        return _WHOLE.index(given) < _WHOLE.index(asked)
    sizes = [re.fullmatch(r"DECIMAL\((\d+), ?(\d+)\)", kind) for kind in (given, asked)]
    if None in sizes:
        return False
    (before, had), (after, has) = ((int(m[1]), int(m[2])) for m in sizes if m)
    return has >= had and after - has >= before - had


def carries(given: str, asked: str) -> bool:
    """Whether a value of one type is the same value in another, or stops the build where it is
    too large for it. A number, a text, a day, a time and a truth are each of their own kind."""
    if given == asked or holds_every(given, asked) or {given, asked} == {"JSON", "VARCHAR"}:
        return True
    of, to = (re.fullmatch(r"(.*)\[\d*\]", kind) for kind in (given, asked))
    if of and to:
        return carries(of[1], to[1])
    if asked == "VARCHAR":
        return given == "UUID" or given.startswith("ENUM")
    if asked == "TIMESTAMP":
        return given in ("TIMESTAMP_S", "TIMESTAMP_MS")
    if given in _EXACT:
        return asked == "DOUBLE"  # which holds each FLOAT; no other type holds all of either
    before, after = places(given), places(asked)
    if before is None:
        return False
    if asked in _EXACT:
        return digits(given) <= _EXACT[asked]
    return after is not None and before <= after


# The types that are binary fractions, and hold a number only nearly: how many digits one may have
# and still be the same when it is read back.
_EXACT = {"FLOAT": 6, "DOUBLE": 15}


def digits(kind: str) -> int:
    """How many digits a value of a type of whole numbers or DECIMAL may have."""
    if of := re.fullmatch(r"DECIMAL\((\d+), ?\d+\)", kind):
        return int(of[1])
    return _DIGITS_OF[_signed(kind)]


def _signed(kind: str) -> str:
    return kind.removeprefix("U")


_NUMBERS = frozenset(
    "TINYINT SMALLINT INTEGER BIGINT HUGEINT UTINYINT USMALLINT UINTEGER UBIGINT UHUGEINT "
    "FLOAT DOUBLE".split()
)


def is_number(kind: str) -> bool:
    return kind in _NUMBERS or (kind.startswith("DECIMAL") and not is_nested(kind))


def places(kind: str) -> int | None:
    """How many decimals each value of a type has. None: it is no exact number."""
    if _signed(kind) in _WHOLE:
        return 0
    if of := re.fullmatch(r"DECIMAL\(\d+, ?(\d+)\)", kind):
        return int(of[1])
    return None


def dbt_spelling(kind: str) -> str:
    """As an enforced dbt contract names the type; a struct's field names keep their case."""
    return kind if "STRUCT" in kind.upper() else kind.lower()


def differences(
    asked: Mapping[str, str], held: Mapping[str, str], whose: str, in_a_file: bool = False
) -> list[str]:
    """How the columns that were `asked` for, by name with DuckDB's type, differ from those `whose`
    table holds. The order says nothing. A file has no JSON type, so there JSON is text."""

    def same(one: str, other: str) -> bool:
        return one == other or (in_a_file and {one, other} == {"JSON", "VARCHAR"})

    found = [f"{whose} has no {name}" for name in asked if name not in held]
    found += [f"{whose} has {name}, which is not listed" for name in held if name not in asked]
    return found + [
        f"{name} is {held[name]} in {whose}, not {kind}"
        for name, kind in asked.items()
        if name in held and not same(kind, held[name])
    ]
