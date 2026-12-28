"""`queries`: an app asks with the SQL that a build ran, over rows of its own."""

import datetime as dt
import json
import shutil

import duckdb
import pytest
from builds import HEADER, KEPT, SERVED, ask, land, pushed, row, served
from models import table

from covenant.ask import AskError, Query
from covenant.build import questions, run
from covenant.contracts import ContractError
from covenant.lake import remote

ORDERS = {
    "order_id": "VARCHAR!",
    "ordered_on": "DATE",
    "status": "VARCHAR",
    "amount": "DECIMAL(18,2)",
}
WEIGHTS = {"status": "VARCHAR!", "orders": ("BIGINT", {"measure": {"count": "rows"}})}
NOTES = {"order_id": "VARCHAR!", "note": ("VARCHAR", {"expression": "'seen'"})}
STEP = {
    "order_id": "VARCHAR!",
    "ordered_on": "DATE",
    "status": "VARCHAR",
    "is_dear": ("BOOLEAN", {"expression": "src.amount >= $dear"}),
}
ANSWERS = {
    "order_id": "VARCHAR!",
    "ordered_on": "DATE",
    "is_dear": "BOOLEAN",
    "like_it": ("BIGINT", {"from": "weight.orders", "default": 0}),
    "note": ("VARCHAR", {"from": "note.note"}),
}
JOINS = {
    "weight": {"model": "int_weights", "on": {"status": "status"}},
    "note": {"model": "int_notes", "on": {"order_id": "order_id"}},
}
ASKED = {
    "order_answer": {
        "model": "int_answers",
        "inputs": {
            "int_orders": "given",
            "int_weights": {"served": "mart_weights"},
            "int_notes": "empty",
        },
    }
}
NEW = {"order_id": "Z", "ordered_on": dt.date(2026, 5, 1), "status": "placed", "amount": 30}


def asking(shop, **changes):
    """A shop whose app asks what the build says of an order that it does not hold."""

    def said(d):
        d.pop("products", None)
        d["settings"] = {"dear": {"type": "DECIMAL(18,2)"}}
        d["queries"] = {"order_answer": ASKED["order_answer"] | changes}

    shop.edit("covenant.yaml", said)
    shop.edit("transform/dbt_project.yml", lambda d: d.update(vars={"dear": 20}))
    table(shop, "int_orders", ORDERS, source="stg_orders")
    given = {"source": "int_orders", "filter": "status is not null", "grain": ["status"]}
    table(shop, "int_weights", WEIGHTS, **given)
    table(shop, "mart_weights", {"status": "VARCHAR!", "orders": "BIGINT"}, source="int_weights",
          layer="marts")  # fmt: skip
    table(shop, "int_notes", NOTES, source="int_orders", filter="amount > 25")
    table(shop, "int_judged", STEP, source="int_orders")
    table(shop, "int_answers", ANSWERS, source="int_judged", joins=JOINS)
    return shop


@pytest.fixture
def app(shop):
    asking(shop)
    land(shop, HEADER + row("A", amount="5.00") + row("B", amount="40.00") + row("C", status="x"))
    shop.sync()
    run.build(shop.project)
    return shop


def test_an_app_gets_what_the_build_would_say(app) -> None:
    query = Query.served(app.project.lake(), "order_answer")
    assert query.build_id == served(app) and query.reads == ["marts.mart_weights"]
    said = {"order_id": "Z", "ordered_on": dt.date(2026, 5, 1), "is_dear": True, "like_it": 2}
    assert query.ask({"int_orders": [NEW]}) == [said | {"note": None}]
    assert query.ask({"int_orders": []}) == []
    unknown = {"order_id": "Y", "ordered_on": None, "status": None, "amount": None}
    both = query.ask({"int_orders": [unknown, NEW]})
    assert sorted((r["order_id"], r["is_dear"], r["like_it"]) for r in both) == [
        ("Y", None, 0),
        ("Z", True, 2),
    ]
    # In the build itself the notes are there, and there alone.
    assert ("B", "seen") in ask(app, "select order_id, note from intermediate.int_answers")
    known = NEW | {"order_id": "B", "amount": 40}
    assert query.ask({"int_orders": [known]})[0]["note"] is None


def test_on_a_connection_and_tables_of_its_own(app, tmp_path) -> None:
    folder = app.project.lake() / "builds" / served(app)
    apart = tmp_path / "app"
    shutil.copytree(folder / "queries", apart / "queries")
    query = Query.open(apart, "order_answer")
    with pytest.raises(AskError, match="the tables of build-.* are not here; name their relations"):
        query.ask({"int_orders": [NEW]})
    named = {"marts.mart_weights": "weights"}
    with duckdb.connect() as con:
        con.execute("create table weights as select 'placed' as status, 7::bigint as orders")
        found = query.ask({"int_orders": [NEW]}, con=con, relations=named)
        assert [r["like_it"] for r in found] == [7]
        with pytest.raises(AskError, match=r"reads marts.mart_weights, which no relation"):
            query.ask({"int_orders": [NEW]}, con=con, relations={"marts.other": "weights"})
        with pytest.raises(AskError, match=r"marts.mart_weights is not there"):
            query.ask({"int_orders": [NEW]}, con=con, relations={"marts.mart_weights": "gone"})
        con.execute("alter table weights alter orders type varchar")
        with pytest.raises(AskError, match="orders is VARCHAR, and .* They are of two builds"):
            query.ask({"int_orders": [NEW]}, con=con, relations=named)


def test_rows_that_do_not_fit_are_refused(app) -> None:
    query = Query.served(app.project.lake(), "order_answer")
    for given, said in (
        ({}, "takes the rows of int_orders, and was given nothing"),
        ({"int_orders": [NEW | {"colour": "red"}]}, "differs in colour"),
        ({"int_orders": [{"order_id": "Z"}]}, "differs in amount, ordered_on, status"),
        ({"int_orders": [NEW | {"order_id": None}]}, "int_orders.order_id is required"),
    ):
        with pytest.raises(AskError, match=said):
            query.ask(given)


def test_a_query_of_another_build_is_refused(app) -> None:
    lake = app.project.lake()
    path = lake / "builds" / served(app) / "queries/order_answer.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"build_id": "other"}))
    with pytest.raises(AskError, match="is not the query that build-.* wrote"):
        Query.served(lake, "order_answer")
    with pytest.raises(AskError, match="holds no query nothing; it needs a new build"):
        Query.served(lake, "nothing")
    with pytest.raises(AskError, match="no build in .* was served yet"):
        Query.served(lake / "elsewhere", "order_answer")


def test_it_goes_where_the_served_tables_go(app, tmp_path) -> None:
    there, elsewhere = pushed(app), tmp_path / "elsewhere"
    remote.pull(there, elsewhere, KEPT, SERVED)
    query = Query.served(elsewhere, "order_answer")
    assert query.build_id == served(app)
    assert query.ask({"int_orders": [NEW]})[0]["like_it"] == 2


def test_a_query_that_is_added_makes_a_new_build(app) -> None:
    first = served(app)
    app.edit("covenant.yaml", lambda d: d["queries"].update(again=ASKED["order_answer"]))
    run.build(app.project)
    assert served(app) != first
    assert Query.served(app.project.lake(), "again").ask({"int_orders": [NEW]})


def test_a_model_that_dbt_left_out_is_as_it_was(app, tmp_path) -> None:
    """A project that runs dbt itself leaves out what nothing changed for."""
    folder = app.project.lake() / "builds" / served(app)
    manifest = json.loads((folder / "dbt/manifest.json").read_text())
    for node in manifest["nodes"].values():
        if node["name"] == "int_judged":
            del node["compiled_code"]
    (tmp_path / "manifest.json").write_text(json.dumps(manifest))
    given = (app.project, app.tables, folder / "warehouse.duckdb", tmp_path, tmp_path / "new", "b")
    with pytest.raises(questions.QueryRefused, match="dbt did not compile int_judged in this run"):
        questions.write(*given)
    questions.write(*given, before=folder)
    assert Query.open(tmp_path / "new", "order_answer").steps == (
        Query.open(folder, "order_answer").steps
    )


def test_a_served_table_with_other_rows_holds_the_build(shop) -> None:
    asking(shop)
    fields = {"status": "VARCHAR!", "orders": "BIGINT"}
    table(shop, "mart_weights", fields, source="int_weights", layer="marts", filter="orders > 1")
    land(shop, HEADER + row("A") + row("B") + row("C", status="x"))
    shop.sync()
    with pytest.raises(run.BuildFailed, match="gives 1 rows that int_answers has not, and lacks 1"):
        run.build(shop.project)


@pytest.mark.parametrize(
    ("inputs", "said"),
    [
        (
            {"int_weights": None},
            r"stg_orders \(int_answers < .*stg_orders\) is a table that an app",
        ),
        ({"int_weights": "empty", "int_notes": None, "int_orders": "empty"}, "no input is given"),
        ({"mart_weights": "empty"}, "int_answers reads no mart_weights. Take it out of inputs"),
        ({"int_nothing": "empty"}, "no contract defines the model int_nothing"),
        ({"int_answers": "empty"}, "int_answers is what it asks for, and an input too"),
        ({"int_weights": {"served": "int_weights"}}, "is in the layer intermediate, so an app may"),
        ({"int_weights": {"served": "nothing"}}, "no contract defines the model nothing"),
        ({"int_notes": {"served": "mart_weights"}}, "order_id is VARCHAR, and in mart_weights it"),
    ],
)
def test_what_cannot_be_asked_is_refused(shop, inputs, said) -> None:
    mixed = ASKED["order_answer"]["inputs"] | inputs
    asking(shop, inputs={name: given for name, given in mixed.items() if given})
    if inputs == {"int_weights": None}:
        # Through int_orders it would come from what the app gives.
        table(shop, "int_weights", WEIGHTS, source="stg_orders", grain=["status"])
    with pytest.raises(ContractError, match=f"queries: order_answer: .*{said}"):
        shop.generate()


@pytest.mark.parametrize(
    ("suffix", "text", "said"),
    [
        ("sql", "select 1 as order_id from {{ ref('nowhere') }}", "nowhere .* has no contract"),
        ("py", "def model(dbt, session): ...", "is Python, which no query can run"),
    ],
)
def test_a_model_by_hand_is_followed_too(shop, suffix, text, said) -> None:
    asking(shop)
    table(shop, "int_judged", STEP | {"is_dear": "BOOLEAN"})
    shop.write(f"transform/models/intermediate/int_judged.{suffix}", text)
    with pytest.raises(ContractError, match=said):
        shop.generate()
