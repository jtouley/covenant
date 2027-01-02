"""`Query.ask`: what a query may hold, and what it reaches with `files`, `con` and neither."""

from dataclasses import replace
from pathlib import Path

import duckdb
import pytest

from covenant.ask import AskError, Input, Query
from covenant.sqltext import literal

GIVE = {"k": "VARCHAR", "n": "BIGINT"}
ANSWER = 'select k, n from "__int_orders" join "__int_weights" using (k)'
ASKED = {"int_orders": [{"k": "a"}]}
READ = "select k, n from (select content as k, 1 as n from read_text('{}'))"
WRITE = "copy (select 'a' as k) to '{}'"
THEN = ANSWER + "; " + WRITE


@pytest.fixture
def here(tmp_path: Path) -> Path:
    """A build's folder with its served table, the same table as a file, and a file beside it."""
    with duckdb.connect(str(tmp_path / "warehouse.duckdb")) as con:
        con.execute("create schema marts")
        con.execute("create table marts.weights as select 'a' as k, 7::bigint as n")
        con.execute(f"copy marts.weights to {literal(str(tmp_path / 'weights.parquet'))}")
    (tmp_path / "local.txt").write_text("kept")
    return tmp_path


def query(folder: Path) -> Query:
    inputs = {
        "int_orders": Input("given", {"k": "VARCHAR"}),
        "int_weights": Input("marts.weights", GIVE),
    }
    return Query("answer", "build-1", {"int_answers": ANSWER}, inputs, GIVE, folder)


def asked(asking: Query, here: Path, way: str) -> list:
    if way == "files":
        return asking.ask(ASKED, files={"marts.weights": here / "weights.parquet"})
    if way == "own":
        return asking.ask(ASKED)
    with duckdb.connect(str(here / "warehouse.duckdb")) as con:
        return asking.ask(ASKED, con=con)


@pytest.mark.parametrize("way", ["files", "own", "con"])
def test_each_way_of_asking_gives_the_same_rows(here: Path, way: str) -> None:
    assert asked(query(here), here, way) == [{"k": "a", "n": 7}]


def step(sql: str):
    return lambda q, target: replace(q, steps={"int_answers": sql.replace("{}", target)})


def renamed(name: str):
    return lambda q, target: replace(q, steps={name: "select 'a' as k, 1 as n"})


def typed(kind: str):
    def change(q: Query, target: str) -> Query:
        said = kind.replace("{}", target)
        one = Input("empty", {"k": said, "n": "BIGINT"})
        return replace(q, inputs=q.inputs | {"int_weights": one})

    return change


def given_as(kind: str):
    return lambda q, target: replace(q, gives={"k": kind.replace("{}", target), "n": "BIGINT"})


def named(name: str):
    return lambda q, target: replace(q, inputs=q.inputs | {name: Input("empty", {"k": "VARCHAR"})})


# What a query holds, the file that it names, and what stops it.
REACHES = {
    "a file of this computer": (step(READ), "local.txt"),
    "a file beside one that it reads": (step(READ), "beside.parquet"),
}
MORE = {
    "a write": (step(WRITE), "new.csv"),
    "a write onto a file that it reads": (step(WRITE), "weights.parquet"),
    "a second statement": (step(THEN), "new.csv"),
    "brackets that do not pair": (
        step("select 'a' as k, 1 as n), more as (select content from read_text('{}')"),
        "local.txt",
    ),
    "a step named like an input": (renamed("INT_ORDERS"), "local.txt"),
    "a name that is more than a name": (named("x as (select 1), y"), "local.txt"),
    "a type that is more": (typed("VARCHAR) as k from read_text('{}') --"), "local.txt"),
    "a type that is more, in gives": (given_as("VARCHAR), read_text('{}')"), "local.txt"),
    "a write inside a WITH": (
        step("with w as (copy (select 1) to '{}') " + ANSWER),
        "new.csv",
    ),
    "a write deeper inside": (
        step("with v as (with w as (copy (select 1) to '{}') select 1) " + ANSWER),
        "new.csv",
    ),
    "rows taken out": (step("with w as (delete from gone returning *) " + ANSWER), "new.csv"),
    "rows put in": (step("with w as (insert into gone values (1) returning *) " + ANSWER), "x"),
    "rows changed": (step("with w as (update gone set a = 1 returning *) " + ANSWER), "x"),
    "a function that runs a text": (step("select * from query('select 1')"), "x"),
    "a function that runs a tree": (
        step("select * from system.main.JSON_Execute_Serialized_SQL('{}')"),
        "x",
    ),
    "no step": (lambda q, _: replace(q, steps={}), "local.txt"),
}


def files_of(here: Path) -> dict[str, bytes]:
    return {one.name: one.read_bytes() for one in here.iterdir() if one.suffix != ".duckdb"}


@pytest.mark.parametrize("way", ["files", "own"])
@pytest.mark.parametrize(("change", "name"), REACHES.values(), ids=REACHES)
def test_a_query_reaches_no_file_that_it_was_not_given(here, way, change, name) -> None:
    (here / "beside.parquet").write_bytes((here / "weights.parquet").read_bytes())
    with pytest.raises(duckdb.PermissionException):
        asked(change(query(here), str(here / name)), here, way)


@pytest.mark.parametrize("way", ["files", "own", "con"])
@pytest.mark.parametrize(("change", "name"), MORE.values(), ids=MORE)
def test_a_query_that_is_more_than_its_parts_say_is_refused_before_it_runs(
    here, way, change, name
) -> None:
    before = files_of(here)
    with pytest.raises(AskError, match="answer: "):
        asked(change(query(here), str(here / name)), here, way)
    assert files_of(here) == before


@pytest.mark.parametrize("folder", ["a[1]", "st*r", "q?x", "o'k"])
def test_a_file_is_read_by_its_own_name(here: Path, folder: str) -> None:
    (here / folder).mkdir()
    held = here / folder / "weights.parquet"
    held.write_bytes((here / "weights.parquet").read_bytes())
    assert query(here).ask(ASKED, files={"marts.weights": held}) == [{"k": "a", "n": 7}]


def test_an_array_of_one_size_is_read_from_a_file_too(tmp_path: Path) -> None:
    held = tmp_path / "v.parquet"
    duckdb.sql("select [1, 2]::float[2] as v").write_parquet(str(held))
    columns = {"v": "FLOAT[2]"}
    inputs = {"int_given": Input("given", {"k": "VARCHAR"}), "int_v": Input("marts.v", columns)}
    found = Query("v", "build-1", {"int_out": 'select v from "__int_v"'}, inputs, columns)
    assert found.ask({"int_given": []}, files={"marts.v": held}) == [{"v": (1.0, 2.0)}]


@pytest.mark.parametrize(
    ("how", "said"),
    [
        ({"files": {}}, "reads marts.weights, which no file was named for"),
        ({"files": {"marts.weights": "gone.parquet"}}, "marts.weights is not there"),
        ({"files": {}, "relations": {"marts.weights": "w"}}, "no connection that has them"),
    ],
)
def test_files_that_do_not_fit_are_refused(here: Path, how, said) -> None:
    with pytest.raises(AskError, match=said):
        query(here).ask(ASKED, **how)


def test_files_and_a_connection_are_not_both_taken(here: Path) -> None:
    with duckdb.connect() as con, pytest.raises(AskError, match="con or files, not both"):
        query(here).ask(ASKED, con=con, files={"marts.weights": here / "weights.parquet"})


@pytest.mark.parametrize("way", ["files", "own"])
def test_a_connection_of_covenants_own_is_locked_and_in_utc(here: Path, way: str) -> None:
    told = "current_setting('lock_configuration')::varchar || current_setting('TimeZone')"
    columns = {"k": "VARCHAR", "n": "BIGINT"}
    sql = f'select {told} as k, n from "__int_weights"'
    assert asked(replace(query(here), steps={"int_answers": sql}, gives=columns), here, way) == [
        {"k": "trueUTC", "n": 7}
    ]


def test_what_spills_has_a_folder_of_its_own(here: Path, monkeypatch) -> None:
    """What DuckDB puts on disk for a question is not in the `.tmp` of the app."""
    (here / ".tmp").mkdir()
    monkeypatch.chdir(here)
    told = "select current_setting('temp_directory') as k, n from \"__int_weights\""
    columns = {"k": "VARCHAR", "n": "BIGINT"}
    asking = replace(query(here), steps={"int_answers": told}, gives=columns)
    for way in ("files", "own"):
        ((spills,),) = [(row["k"],) for row in asked(asking, here, way)]
        assert Path(spills).resolve() != (here / ".tmp").resolve() and not Path(spills).exists()
