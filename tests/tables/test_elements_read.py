"""A text column read by the words that take it apart: `elements` with `read` gives a row for each
line or match, and `capture` and `found` say what a pattern of covenant.yaml finds."""

import random
import re
import time

import pytest
from models import built, run, table

from covenant.contracts import ContractError

LINES = {"of": "body", "read": "lines", "element": "line", "position": "place"}
TICKETS = {
    "of": "body",
    "read": "matches",
    "pattern": "ticket",
    "element": "line",
    "position": "place",
}
TICKET = r"T-[0-9]+"
MADE = {"note": "INTEGER!", "place": "INTEGER!", "line": "VARCHAR"}
# No text, an empty one, a CR before a LF, an empty line in the middle and one at the end.
ODD = [None, "", "one", "one\r\ntwo", "a\n\nb", "ends\n", "\n", "T-1 and T-22, T-1\nnone\nT-3"]


@pytest.fixture
def bodies(shop):
    table(shop, "int_notes", {"note": "INTEGER!", "body": "VARCHAR", "n": "INTEGER"})
    return shop


def sql_text(text: str | None) -> str:
    if text is None:
        return "null"
    return " || ".join(
        "chr(10)" if part == "\n" else "'" + part.replace("'", "''") + "'"
        for part in re.split("(\n)", text)
    )


def rows(texts: list) -> dict[str, str]:
    said = ", ".join(f"({n}, {sql_text(text)}, 1)" for n, text in enumerate(texts))
    return {"int_notes": f"{said}) t(note, body, n)"}


def made(bodies, spread: dict, texts: list) -> list[tuple]:
    table(bodies, "int_made", MADE, source="int_notes", elements=spread)
    bodies.generate()
    return sorted(run(built(bodies, "int_made"), rows(texts)))


def python(texts: list, pieces) -> list[tuple]:
    return sorted(
        (note, place, piece)
        for note, text in enumerate(texts)
        if text is not None
        for place, piece in enumerate(pieces(text), 1)
    )


def split(text: str) -> list[str]:
    return text.split("\n")


def tickets(text: str) -> list[str]:
    return re.findall(TICKET, text)


def random_texts(seed: int) -> list[str]:
    draw = random.Random(seed)  # noqa: S311 - invented texts, the same each time
    parts = ["\n", "\r", " ", "a", "T-", "1", "2", ",", "é", "|", "#"]
    return ["".join(draw.choices(parts, k=draw.randrange(30))) for _ in range(300)]


@pytest.mark.parametrize("texts", [ODD, random_texts(1), random_texts(2)])
def test_a_row_for_each_line(bodies, texts) -> None:
    assert made(bodies, LINES, texts) == python(texts, split)


@pytest.mark.parametrize("texts", [ODD, random_texts(3), random_texts(4)])
def test_a_row_for_each_match_of_a_named_pattern(bodies, texts) -> None:
    bodies.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": TICKET}))
    assert made(bodies, TICKETS, texts) == python(texts, tickets)


def test_a_quote_in_a_pattern_stays_part_of_it(bodies) -> None:
    bodies.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": "it's"}))
    assert made(bodies, TICKETS, ["it's, it's"]) == [(0, 1, "it's"), (0, 2, "it's")]


@pytest.mark.parametrize(
    ("spread", "said"),
    [
        ({**LINES, "of": "n"}, "is INTEGER, and read takes a text"),
        ({**LINES, "read": "words"}, "read is lines, matches, json or yaml"),
        ({**LINES, "pattern": "ticket"}, "pattern, group, line and lastLine go with read: matches"),
        ({k: v for k, v in TICKETS.items() if k != "pattern"}, "read: matches takes pattern"),
        (TICKETS, "covenant.yaml declares no pattern ticket"),
    ],
)
def test_what_it_cannot_read_is_refused(bodies, spread, said) -> None:
    table(bodies, "int_made", MADE, source="int_notes", elements=spread)
    with pytest.raises(ContractError, match=said):
        bodies.generate()


@pytest.mark.parametrize(
    ("pattern", "said"),
    [
        ("a" * 201, "at most 200"),
        ("(", "ticket"),
        ("(?<=a)b", "ticket"),
        # 200 characters that DuckDB takes, and refused only for the group, at once.
        (r"\Q[" + r"\d" * 97 + r"a\E", "has no group 1"),
    ],
)
def test_a_pattern_that_duckdb_cannot_take_is_refused(bodies, pattern, said) -> None:
    bodies.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": pattern}))
    asked = {**TICKETS, "group": 1} if "group" in said else TICKETS
    started = time.monotonic()
    with pytest.raises((ContractError, ValueError), match=said):
        table(bodies, "int_made", MADE, source="int_notes", elements=asked)
        bodies.generate()
    assert time.monotonic() - started < 10


def test_a_group_of_a_match_is_the_element(bodies) -> None:
    """A whole line and what stands in it: a value that a document prints once."""
    stated = r"(?m)^(?:\(as of\) )?Data as of ([A-Z][a-z]+, [0-9]{4})[(]?$"
    bodies.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": stated}))
    texts = [
        "x\nData as of May, 2026\ny",
        "Data as of May, 2026 or so",
        "Data as of May, 2026\nData as of June, 2026",
    ]
    said = made(bodies, {**TICKETS, "group": 1}, texts)
    assert said == [(0, 1, "May, 2026"), (2, 1, "May, 2026"), (2, 2, "June, 2026")]


@pytest.mark.parametrize("group", [2, -1, "1", True])
def test_a_group_that_the_pattern_has_not_is_refused(bodies, group) -> None:
    bodies.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": r"\([^)]*\) [(](a)(?:b)"}))
    table(bodies, "int_made", MADE, source="int_notes", elements={**TICKETS, "group": group})
    with pytest.raises(ContractError, match="group"):
        bodies.generate()


def test_a_value_printed_once_is_one_row_a_file_by_words_that_exist(bodies) -> None:
    """Two different values give two rows of one key, which the key's check refuses."""
    bodies.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": TICKET}))
    table(bodies, "int_made", MADE, source="int_notes", elements=TICKETS)
    once = {
        "note": "INTEGER!",
        "line": "VARCHAR",
        "times": ("BIGINT", {"measure": {"count": "rows"}}),
    }
    table(bodies, "int_once", once, source="int_made", grain=["note", "line"])
    written = bodies.generate()
    checks = written["models/intermediate/int_once.yml"]
    assert "unique" in checks and "note" in checks


# `capture` and `found`, the words of a column that take a pattern too.
# The group is one side of a choice, so a match can leave it out, and it can match an empty text.
GROUPS = r"T-(?:([0-9]*)x|y)?"
FIRST = {"of": "body", "pattern": "ticket", "group": 1}
WORDS = {
    "note": "INTEGER!",
    "first": ("VARCHAR", {"capture": FIRST}),
    "whole": ("VARCHAR", {"capture": {"of": "body", "pattern": "ticket"}}),
    "has": ("BOOLEAN", {"found": {"of": "body", "pattern": "ticket"}}),
}


def judge(text: str | None) -> tuple:
    if text is None:
        return None, None, None
    one = re.search(GROUPS, text)
    return (one[1], one[0], True) if one else (None, None, False)


@pytest.mark.parametrize("seed", [1, 2])
def test_the_first_match_or_nothing(bodies, seed) -> None:
    bodies.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": GROUPS}))
    draw = random.Random(seed)  # noqa: S311 - invented texts, the same each time
    parts = ["T-", "1", "23", "x", "y", " ", "é", "-"]
    texts = [None, "", "T-", "T-x", "T-y", "T-y T-8x", "T-7x T-8x"]
    texts += ["".join(draw.choices(parts, k=draw.randrange(12))) for _ in range(300)]
    table(bodies, "int_made", WORDS, source="int_notes")
    bodies.generate()
    said = ", ".join(f"({n}, {'null' if t is None else repr(t)}, 1)" for n, t in enumerate(texts))
    found = run(built(bodies, "int_made"), {"int_notes": f"{said}) t(note, body, n)"})
    assert sorted(found) == [(n, *judge(t)) for n, t in enumerate(texts)]


@pytest.mark.parametrize(
    ("column", "said"),
    [
        (("VARCHAR", {"capture": {"of": "n", "pattern": "ticket"}}), "capture reads a text"),
        (("VARCHAR", {"capture": {"of": "body"}}), "capture is"),
        (("VARCHAR", {"capture": {**FIRST, "group": 3}}), "has no group 3"),
        (("VARCHAR", {"capture": {**FIRST, "pattern": "other"}}), "declares no pattern other"),
        (("INTEGER", {"capture": FIRST}), "capture gives a VARCHAR"),
        (("VARCHAR", {"found": {"of": "body", "pattern": "ticket"}}), "found gives a BOOLEAN"),
        (("VARCHAR", {"capture": FIRST, "expression": "body"}), "a column has one"),
    ],
)
def test_what_a_word_cannot_say_is_refused(bodies, column, said) -> None:
    bodies.edit("covenant.yaml", lambda d: d.update(patterns={"ticket": GROUPS}))
    table(bodies, "int_made", {"note": "INTEGER!", "x": column}, source="int_notes")
    with pytest.raises(ContractError, match=said):
        bodies.generate()
