"""Words over the order of rows that were read from a text: `carry`, `span`, and of a match its
`line` and `lastLine`. Each is held to the same thing worked out in Python, over invented texts."""

import random
import re

import pytest
from models import built, run, table

from covenant.contracts import ContractError

SOURCE = {"doc": "VARCHAR!", "n": "BIGINT!", "level": "BIGINT", "said": "VARCHAR"}
KEY = {"doc": "VARCHAR!", "n": "BIGINT!"}


def drawn(seed: int) -> list[tuple]:
    draw = random.Random(seed)  # noqa: S311 - invented rows, the same each time
    return [
        (f"d{doc}", n, draw.choice([None, None, 1, 2, 3, 6, 7]), draw.choice([None, "", "a", "b"]))
        for doc in range(30)
        for n in range(1, draw.randrange(1, 14))
    ]


def values(rows: list[tuple]) -> str:
    said = ", ".join(f"({', '.join('null' if v is None else repr(v) for v in r)})" for r in rows)
    return f"{said}) t(doc, n, level, said)"


@pytest.fixture
def pieces(shop):
    table(shop, "int_lines", SOURCE)
    return shop


def made(pieces, word: dict, kind: str, rows: list[tuple]) -> dict[tuple, object]:
    table(pieces, "int_made", KEY | {"x": (kind, word)}, source="int_lines")
    pieces.generate()
    got = run(built(pieces, "int_made"), {"int_lines": values(rows)})
    return {(doc, n): x for doc, n, x in got}


@pytest.mark.parametrize("seed", [1, 2])
def test_carry_is_the_last_value_so_far(pieces, seed) -> None:
    rows = drawn(seed)
    word = {"carry": {"column": "said", "by": ["n"], "per": ["doc"]}}
    expected, held = {}, {}
    for doc, n, _, said in rows:
        held[doc] = held.get(doc) if said is None else said
        expected[doc, n] = held[doc]
    assert made(pieces, word, "VARCHAR", rows) == expected


@pytest.mark.parametrize("seed", [1, 2])
def test_span_is_the_last_row_before_the_next_heading_as_high(pieces, seed) -> None:
    rows = drawn(seed)
    word = {"span": {"level": "level", "position": "n", "per": ["doc"]}}
    expected = {}
    for doc, n, level, _ in rows:
        if level is None or not 1 <= level <= 6:
            expected[doc, n] = None
            continue
        after = [m for d, m, other, _ in rows if d == doc and m > n and other and other <= level]
        expected[doc, n] = min(after) - 1 if after else max(m for d, m, *_ in rows if d == doc)
    assert made(pieces, word, "BIGINT", rows) == expected


@pytest.mark.parametrize(
    ("word", "said"),
    [
        ({"carry": {"column": "said", "by": ["said"]}}, "can tie"),
        ({"carry": {"column": "said"}}, "carry is"),
        ({"span": {"level": "said", "position": "n", "per": ["doc"]}}, "whole numbers"),
        ({"span": {"level": "level", "position": "n"}}, "can tie"),
        ({"span": {"level": "level"}}, "span is"),
    ],
)
def test_what_they_cannot_say_is_refused(pieces, word, said) -> None:
    with pytest.raises(ContractError, match=said):
        made(pieces, word, "VARCHAR" if "carry" in word else "BIGINT", drawn(1))


PATTERNS = [r"a", r"a\nb", r"(?m)^#.*$", r"b+\n*", r"(?m)x$", r"(?s)a.*?b", "\x01"]


@pytest.mark.parametrize("pattern", PATTERNS)
def test_the_lines_on_which_a_match_starts_and_ends(shop, pattern) -> None:
    draw = random.Random(3)  # noqa: S311 - invented texts, the same each time
    parts = ["\n", "a", "b", " ", "x", "é", "#", "\x01"]
    texts = ["".join(draw.choices(parts, k=draw.randrange(25))) for _ in range(200)]
    shop.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": pattern}))
    table(shop, "int_notes", {"note": "INTEGER!", "body": "VARCHAR"})
    columns = {"note": "INTEGER!", "from_line": "BIGINT", "to_line": "BIGINT", "said": "VARCHAR"}
    spread = {"of": "body", "read": "matches", "pattern": "ticket", "element": "said",
              "line": "from_line", "lastLine": "to_line"}  # fmt: skip
    table(shop, "int_made", columns, source="int_notes", elements=spread)
    shop.generate()
    said = ", ".join(f"({n}, {escaped(t)})" for n, t in enumerate(texts))
    got = run(built(shop, "int_made"), {"int_notes": f"{said}) t(note, body)"})
    expected = [
        (n, t.count("\n", 0, m.start()) + 1, t.count("\n", 0, m.end()) + 1, m[0])
        for n, t in enumerate(texts)
        for m in re.finditer(pattern, t)
    ]
    assert sorted(got) == sorted(expected)


def escaped(text: str) -> str:
    return " || ".join(f"chr({ord(c)})" for c in text) or "''"


@pytest.mark.parametrize(
    ("pattern", "more", "said"),
    [("x*", {"line": "from_line"}, "matches an empty text"),
     ("a", {"line": "said"}, "of its own"),
     ("a", {"line": "from_line", "read": "lines", "pattern": None}, "go with read: matches")],
)  # fmt: skip
def test_a_line_that_cannot_be_said_is_refused(shop, pattern, more, said) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": pattern}))
    table(shop, "int_notes", {"note": "INTEGER!", "body": "VARCHAR"})
    columns = {"note": "INTEGER!", "from_line": "BIGINT", "said": "VARCHAR"}
    spread = {"of": "body", "read": "matches", "pattern": "ticket", "element": "said"} | more
    spread = {name: value for name, value in spread.items() if value is not None}
    table(shop, "int_made", columns, source="int_notes", elements=spread)
    with pytest.raises(ContractError, match=said):
        shop.generate()
