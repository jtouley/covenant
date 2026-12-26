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


@cache
def _validator(kind: Kind) -> Any:
    from jsonschema import Draft201909Validator

    return Draft201909Validator(load_schema(kind, FOLDER / SCHEMAS[kind]))


def problems(kind: Kind, document: Any) -> list[str]:
    """Each place the document breaks the schema, and what is wrong there."""
    # YAML dates and the like are compared as JSON would carry them.
    return list(_problems(kind, json.dumps(document, default=str)))


@cache
def _problems(kind: Kind, text: str) -> tuple[str, ...]:
    """Judged once for each text, whose answer never changes: a build reads every contract several
    times, and this takes nearly all the time of a reading."""
    from jsonschema.exceptions import best_match

    errors = list(_validator(kind).iter_errors(json.loads(text)))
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
