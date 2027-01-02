"""`Query.ask`: what a query may hold, and what it reaches with `files`, `con` and neither."""

import datetime as dt
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import duckdb
import pytest

from covenant import ask
from covenant.ask import AskError, Input, Kept, Query
from covenant.selects import TABLE_FUNCTIONS, may_be_called, why_not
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
        con.execute("create table marts.other as select 'a' as k, 9::bigint as n")
    (tmp_path / "local.txt").write_text("kept")
    return tmp_path


def query(folder: Path) -> Query:
    inputs = {
        "int_orders": Input("given", {"k": "VARCHAR"}),
        "int_weights": Input("marts.weights", GIVE),
    }
    return Query("answer", "build-1", {"int_answers": ANSWER}, inputs, GIVE, folder)


def asked(asking: Query, here: Path, way: str, **limits) -> list:
    if way == "files":
        return asking.ask(ASKED, files={"marts.weights": here / "weights.parquet"}, **limits)
    if way == "own":
        return asking.ask(ASKED, **limits)
    with duckdb.connect(str(here / "warehouse.duckdb")) as con:
        return asking.ask(ASKED, con=con, **limits)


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
MORE = {
    "a file of this computer": (step(READ), "local.txt"),
    "a file beside one that it reads": (step(READ), "beside.parquet"),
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


def told(sql: str, **gives: str):
    """The one step of a query that gives these columns."""
    return lambda here: replace(query(here), steps={"int_answers": sql}, gives=gives or GIVE)


def files_of(here: Path) -> dict[str, bytes]:
    return {one.name: one.read_bytes() for one in here.iterdir() if one.suffix != ".duckdb"}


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


def locked_as(monkeypatch: pytest.MonkeyPatch, *settings: str) -> list:
    """What these settings are on each connection that covenant locks, as a query would see them."""
    seen, real = [], ask._lock

    def lock(con, *paths) -> None:
        real(con, *paths)
        read = ", ".join(f"current_setting('{one}')" for one in settings)
        seen.append(con.cursor().execute(f"select {read}").fetchone())

    monkeypatch.setattr(ask, "_lock", lock)
    return seen


@pytest.mark.parametrize("way", ["files", "own"])
def test_a_connection_of_covenants_own_is_locked_and_in_utc(
    here: Path, way: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = locked_as(monkeypatch, "lock_configuration", "TimeZone", "enable_external_access")
    assert asked(query(here), here, way) == [{"k": "a", "n": 7}]
    assert seen == [(True, "UTC", False)]


def test_what_spills_has_a_folder_of_its_own(here: Path, monkeypatch) -> None:
    """What DuckDB puts on disk for a question is not in the `.tmp` of the app."""
    (here / ".tmp").mkdir()
    monkeypatch.chdir(here)
    seen = locked_as(monkeypatch, "temp_directory")
    for way in ("files", "own"):
        asked(query(here), here, way)
    for (spills,) in seen:
        assert Path(spills).resolve() != (here / ".tmp").resolve() and not Path(spills).exists()
    assert len(seen) == 2


@pytest.mark.parametrize("way", ["files", "own", "con"])
def test_a_function_that_is_not_known_to_read_alone_is_refused(here: Path, way: str) -> None:
    copy = f"with w as (copy (select 'b' as k) to '{here / 'weights.parquet'}') select 1"
    with duckdb.connect() as con:
        ((tree,),) = con.execute("select json_serialize_sql(?::varchar)", [copy]).fetchall()
    sql = f"select * from destroy_external_resource('json_execute_serialized_sql', {literal(tree)})"
    before = files_of(here)
    with pytest.raises(
        AskError, match="reads from destroy_external_resource, which a query may not"
    ):
        asked(told(sql)(here), here, way)
    assert files_of(here) == before


@pytest.mark.parametrize(
    "called",
    ["nextval('s')", "random()", "sleep_ms(1)", "pg_sleep(1)", "write_log('x')",
     "json_serialize_plan('select 1')", "current_query()", "getvariable('k')",
     "current_setting('temp_directory')", "no_such_function(1)",
     "covenant_build.marts.lower('a')", "marts.lower('a')"],
)  # fmt: skip
def test_what_may_be_called_is_a_list(here: Path, called: str) -> None:
    with pytest.raises(AskError, match="which a query may not"):
        asked(told(f'select {called}::varchar as k, n from "__int_weights"')(here), here, "own")


USUAL = """
    with a as (select k, n, [n, 2] as l from "__int_weights"), b as materialized (
        select k, sum(n) over w as n, unnest(l) as item from a
        window w as (partition by k order by n rows between 1 preceding and current row)
    )
    select coalesce(lower(b.k), 'x') || if(b.n > 0, '', ' ') as k,
        cast(count(*) filter (where item is not null) + max(len(list_transform([1], lambda v: v)))
            as bigint) - 2 + sum(distinct b.n) - sum(distinct b.n) + nullif(1, 2) as n
    from b semi join (from range(3) union all from generate_series(1, 2)) r(i) on true
    where regexp_matches(b.k, 'a') and b.k ilike 'A%' and extract(year from current_date) > 2000
        and cast(b.n as decimal(9, 2)) in (select n from "__int_weights") and error is null
    group by all order by 1 desc nulls last limit 5
""".replace("and error is null", "and case when b.n < 0 then error('no') else true end")


def test_the_sql_that_a_model_usually_holds_is_asked(here: Path) -> None:
    assert asked(told(USUAL)(here), here, "files") == [{"k": "a", "n": 2}]


# Every table function of the installed DuckDB that a query may not read from. A new DuckDB that
# adds one fails the test below until it is decided, here or in TABLE_FUNCTIONS.
REFUSED_TABLE_FUNCTIONS = set(
    """
    add_grammar_extension arrow_scan arrow_scan_dumb checkpoint create_external_resource
    deregister_external_resource destroy_external_resource disable_logging disable_profiling
    duckdb_approx_database_count duckdb_available_metrics duckdb_columns duckdb_connection_count
    duckdb_constraints duckdb_coordinate_systems duckdb_databases duckdb_dependencies
    duckdb_dialects duckdb_eviction_queues duckdb_extension_repositories duckdb_extensions
    duckdb_external_file_cache duckdb_external_resource_types duckdb_external_resources
    duckdb_functions duckdb_grammar_extensions duckdb_indexes duckdb_keywords
    duckdb_live_query_metrics duckdb_log_contexts duckdb_logs duckdb_logs_parsed duckdb_memory
    duckdb_optimizers duckdb_prepared_statements duckdb_profiling_settings duckdb_schemas
    duckdb_secret_type_parameters duckdb_secret_types duckdb_secrets duckdb_sequences
    duckdb_settings duckdb_table_sample duckdb_tables duckdb_temporary_files duckdb_triggers
    duckdb_types duckdb_variables duckdb_views enable_logging enable_profiling force_checkpoint glob
    histogram histogram_values icu_calendar_names json_each json_execute_serialized_sql json_tree
    pandas_scan parquet_bloom_probe parquet_file_metadata parquet_full_metadata parquet_kv_metadata
    parquet_metadata parquet_page_index parquet_scan parquet_schema pg_timezone_names
    pragma_collations pragma_database_size pragma_metadata_info pragma_platform pragma_show
    pragma_storage_info pragma_table_info pragma_user_agent pragma_version python_arrow_scan
    python_map_function query query_table read_blob read_csv read_csv_auto read_duckdb read_json
    read_json_auto read_json_objects read_json_objects_auto read_ndjson read_ndjson_auto
    read_ndjson_objects read_parquet read_single_csv_file read_single_json_file
    read_single_parquet_file read_text register_external_resource register_external_resource_type
    remove_grammar_extension repeat repeat_row seq_scan sniff_csv summary test_all_types
    test_vector_types truncate_duckdb_logs which_secret
    """.split()
)


def test_every_table_function_is_decided_on() -> None:
    with duckdb.connect() as con:
        rows = con.execute(
            "select distinct function_name from duckdb_functions() "
            "where function_type in ('table', 'table_macro')"
        ).fetchall()
        there = {name for (name,) in rows}
        assert there - TABLE_FUNCTIONS == REFUSED_TABLE_FUNCTIONS
        for name in REFUSED_TABLE_FUNCTIONS:
            assert why_not(con, f'select * from "{name}"()'), name


def test_no_function_with_a_side_effect_may_be_called() -> None:
    with duckdb.connect() as con:
        rows = con.execute(
            "select distinct function_name from duckdb_functions() "
            "where has_side_effects or stability = 'VOLATILE'"
        ).fetchall()
    assert [name for (name,) in rows if may_be_called(name)] == ["error"]


OTHERS = {
    "another table of the file": "select k, n from marts.other",
    "the same, by the file's name": "select k, n from covenant_build.marts.other",
    "a view of the catalog": "select table_name as k, 1::bigint as n from duckdb_tables",
    "a table of a schema": "select table_name as k, 1::bigint as n from information_schema.tables",
    "a file by its name": "select k, n from 'weights.parquet'",
    "a name that a later WITH gives": (
        "with a as (from other), other as (select 'a' as k, 1::bigint as n) from a"
    ),
    "a name that its own WITH gives": "with other as (from other) from other",
    "the first part of a recursive WITH": (
        "with recursive other(k, n) as (from other union all from other where false) from other"
    ),
    "a name that a WITH further in gives": (
        "select k, n from other where exists (with other as (select 1) from other)"
    ),
    "a table that is described": "select column_name as k, 1::bigint as n from (describe other)",
    "a later step": 'select k, n from "__int_later"',
}


@pytest.mark.parametrize("way", ["files", "own", "con"])
@pytest.mark.parametrize("sql", OTHERS.values(), ids=OTHERS)
def test_a_step_reads_inputs_and_earlier_steps_alone(here: Path, way: str, sql: str) -> None:
    with pytest.raises(AskError, match="answer: the step int_answers "):
        asked(told(sql)(here), here, way)


def test_a_name_that_a_with_gives_is_read(here: Path) -> None:
    sql = """
        with recursive r(i) as (select 1 union all select i + 1 from r where i < 3),
        t as (from "__int_weights"), u as (from t)
        select k, n from u where exists (from r where i = 3)
    """
    assert asked(told(sql)(here), here, "files") == [{"k": "a", "n": 7}]


def test_a_connection_of_files_is_allowed_no_path_of_this_computer(
    here: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = locked_as(monkeypatch, "allowed_paths", "allowed_directories", "temp_directory")
    asked(query(here), here, "files")
    [(paths, directories, spills)] = seen
    assert paths == ["covenantheld://0"]  # and the folder that this question spills into
    assert [Path(one) for one in directories] == [Path(spills)]


KINDS = {
    "a": "DECIMAL(38,10)", "b": "TIMESTAMP WITH TIME ZONE", "c": "UUID", "d": "TIME_NS",
    "e": 'STRUCT("interval" INTEGER, "bit" VARCHAR)', "f": "FLOAT[3]",
    "g": "STRUCT(u UUID, j JSON)[]", "h": "MAP(VARCHAR, INTEGER)", "i": "UBIGINT",
    "j": "TIMESTAMP_NS", "k": "BLOB",
}  # fmt: skip
UUID = "0b0f8f4e-7a43-4c8f-9a3e-3f1f0a6f2b11"
VALUES = (
    f"1.5, '2026-05-01 12:00:00+05', '{UUID}', '12:00:00.123456789', "
    "{'interval': 1, 'bit': 'b'}, [1, 2, 3], "
    f"[{{'u': '{UUID}', 'j': '[1]'}}], map {{'a': 1}}, 18446744073709551615, "
    "'2026-05-01 12:00:00.123456789', 'ab'"
)


@pytest.mark.parametrize("rows", [0, 2])
def test_a_file_gives_the_rows_and_types_of_its_table(tmp_path: Path, rows: int) -> None:
    held = tmp_path / "t.parquet"
    cast = ", ".join(f"cast({c} as {kind}) as {c}" for c, kind in KINDS.items())
    with duckdb.connect() as con:
        con.execute("set TimeZone = 'UTC'")
        columns = ", ".join(f"{c} {kind}" for c, kind in KINDS.items())
        con.execute(f"create table t ({columns})")
        if rows:
            con.execute(
                f"insert into t select {cast} from (values ({VALUES})) v({', '.join(KINDS)})"
            )
            con.execute(f"insert into t values ({', '.join(['null'] * len(KINDS))})")
        con.execute(f"copy t to {literal(str(held))}")
        chosen = ", ".join(f"{c}::varchar as {c}" for c in KINDS)
        steps = {"int_out": f'select {chosen} from "__int_t"'}
        inputs = {"int_given": Input("given", {"k": "VARCHAR"}), "int_t": Input("marts.t", KINDS)}
        asking = Query("t", "build-1", steps, inputs, dict.fromkeys(KINDS, "VARCHAR"))
        want = asking.ask({"int_given": []}, con=con, relations={"marts.t": "t"})
    assert len(want) == rows
    assert asking.ask({"int_given": []}, files={"marts.t": held}) == want


@pytest.mark.parametrize(
    "made",
    [
        "create view marts.weights as select k, n from marts.other",
        "create table marts.weights (k varchar, n bigint generated always as (9))",
    ],
)
def test_the_builds_own_file_gives_plain_tables_alone(here: Path, made: str) -> None:
    with duckdb.connect(str(here / "warehouse.duckdb")) as con:
        con.execute("drop table marts.weights")
        con.execute(made)
    with pytest.raises(AskError, match="marts.weights is not a plain table in the file of build-1"):
        query(here).ask(ASKED)


ENDLESS = (
    "with recursive r(i) as (select 1 union all select i + 1 from r) "
    'select k, count(*) as n from r, "__int_weights" group by k'
)
MANY = 'select k, len(list(i)) as n from range(100000000) t(i), "__int_weights" group by k'
GROUPS = (
    "select k, count(*) as n from (select i from range(30000000) t(i) group by i), "
    '"__int_weights" group by k'
)


@pytest.mark.parametrize("way", ["files", "own", "con"])
def test_a_question_without_an_end_is_stopped(here: Path, way: str) -> None:
    said = "answer: took longer than time_limit_s, 1 seconds.*larger time_limit_s"
    with pytest.raises(AskError, match=said):
        asked(told(ENDLESS)(here), here, way, time_limit_s=1)
    assert asked(query(here), here, way, time_limit_s=30) == [{"k": "a", "n": 7}]


def test_a_relation_that_sleeps_is_stopped_too(here: Path) -> None:
    with duckdb.connect() as con:
        con.execute(
            "create view w as select 'a' as k, 7::bigint as n where sleep_ms(60000) is null"
        )
        began = dt.datetime.now()
        with pytest.raises(AskError, match="took longer than time_limit_s"):
            query(here).ask(ASKED, con=con, relations={"marts.weights": "w"}, time_limit_s=1)
    assert dt.datetime.now() - began < dt.timedelta(seconds=30)


@pytest.mark.parametrize("way", ["files", "own"])
@pytest.mark.parametrize(
    ("sql", "limits", "said"),
    [
        (MANY, {"memory_limit": "100MB"}, "needed more than memory_limit, 100MB"),
        (
            GROUPS,
            {"memory_limit": "100MB", "max_temp_directory_size": "20MB"},
            "needed more than max_temp_directory_size, 20MB",
        ),
    ],
)
def test_a_question_that_needs_more_room_than_it_has_says_which(
    here: Path, way: str, sql: str, limits: dict, said: str
) -> None:
    with pytest.raises(AskError, match=said):
        asked(told(sql)(here), here, way, **limits)


def one_column(held: Path, kind: str) -> Query:
    inputs = {"int_given": Input("given", {"k": "VARCHAR"}), "int_t": Input("marts.t", {"v": kind})}
    steps = {"int_out": 'select v::varchar as v from "__int_t"'}
    return Query("t", "build-1", steps, inputs, {"v": "VARCHAR"})


@pytest.mark.parametrize(
    ("kind", "lost"),
    [
        *((kind, kind) for kind in ("HUGEINT", "UHUGEINT", "INTERVAL", "TIME WITH TIME ZONE")),
        *((kind, kind) for kind in ("TIMESTAMP_S", "TIMESTAMP_MS", "BIT", "BIGNUM")),
        ("HUGEINT[]", "HUGEINT"),
        ("GEOMETRY", "GEOMETRY"),
        ("UNION(a INTEGER, b VARCHAR)", "UNION"),
        ("STRUCT(a INTERVAL)", "INTERVAL"),
    ],
)
def test_a_type_that_parquet_does_not_keep_is_said_to_be_one(tmp_path: Path, kind, lost) -> None:
    held = tmp_path / "t.parquet"
    duckdb.sql("select 1 as v").write_parquet(str(held))
    with pytest.raises(AskError, match=f"marts.t.v is .*a Parquet file does not keep {lost} as"):
        one_column(held, kind).ask({"int_given": []}, files={"marts.t": held})


def test_an_array_of_another_size_names_its_table(tmp_path: Path) -> None:
    held = tmp_path / "t.parquet"
    duckdb.sql("select [1, 2]::float[2] as v").write_parquet(str(held))
    with pytest.raises(AskError, match="marts.t could not be read from its file.*another size"):
        one_column(held, "FLOAT[3]").ask({"int_given": []}, files={"marts.t": held})


@pytest.mark.parametrize("spoiled", [slice(0, 40), slice(-12, None)], ids=["its rows", "its end"])
def test_a_damaged_file_names_its_table(tmp_path: Path, spoiled: slice) -> None:
    held = tmp_path / "t.parquet"
    duckdb.sql("select 'word ' || i as v from range(5000) t(i)").write_parquet(str(held))
    data = bytearray(held.read_bytes())
    data[spoiled] = bytes(len(data[spoiled]))
    held.write_bytes(data)
    with pytest.raises(AskError, match="marts.t could not be read from its file"):
        one_column(held, "VARCHAR").ask({"int_given": []}, files={"marts.t": held})


def test_a_text_is_checked_once_and_a_changed_one_anew(
    here: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = []
    real = Query._check_text
    monkeypatch.setattr(
        Query, "_check_text", lambda self, con: checked.append(1) or real(self, con)
    )
    first = told('select k, n from "__int_weights" where n > 0')(here)
    for way in ("files", "own", "con", "files"):
        assert asked(replace(first), here, way) == [{"k": "a", "n": 7}]
    assert len(checked) == 1
    first.steps["int_answers"] = "select k, n from marts.other"
    with pytest.raises(AskError, match="reads other"):
        asked(first, here, "own")
    assert len(checked) == 2


@pytest.mark.parametrize("depth", [400, 950])
def test_a_text_that_nests_deeply_is_answered_or_refused(here: Path, depth: int) -> None:
    sql = f'select k, {"abs(" * depth}n{")" * depth} as n from "__int_weights"'
    try:
        assert asked(told(sql)(here), here, "own") == [{"k": "a", "n": 7}]
    except AskError as e:
        assert "is not one SELECT that only reads" in str(e)


def test_a_kept_connection_is_one_for_one_set_of_files(
    here: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = locked_as(monkeypatch, "allowed_paths")
    first = {"marts.weights": here / "weights.parquet"}
    second = {"marts.weights": here / "later.parquet"}
    with duckdb.connect() as con:
        later = "select 'a' as k, 8::bigint as n"
        con.execute(f"copy ({later}) to {literal(str(second['marts.weights']))}")
    kept = Kept(query(here))
    for _ in range(3):
        assert kept.ask(ASKED, files=first) == [{"k": "a", "n": 7}]
    assert len(seen) == 1
    assert kept.ask(ASKED, files=second) == [{"k": "a", "n": 8}]
    kept.ask(ASKED, files=second, memory_limit="1GB")
    assert len(seen) == 3
    with pytest.raises(AskError, match="which no file was named for"):
        kept.ask(ASKED, files={})
    assert kept.ask(ASKED, files=first) == [{"k": "a", "n": 7}]
    kept.close()


def test_a_kept_connection_that_was_stopped_is_made_anew(here: Path) -> None:
    kept = Kept(told(ENDLESS)(here))
    files = {"marts.weights": here / "weights.parquet"}
    for _ in range(2):
        with pytest.raises(AskError, match="took longer than time_limit_s, 1 seconds"):
            kept.ask(ASKED, files=files, time_limit_s=1)
    kept.close()


def test_threads_that_share_a_kept_connection_get_their_own_rows(here: Path) -> None:
    kept = Kept(query(here))
    files = {"marts.weights": here / "weights.parquet"}
    with ThreadPoolExecutor(8) as pool:
        rows = list(pool.map(lambda _: kept.ask(ASKED, files=files), range(40)))
    assert rows == [[{"k": "a", "n": 7}]] * 40
    kept.close()
