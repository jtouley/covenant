"""YAML as JSON text, for the SQL that `elements` with `read: yaml` writes (words.py). The dbt
plugin gives DuckDB the function, so a build needs no extension from elsewhere.

Bare words are YAML 1.2's core schema: only true and false are truths, so `on` is a text, and so is
`1:30`. A key stays a text as it is written, and one said twice stays twice. A merge key (`<<`) is a
key like any other. Several documents are a list of them, and none is null.

What cannot be read gives nothing, never a part: text that is no YAML, a value that holds itself,
more than 2 MB, nested more than 100 deep, or aliases that make more than a million values or 20 MB
of it.
"""

import json
import re
from collections.abc import Iterator
from typing import Any

import duckdb
import yaml
from duckdb.func import SPECIAL

NAME = "covenant_yaml_json"
MOST_BYTES, MOST_DEEP, MOST_VALUES = 2_000_000, 100, 1_000_000
MOST_SAID = 10 * MOST_BYTES  # characters of JSON, which aliases can make of a short text

_BOOLS = {"true": "true", "True": "true", "TRUE": "true"}
_BOOLS |= {"false": "false", "False": "false", "FALSE": "false"}
_NULLS = ("", "~", "null", "Null", "NULL")
_INTEGER = re.compile(r"[-+]?[0-9]+")
_OCTAL_OR_HEX = re.compile(r"0o[0-7]+|0x[0-9a-fA-F]+")
_FLOAT = re.compile(r"[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?")
_SPECIAL = {".inf": '"Infinity"', "+.inf": '"Infinity"', "-.inf": '"-Infinity"', ".nan": '"NaN"'}


_TAGS = "tag:yaml.org,2002:"
_PLAIN = "plain"  # a bare word with no tag of its own
_CORE = (_PLAIN, f"{_TAGS}int", f"{_TAGS}float", f"{_TAGS}bool", f"{_TAGS}null")


class _Unreadable(ValueError):
    pass


class _Loader(yaml.SafeLoader):  # type: ignore[misc]  # PyYAML has no types
    """PyYAML's, which says of a bare word only that it is one: what it is, this module says."""

    def resolve(self, kind: type[yaml.Node], value: str | None, implicit: Any) -> str:
        if kind is yaml.ScalarNode and implicit[0]:
            return _PLAIN
        return str(super().resolve(kind, value, implicit))


def _text(value: str) -> str:
    # JSON writes a character beyond the first plane as a pair of surrogates, and PyYAML keeps
    # them two. A half that has no other is no character, and decoding refuses it (a ValueError).
    whole = value.encode("utf-16", "surrogatepass").decode("utf-16")
    return json.dumps(whole, ensure_ascii=False)


def _scalar(node: yaml.ScalarNode) -> str:
    """A quoted or block scalar is a text, and so is one tagged !!str; a plain one is what the
    core schema says it is."""
    text = node.value
    tagged_otherwise = node.tag not in (*_CORE, f"{_TAGS}str")
    if not (node.tag in _CORE or (tagged_otherwise and node.style is None)):
        return _text(text)
    if text in _NULLS:
        return "null"
    if said := _BOOLS.get(text) or _SPECIAL.get(text.lower()):
        return said
    if _INTEGER.fullmatch(text):
        return str(int(text))
    if _OCTAL_OR_HEX.fullmatch(text):
        return str(int(text, 0))
    if not _FLOAT.fullmatch(text):
        return _text(text)
    said = json.dumps(float(text))  # a number too large is infinite, and a text as .inf is
    return f'"{said}"' if "Infinity" in said else said


def _key(node: yaml.Node) -> str:
    if not isinstance(node, yaml.ScalarNode):
        raise _Unreadable("a key that is a list or a mapping")
    return _text("" if node.tag in _CORE and node.value in _NULLS else node.value)


class _Writer:
    def __init__(self) -> None:
        self.left = MOST_VALUES
        self.room = MOST_SAID
        self.open: set[int] = set()

    def said(self, text: str) -> str:
        self.room -= len(text)
        if self.room < 0:
            raise _Unreadable("aliases that make too much text")
        return text

    def value(self, node: yaml.Node) -> Iterator[str]:
        self.left -= 1
        if self.left < 0 or len(self.open) >= MOST_DEEP or id(node) in self.open:
            raise _Unreadable("too large, too deep or a value that holds itself")
        if isinstance(node, yaml.ScalarNode):
            yield self.said(_scalar(node))
            return
        self.open.add(id(node))
        listed = isinstance(node, yaml.SequenceNode)
        yield "[" if listed else "{"
        for place, one in enumerate(node.value):
            yield "," if place else ""
            if listed:
                yield from self.value(one)
            else:
                yield f"{self.said(_key(one[0]))}:"
                yield from self.value(one[1])
        yield "]" if listed else "}"
        self.open.discard(id(node))


def to_json(text: str | None) -> str | None:
    """The JSON of a YAML text, or None where there is none to read or it cannot be read."""
    if text is None or len(text.encode()) > MOST_BYTES:
        return None
    try:
        writer = _Writer()
        documents = list(yaml.compose_all(text, Loader=_Loader))
        said = ["".join(writer.value(node)) for node in documents]
    # int() refuses a number of thousands of digits with a ValueError, as _Unreadable is one.
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
    if len(said) > 1:
        return f"[{','.join(said)}]"
    return said[0] if said else "null"


def register(con: duckdb.DuckDBPyConnection) -> None:
    """Give the database of `con` the function, where it has not got it."""
    asked = "SELECT 1 FROM duckdb_functions() WHERE function_name = ?"
    if not con.execute(asked, [NAME]).fetchone():
        con.create_function(NAME, to_json, ["VARCHAR"], "VARCHAR", null_handling=SPECIAL)
