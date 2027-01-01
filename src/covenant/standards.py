"""Conformance to the official Open Data Contract and Open Data Product schemas.

The JSON schemas Bitol publishes (Apache 2.0) are packaged unchanged: ODCS v3.2.0 for contracts,
ODPS v1.0.0 and v1.1.0 for data products, whose apiVersion says which. Every document must pass its
own before this library's stricter checks read it, so the files stay readable by any ODCS or ODPS
tool.

Each schema is refused unless its SHA-256 is the one below; nothing is fetched at run time. To
move to a new version, change the file, its name and its hash together.
"""

import hashlib
import json
import re
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Any, Literal

Kind = Literal["odcs", "odps", "odps v1.1.0"]
FOLDER = Path(__file__).parent / "standards"
SCHEMAS = {
    "odcs": "odcs-json-schema-v3.2.0.json",
    "odps": "odps-json-schema-v1.0.0.json",
    "odps v1.1.0": "odps-json-schema-v1.1.0.json",
}
SHA256 = {
    "odcs": "edb41f33ec46e84780e99872ab2bd67f074959d2bf3e9c9fc54e61f8982b0d93",
    "odps": "1724c7a1bba8cbf5da971f2b16a354a5daa79b888b4ef4aeeefd8d3cd7a6d34f",
    "odps v1.1.0": "b7eae1af15b3c6b18e5dffaa2119212acb38ec73286933c76d16c8712e0d90d1",
}


def load_schema(kind: Kind, path: Path) -> dict[str, Any]:
    data = path.read_bytes() if path.is_file() else b""
    if (digest := hashlib.sha256(data).hexdigest()) != SHA256[kind]:
        raise ValueError(
            f"{path.name} is missing or is not the text Bitol published "
            f"(sha256 {digest}, expected {SHA256[kind]})"
        )
    schema: dict[str, Any] = json.loads(data)
    return schema


# White space to Python's `\\s` in the pattern of an id, and none to Rust's. A document that holds
# one is left to Python; tests/contracts/test_standards.py asks both about every character there is.
_READ_APART = re.compile(r"\\u(?:001[c-f]|0085)")


@cache
def _quick(kind: Kind) -> Any:
    """The same schema in Rust, which takes a fiftieth of the time and is asked first. It only ever
    says yes: a document that it finds a fault in, or can't take, is judged below, in its words."""
    from jsonschema_rs import Draft201909Validator

    schema = load_schema(kind, FOLDER / SCHEMAS[kind])
    return Draft201909Validator(schema, validate_formats=False, offline=True)


def is_sound(kind: Kind, text: str) -> bool:
    """Whether Rust finds a JSON text sound. If not, nothing is said of it yet."""
    if _READ_APART.search(text):
        return False
    try:
        return bool(_quick(kind).is_valid(json.loads(text)))
    except ValueError:  # a number that JSON has not, such as an infinity
        return False


@cache
def _validator(kind: Kind) -> Any:
    from jsonschema import Draft201909Validator
    from jsonschema.validators import extend

    return _once_each(extend(Draft201909Validator))(load_schema(kind, FOLDER / SCHEMAS[kind]))


def _once_each(validators: Any) -> Any:
    """These validators, with one made for each part of a schema and not for each time that a
    document meets it, which took most of the time. What they find is the same.

    A schema that marks `unevaluatedProperties` asks the same part about the same value over and
    over, so a value that a part found nothing wrong with is not judged by it again. Both go by
    which object it is: the parts are those of one schema, whose `$ref` all lead to itself, and a
    value is kept for as long as it is known."""
    made: dict[int, Any] = {}
    sound: dict[tuple[int, int], Any] = {}
    one_more = validators.evolve

    def evolve(self: Any, **changes: Any) -> Any:
        schema = changes.get("schema", self.schema)
        if (found := made.get(id(schema))) is None:
            found = made[id(schema)] = one_more(self, **changes)
        return found

    def descend(
        self: Any,
        instance: Any,
        schema: Any,
        path: Any = None,
        schema_path: Any = None,
        resolver: Any = None,
    ) -> Iterator[Any]:
        pair = id(schema), id(instance)
        if pair in sound:
            return
        fault = None
        part = evolve(self, schema=schema, _resolver=resolver or self._resolver)
        for fault in part.iter_errors(instance):
            yield _placed(fault, path, schema_path)
        if fault is None:
            sound[pair] = instance

    validators.evolve, validators.descend, validators.forget = evolve, descend, sound.clear
    return validators


def _placed(fault: Any, path: Any, schema_path: Any) -> Any:
    """The fault, with the step that led to it in the document and in the schema."""
    if path is not None:
        fault.path.appendleft(path)
    if schema_path is not None:
        fault.schema_path.appendleft(schema_path)
    return fault


def problems(kind: Kind, document: Any) -> list[str]:
    """Each place the document breaks the schema, and what is wrong there."""
    # YAML dates and the like are compared as JSON would carry them.
    return list(_problems(kind, json.dumps(document, default=str)))


@cache
def _problems(kind: Kind, text: str) -> tuple[str, ...]:
    """Judged once for each text, whose answer never changes: a build reads every contract several
    times, and this takes nearly all the time of a reading."""
    if is_sound(kind, text):
        return ()
    from jsonschema.exceptions import best_match

    validator = _validator(kind)
    errors = list(validator.iter_errors(json.loads(text)))
    validator.forget()  # the document's values, which are of no use for another
    # One wrong value also makes the schema call its neighbours "unevaluated", though they are
    # fine: said only where nothing else is wrong there.
    real = [list(e.absolute_path) for e in errors if e.validator != "unevaluatedProperties"]
    found = set()
    for error in errors:
        at = list(error.absolute_path)
        if error.validator == "unevaluatedProperties" and any(p[: len(at)] == at for p in real):
            continue
        # The closest branch of an anyOf says what to change; the anyOf does not.
        inner = (best_match(error.context) if error.context else None) or error
        place = "/".join(map(str, inner.absolute_path)) or "(top)"
        found.add(f"{place}: {inner.message[:300]}")
    return tuple(sorted(found))


def conform(kind: Kind, document: Any, where: str) -> None:
    """Raise ValueError naming each place the document breaks the official schema."""
    if found := problems(kind, document):
        raise ValueError(f"{where} does not conform to {SCHEMAS[kind]}: " + "; ".join(found[:5]))


def product_kind(document: Any) -> Kind:
    """The ODPS schema a data product asks for. One that covenant has no schema of fails the first,
    which names its apiVersion."""
    given = document.get("apiVersion") if isinstance(document, dict) else None
    return "odps v1.1.0" if given == "v1.1.0" else "odps"
