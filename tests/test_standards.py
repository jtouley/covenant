"""The schema in Rust is asked first, and only its yes counts: it says it of nothing that the
validator whose words a refusal has would refuse."""

import copy
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema_rs import Draft201909Validator

from covenant import standards
from covenant.standards import is_sound, problems

ROOT = Path(__file__).parents[1]
WORDS: tuple[standards.Kind, ...] = ("odcs", "odps", "odps v1.1.0")
SOUND = {"apiVersion": "v3.2.0", "kind": "DataContract", "id": "x", "version": "1.0.0"}
SOUND |= {"status": "active"}
TEMPLATE = ROOT / "src/covenant/template"


def documents() -> list[tuple[standards.Kind, dict]]:
    """Those of the template and the whole contract in the docs, as JSON would carry them."""
    text = (ROOT / "docs/contracts.md").read_text()
    whole = [b for b in re.findall(r"```yaml\n(.*?)```", text, re.DOTALL) if "id: visits" in b]
    whole += [f.read_text() for f in sorted(TEMPLATE.rglob("*.odcs.yaml"))]
    products = [f.read_text() for f in sorted(TEMPLATE.rglob("*.odps.yaml"))]
    given = [("odcs", one) for one in whole]
    given += [(kind, one) for one in products for kind in ("odps", "odps v1.1.0")]
    return [(kind, json.loads(json.dumps(yaml.safe_load(t), default=str))) for kind, t in given]


def places(value: Any, path: tuple = ()) -> Iterator[tuple[tuple, Any]]:
    yield path, value
    if isinstance(value, list):
        value = dict(enumerate(value))
    for step, inner in value.items() if isinstance(value, dict) else ():
        yield from places(inner, (*path, step))


def instead_of(value: Any) -> dict[str, Any]:
    """What to put in a value's place, by what is wrong with it. `...` leaves it out."""
    given = {"another type": 12345 if isinstance(value, str) else "x"}
    given |= {"another text": "not a.date #/ url", "nothing": None, "left out": ...}
    return given | ({"one more": value | {"zzUnknown": 1}} if isinstance(value, dict) else {})


def with_one(document: dict, path: tuple, instead: Any) -> dict:
    made = holder = copy.deepcopy(document)
    for step in path[:-1]:
        holder = holder[step]
    if instead is ...:
        holder.pop(path[-1])
    else:
        holder[path[-1]] = instead
    return made


def broken(document: dict) -> Iterator[tuple[str, dict]]:
    """The document with one thing wrong, once for each kind of place in it."""
    kinds = {
        tuple("[]" if isinstance(step, int) else step for step in path): (path, value)
        for path, value in places(document)
        if path
    }
    for path, value in kinds.values():
        for what, instead in instead_of(value).items():
            yield f"{what} at {'/'.join(map(str, path))}", with_one(document, path, instead)


@pytest.mark.parametrize(("kind", "document"), documents())
def test_the_quick_answer_is_the_one_of_the_validator(kind, document) -> None:
    assert is_sound(kind, json.dumps(document))
    validator, refused = standards._validator(kind), 0
    for what, made in broken(document):
        sound = next(validator.iter_errors(made), None) is None
        validator.forget()
        assert is_sound(kind, json.dumps(made)) == sound, what
        refused += not sound
    assert refused > 20


def test_a_refusal_has_the_words_of_the_validator() -> None:
    document = {"apiVersion": "v3.2.0", "kind": "DataContract", "id": 1, "version": 1}
    said = ["id: 1 is not of type 'string'", "version: 1 is not of type 'string'"]
    assert problems("odcs", document) == said


@pytest.mark.parametrize("number", [float("nan"), float("inf")])
def test_a_number_that_json_has_not_is_judged_as_before(number) -> None:
    """Rust reads them as null and would refuse them."""
    column = {"name": "c", "logicalType": "number", "logicalTypeOptions": {"minimum": number}}
    document = SOUND | {"schema": [{"name": "t", "properties": [column]}]}
    assert not is_sound("odcs", json.dumps(document)) and problems("odcs", document) == []


def patterns(given: Any) -> Iterator[str]:
    for _, value in places(given):
        if isinstance(value, dict) and isinstance(value.get("pattern"), str):
            yield value["pattern"]


SCHEMAS = {k: standards.load_schema(k, standards.FOLDER / standards.SCHEMAS[k]) for k in WORDS}
PATTERNS = sorted({one for schema in SCHEMAS.values() for one in patterns(schema)})


@pytest.mark.parametrize("pattern", PATTERNS)
def test_each_pattern_reads_every_character_alike_or_is_left_to_python(pattern) -> None:
    """Python and Rust differ in what white space is, so all of Unicode is asked for."""
    quick, words = Draft201909Validator({"pattern": pattern}), re.compile(pattern)
    apart = set()
    for number in {*range(0x110000)} - {*range(0xD800, 0xE000)}:
        for form in ("a{}b", "a/{}b", "a.{}b", "sftp://{}"):
            text = form.format(chr(number))
            if quick.is_valid(text) and words.search(text) is None:
                apart.add(json.dumps(chr(number)))
    assert {one for one in apart if not standards._READ_APART.search(one)} == set()


@pytest.mark.parametrize("character", ["\x1c", "\x1d", "\x1e", "\x1f", "\x85", " ", "\u2028"])
def test_an_id_with_white_space_is_refused_whichever_it_is(character) -> None:
    document = SOUND | {"schema": [{"name": "t", "id": f"a{character}b"}]}
    (said,) = problems("odcs", document)
    assert "schema/0/id: " in said and "does not match" in said


NUMBERS = [0, -0.0, 1.0, 1.5, -1, True, 2**53 + 1, 2**64, 10**400, 1e308, 5e-324, -(2**70)]


@pytest.mark.parametrize("number", NUMBERS)
def test_a_number_of_any_size_is_judged_alike(number) -> None:
    """At each place of the whole contract where the schema says something of a number."""
    validator = standards._validator("odcs")
    options = {"minimum": number, "maximum": number, "multipleOf": number, "minLength": number}
    given = [
        {"logicalTypeOptions": options},
        {"primaryKeyPosition": number},
        {"examples": [number]},
    ]
    given += [{"logicalTypeOptions": {name: number}} for name in options]
    given += [{"tags": ["a", "a"]}, {"classification": number}]
    for one in given:
        for kind in ("number", "integer", "string", "array"):
            column = {"name": "c", "logicalType": kind} | one
            document = SOUND | {"schema": [{"name": "t", "properties": [column]}]}
            sound = next(validator.iter_errors(json.loads(json.dumps(document))), None) is None
            validator.forget()
            assert is_sound("odcs", json.dumps(document)) <= sound, (kind, one)
