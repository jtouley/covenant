"""`pairs`: a row for every match between two tables, and what is no pair or no single step."""

import pytest
from builds import ask, land
from models import built, run, table

from covenant.build.run import build as run_build
from covenant.contracts import ContractError
from covenant.lint import sql as gate

WINES = {"wine_id": "INTEGER!", "maker_key": "VARCHAR", "place": "VARCHAR*", "active": "BOOLEAN"}
REVIEWS = {
    "review_id": "INTEGER!",
    "maker_key": "VARCHAR",
    "place": "VARCHAR",
    "score": "INTEGER",
    "active": "BOOLEAN",
}
ROWS = {
    "int_wines": """
(1, 'a', 'barolo cannubi', true), (2, 'a', 'barbaresco', true), (3, 'b', 'chablis', true),
(4, null, 'chablis', true)) t(wine_id, maker_key, place, active)""",
    "int_reviews": """
(10, 'a', 'barolo', 90, true), (11, 'a', 'barolo cannubi', 95, true), (12, 'a', 'x', 80, true),
(13, null, 'chablis', 70, true), (14, 'c', 'chablis', 60, true)
) t(review_id, maker_key, place, score, active)""",
}
REVIEW = {"model": "int_reviews", "on": {"maker_key": "maker_key"}}
KEY = {"wine_id": "INTEGER!", "review_id": ("INTEGER!", {"from": "review.review_id"})}
ORDERS = "select count(*) from intermediate.int_orders group by status"
FILTER = "starts_with(place, review.place)"


@pytest.fixture
def wines(shop):
    table(shop, "int_wines", WINES)
    table(shop, "int_reviews", REVIEWS)
    return shop


def made(shop, fields=KEY, **customs) -> list[tuple]:
    said = {"source": "int_wines", "pairs": {"review": REVIEW}, "filter": FILTER} | customs
    table(shop, "int_made", fields, **said)
    shop.generate()
    return sorted(run(built(shop, "int_made"), ROWS))


def test_each_match_is_a_row_and_an_empty_value_matches_nothing(wines) -> None:
    assert made(wines) == [(1, 10), (1, 11)]
    assert made(wines, filter=None) == [(1, 10), (1, 11), (1, 12), (2, 10), (2, 11), (2, 12)]
    sql = built(wines, "int_made")
    assert "inner join (select" in sql.lower()
    assert "left join" not in sql.lower()


def test_sql_reads_either_side_and_a_join_may_stand_beside(wines) -> None:
    table(wines, "int_places", {"place": "VARCHAR!", "region": "VARCHAR"})
    fields = KEY | {
        "score": ("INTEGER", {"from": "review.score"}),
        "is_good": ("BOOLEAN", {"expression": "review.score > 85 and active"}),
        "region": ("VARCHAR", {"from": "there.region"}),
    }
    ROWS["int_places"] = "('barolo cannubi', 'piemonte')) t(place, region)"
    there = {"there": {"model": "int_places", "on": {"place": "place"}}}
    assert made(wines, fields, joins=there) == [
        (1, 10, 90, True, "piemonte"),
        (1, 11, 95, True, "piemonte"),
    ]


def test_without_a_shared_column_the_filter_compares_the_two(wines) -> None:
    anything = {"review": {"model": "int_reviews", "on": {}}}
    assert made(wines, pairs=anything) == [(1, 10), (1, 11), (3, 13), (3, 14), (4, 13), (4, 14)]
    for asked in (
        "src.active and review.active",
        "wine_id = 1 or review.score > 80",
        "starts_with(place, review.place) or review.score > 80",
        "place = maker_key",
        None,
    ):
        with pytest.raises(ContractError, match="with on: {} the filter compares a column of"):
            made(wines, pairs=anything, filter=asked)


def test_a_build_counts_the_pairs_and_the_most_for_one_row(shop, capsys) -> None:
    other = {"other": {"model": "int_orders", "on": {"status": "status"}}}
    fields = {"order_id": "VARCHAR!", "other_id": ("VARCHAR!", {"from": "other.order_id"})}
    asked = "order_id <> other.order_id"
    table(shop, "int_alike", fields, source="int_orders", pairs=other, filter=asked)
    shop.sync()
    code = gate.run(shop.root)
    assert (capsys.readouterr().out, code) == ("", 0)
    land(shop, shop.sample)
    found = run_build(shop.project).pairs["int_alike"]
    by_status = [n for (n,) in ask(shop, ORDERS)]
    assert found == {
        "rows": sum(by_status),
        "pairs": sum(n * (n - 1) for n in by_status),
        "most_for_one": max(by_status) - 1,
    }


def test_a_table_is_paired_with_itself(wines) -> None:
    other = {"other": {"model": "int_wines", "on": {"maker_key": "maker_key"}}}
    fields = {"wine_id": "INTEGER!", "other_id": ("INTEGER!", {"from": "other.wine_id"})}
    asked = "wine_id < other.wine_id"
    assert made(wines, fields, pairs=other, filter=asked) == [(1, 2)]


def test_a_part_of_the_key_that_on_makes_equal_counts_once(shop) -> None:
    table(shop, "int_wines", {"maker": "VARCHAR!", "wine": "INTEGER!"})
    table(shop, "int_reviews", {"maker": "VARCHAR!", "review": "INTEGER!"})
    fields = {"maker": "VARCHAR!", "wine": "INTEGER!", "review": ("INTEGER!", {"from": "r.review"})}
    pair = {"r": {"model": "int_reviews", "on": {"maker": "maker"}}}
    table(shop, "int_made", fields, source="int_wines", pairs=pair)
    shop.generate()
    rows = {
        "int_wines": "('a', 1), ('a', 2), ('b', 1)) t(maker, wine)",
        "int_reviews": "('a', 7), ('b', 8)) t(maker, review)",
    }
    assert sorted(run(built(shop, "int_made"), rows)) == [("a", 1, 7), ("a", 2, 7), ("b", 1, 8)]


@pytest.mark.parametrize(
    ("fields", "lacks"),
    [
        ({"wine_id": "INTEGER!"}, "review.review_id"),
        ({"review_id": KEY["review_id"]}, "int_wines.wine_id"),
        # The name is right, and the value is the other side's.
        (KEY | {"wine_id": ("INTEGER!", {"from": "review.score"})}, "int_wines.wine_id"),
        (KEY | {"wine_id": ("INTEGER!", {"expression": "wine_id // 2"})}, "int_wines.wine_id"),
        (KEY | {"wine_id": ("INTEGER!", {"default": 0})}, "int_wines.wine_id"),
    ],
)
def test_a_key_that_does_not_tell_each_pair_is_refused(wines, fields, lacks) -> None:
    with pytest.raises(ContractError, match=f"It lacks {lacks}"):
        made(wines, fields)


def test_both_tables_need_a_key_that_a_build_enforces(wines) -> None:
    table(wines, "int_reviews", REVIEWS | {"review_id": "INTEGER"})
    with pytest.raises(ContractError, match="int_reviews has no primary key that a build enforces"):
        made(wines)


@pytest.mark.parametrize(
    ("on", "said"),
    [
        ({"review_id": "wine_id"}, "on holds the whole primary key of int_reviews"),
        ({"score": "wine_id"}, "on holds the whole primary key of int_wines"),
        ({"maker_key": "wine_id"}, "a INTEGER, with int_reviews.maker_key, a VARCHAR"),
        ({"nothing": "maker_key"}, "no column nothing"),
    ],
)
def test_what_on_compares_is_sound_and_makes_several_rows(wines, on, said) -> None:
    with pytest.raises(ContractError, match=said):
        made(wines, pairs={"review": {"model": "int_reviews", "on": on}})


@pytest.mark.parametrize(
    "given",
    [
        [],
        {},
        "int_reviews",
        {"a": REVIEW, "b": REVIEW},
        {"review": {"model": "int_reviews"}},
        {"review": REVIEW | {"on": {"maker_key": {"value": "a"}}}},
    ],
)
def test_pairs_has_one_shape(wines, given) -> None:
    with pytest.raises(ContractError, match="pairs is {<name>: {model: <model>, on"):
        made(wines, pairs=given)


@pytest.mark.parametrize(
    ("customs", "said"),
    [
        ({"grain": ["wine_id"]}, "pairs and grain are two steps"),
        ({"latest": {"key": ["maker_key"], "order": ["wine_id asc"]}}, "pairs and latest"),
        ({"elements": {"of": "place", "position": "wine_id"}}, "pairs and elements"),
        ({"incremental": {"fingerprint": "place"}}, "pairs and incremental are two steps"),
        ({"history": {"from": "snapshots", "seen": "wine_id"}}, "history"),
    ],
)
def test_a_second_step_is_a_second_model(wines, customs, said) -> None:
    with pytest.raises(ContractError, match=said):
        made(wines, KEY | {"place": "VARCHAR*"}, **customs)


def test_a_column_that_looks_along_the_rows_is_a_second_step(wines) -> None:
    for word, value in (
        ("previous", {"column": "place", "by": ["wine_id"]}),
        ("expression", "row_number() over (order by wine_id)"),
    ):
        kind = "VARCHAR" if word == "previous" else "BIGINT"
        with pytest.raises(ContractError, match="use two models"):
            made(wines, KEY | {"more": (kind, {word: value})})


def test_a_name_that_joins_has_too_is_refused(wines) -> None:
    joins = {"review": {"model": "int_reviews", "on": {"review_id": "wine_id"}}}
    with pytest.raises(ContractError, match="review is a name of pairs and of joins"):
        made(wines, joins=joins)
