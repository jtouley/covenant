"""What `elements` gives is a key too: `via`, `joins` and `matching` name it."""

import pytest
from models import ROWS, built, run, table

from covenant.contracts import ContractError

# One spelling is of no taste. Two notes of the fourth cup are the same, and one is empty.
TASTES = "('sour', 'acid'), ('sweet', null), ('odd', 'x')) t(word, taste)"
STEPS = "('a', 1, 'first'), ('b', 3, 'third'), ('b', 1, 'one')) t(shop, step, called)"
SPREAD = {"of": "notes", "element": "note", "position": "place"}
OF_STEP = {"model": "int_steps", "on": {"shop": "shop", "step": "place"}}
ONE = {"cup": "INTEGER!", "place": "INTEGER!"}
NOTE = ("VARCHAR", {"to": "int_tastes.word"})
TASTE = ("VARCHAR", {"from": "int_tastes.taste", "via": "note"})


@pytest.fixture
def notes(cups):
    table(cups, "int_tastes", {"word": "VARCHAR!", "taste": "VARCHAR"})
    table(cups, "int_steps", {"shop": "VARCHAR!", "step": "INTEGER!", "called": "VARCHAR"})
    return cups


def made(shop, fields: dict, **customs) -> list[tuple]:
    table(shop, "int_made", fields, **({"source": "int_cups", "elements": SPREAD} | customs))
    shop.generate()  # judges the SQL
    given = {**ROWS, "int_tastes": TASTES, "int_steps": STEPS}
    return sorted(run(built(shop, "int_made"), given), key=str)


def by_hand(sql: str) -> list[tuple]:
    given = {**ROWS, "int_tastes": TASTES, "int_steps": STEPS}
    return sorted(run(sql, given), key=str)


LIST = "from int_cups as c cross join unnest(c.notes) with ordinality as e(note, place)"


def test_an_element_and_its_place_reach_other_models(notes) -> None:
    fields = {
        **ONE,
        "note": NOTE,
        "called": ("VARCHAR", {"from": "of_step.called"}),
        "taste": TASTE,
        "is_known": ("BOOLEAN", {"matching": {"model": "int_tastes", "on": {"word": "note"}}}),
    }
    found = made(notes, fields, joins={"of_step": OF_STEP})
    assert found == by_hand(f"""
        select c.cup, e.place, e.note, s.called, t.taste, t.word is not null {LIST}
        left join int_steps as s on s.shop = c.shop and s.step = e.place
        left join int_tastes as t on t.word = e.note""")
    # An element that is empty finds nothing, and its row stays.
    assert (4, 2, None, None, None, False) in found and len(found) == 5


def test_an_expression_takes_the_element_and_its_place(notes) -> None:
    """Of another list beside it, say, the value in the same place."""
    fields = {**ONE, "note": "VARCHAR", "same": ("VARCHAR", {"expression": "notes[place]"}),
              "said": ("VARCHAR", {"expression": "upper(note) || place"})}  # fmt: skip
    found = made(notes, fields)
    assert found == by_hand(
        f"select c.cup, e.place, e.note, e.note, upper(e.note) || e.place {LIST}"
    )


def test_dbt_finds_no_with_clause_where_a_list_is_spread(notes) -> None:
    """dbt puts what an ephemeral parent or a unit test brings behind the first WITH it finds."""
    table(notes, "int_made", {**ONE, "note": NOTE}, source="int_cups", elements=SPREAD)
    assert "with" not in built(notes, "int_made").lower().split()


def test_a_join_of_the_source_stays_before_the_elements(notes) -> None:
    table(notes, "int_shops", {"shop": "VARCHAR!", "city": "VARCHAR"})
    fields = {**ONE, "note": NOTE, "taste": TASTE, "city": ("VARCHAR", {"from": "of_shop.city"})}
    joins = {"of_shop": {"model": "int_shops", "on": {"shop": "shop"}}}
    table(notes, "int_made", fields, source="int_cups", elements=SPREAD, joins=joins)
    sql = built(notes, "int_made")
    assert (
        sql.index(" AS j2 on ") < sql.index("cross join (select unnest") < sql.index(" AS j1 on ")
    )


def test_rows_stay_by_what_an_element_finds(notes) -> None:
    acid = ("BOOLEAN", {"expression": "taste = 'acid'"})
    fields = {**ONE, "note": NOTE, "taste": TASTE, "is_acid": acid}
    asked = f"select c.cup, e.place, e.note, t.taste, true {LIST} join int_tastes as t"
    kept = made(notes, fields, keep=["is_acid"])
    assert kept == by_hand(f"{asked} on t.word = e.note where t.taste = 'acid'")
    del fields["is_acid"], fields["taste"]
    match = {"model": "int_tastes", "on": {"word": "note"}}
    kept = made(notes, fields, matching=[match | {"rows": "drop"}])
    assert kept == by_hand(f"""select c.cup, e.place, e.note {LIST}
        where not exists (select 1 from int_tastes as t where t.word = e.note)""")
    assert kept == [(4, 2, None)]


def test_a_name_that_the_source_has_too_is_refused_as_a_key(notes) -> None:
    fields = {"cup": "INTEGER!", "place": "INTEGER!", "grade": NOTE}
    spread = SPREAD | {"element": "grade"}
    assert len(made(notes, fields, elements=spread)) == 5  # it is no key here, so it may be there
    clash = "grade is a column of int_cups and what elements gives here"
    match = {"model": "int_tastes", "on": {"word": "grade"}}
    of_word = {"of_word": {"model": "int_tastes", "on": {"word": "grade"}}}
    for column, customs in (
        (("VARCHAR", {"from": "int_tastes.taste", "via": "grade"}), {}),
        (("VARCHAR", {"from": "of_word.taste"}), {"joins": of_word}),
        ("BOOLEAN", {"matching": [match | {"rows": "keep"}]}),
    ):
        with pytest.raises(ContractError, match=clash):
            more = {} if column == "BOOLEAN" else {"taste": column}
            made(notes, fields | more, elements=spread, **customs)


@pytest.mark.parametrize(
    ("fields", "joins", "said"),
    [
        ({"note": "VARCHAR", "taste": TASTE}, None,
         r"no foreign key on int_made.note reaches the primary key of int_tastes. Declare it"),
        ({"note": NOTE, "taste": ("VARCHAR", {"from": "int_tastes.taste"})}, None,
         "int_cups declares no foreign key that reaches int_tastes. note does: say via: note"),
        ({"note": NOTE, "taste": ("VARCHAR", {"from": "int_tastes.taste", "via": "grade"})}, None,
         "int_cups declares no foreign key"),
        ({"note": NOTE, "called": ("VARCHAR", {"from": "of_step.called"})},
         {"of_step": {"model": "int_steps", "on": {"shop": "shop", "step": "note"}}},
         "of_step compares int_made.note, a VARCHAR, with step, a INTEGER"),
        ({"note": NOTE, "taste": ("VARCHAR", {"from": "of_word.taste"})},
         {"of_word": {"model": "int_tastes", "on": {"word": "note"}}},
         "the contracts declare that key.*int_tastes.<column>, with via: note"),
    ],
)  # fmt: skip
def test_a_key_that_nothing_declares_or_that_is_said_twice(notes, fields, joins, said) -> None:
    with pytest.raises(ContractError, match=said):
        made(notes, {**ONE, **fields}, **({"joins": joins} if joins else {}))
