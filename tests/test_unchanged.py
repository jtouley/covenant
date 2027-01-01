"""What a dbt run over a warehouse that stays leaves out, and what it never does."""

import json
import random
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import duckdb
import pytest
from plain_dbt import PROFILE, PROJECT, Plain

from covenant.build import unchanged
from covenant.build.unchanged import Unchanged

GIVEN = {"factor": 2, "as_of": "2026-01-01", "kind": "k", "schema_note": "n", "unused": 1}
FILES = {
    "macros/outer.sql": "{% macro outer(x) %}{{ inner(x) }} + 0{% endmacro %}",
    "macros/inner.sql": "{% macro inner(x) %}{{ x }} * {{ var('factor') }}{% endmacro %}",
    "models/a.sql": "select * from read_csv('data/a.csv')",
    "models/b.sql": "-- read_csv('data/other.csv') now()\nselect *, 'now() from ''x''' as t "
    "from read_csv('data/b.csv') where k is distinct from 'z'",
    "models/scaled.sql": "select k, {{ outer('v') }} as v from {{ ref('a') }}",
    "models/both.sql": "select k, a.v + b.v as v from {{ ref('scaled') }} a "
    "join {{ ref('b') }} b using (k)",
    "models/dated.sql": "select date '{{ var(\"as_of\") }}' as day",
    "models/noted.sql": "select 1 as one",
    "models/noted.yml": "models:\n- name: noted\n"
    "  config: {meta: {note: \"{{ var('schema_note') }}\"}}",
    "models/seeded.sql": "select * from {{ ref('s') }}",
    "models/schema.yml": """\
models:
  - name: both
    columns:
      - name: k
        data_tests: [not_null, {relationships: {arguments: {to: ref('b'), field: k}}}]
""",
    "seeds/s.csv": "id\n1\n",
    "tests/a_and_dated.sql": "select 1 from {{ ref('a') }}, {{ ref('dated') }} where v < 0",
    "tests/by_the_clock.sql": "select 1 from {{ ref('noted') }} "
    "where current_date < date '2000-01-01'",
    "tests/of_a_day.sql": "select 1 from {{ ref('noted') }} "
    "where date '{{ var(\"as_of\") }}' is null",
}
BOTH = {"both", "not_null_both_k", "relationships_both_k__k__ref_b_"}
SCALED = {"scaled"} | BOTH
A = {"a", "a_and_dated"} | SCALED
DAY = {"dated", "a_and_dated", "of_a_day"}
CLOCK = {"by_the_clock"}
MODELS = ("a", "b", "scaled", "both", "dated", "noted", "seeded")
EVERYTHING = {*MODELS, "s"} | A | DAY | CLOCK


class Kept(Plain):
    """A project whose warehouse stays from one build to the next."""

    def __init__(self, root: Path, files: dict[str, str]) -> None:
        super().__init__(root, files)
        self.variables: dict[str, Any] = dict(GIVEN)
        self.environment = {"SMALL_DB": str(self.warehouse)}
        self.record, self.code = root / "record.json", list[Path]()
        self.load("a", "x,1\ny,2"), self.load("b", "x,10\ny,20")

    def load(self, name: str, rows: str) -> None:
        path = self.root / "data" / f"{name}.csv"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"k,v\n{rows}\n")

    def copy(self, to: Path) -> "Kept":
        shutil.copytree(self.root, to)
        found = object.__new__(Kept)
        found.__dict__ |= self.__dict__
        found.root, found.dbt, found.target = to, to / "dbt", to / "target"
        found.warehouse, found.record = to / "small.duckdb", to / "record.json"
        found.variables = dict(self.variables)
        found.environment = {"SMALL_DB": str(found.warehouse)}
        return found

    def look(self) -> Unchanged:
        files = {f"data/{p.name}": p for p in (self.root / "data").iterdir()}
        return Unchanged(
            self.record,
            self.warehouse,
            self.dbt,
            files,
            self.variables,
            code=self.code,
            environment=self.environment,
        )

    def would_run(self) -> set[str]:
        return EVERYTHING - {uid.split(".")[2] for uid in self.look().left_out}

    def rebuild(self) -> dict[str, str]:
        run = self.look()
        ended = self.build(*run.flags(), variables=self.variables)
        if {*ended.values()} <= {"success", "pass", "warn"}:
            run.remember(self.target)
        return ended

    def tables(self) -> dict[str, Any]:
        return {name: self.asked(f'select * from "{name}" order by all') for name in MODELS}


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Kept:
    found = Kept(tmp_path_factory.mktemp("unchanged") / "base", FILES)
    assert found.rebuild().keys() == EVERYTHING, found.said
    return found


@pytest.fixture
def small(base: Kept, tmp_path: Path) -> Kept:
    return base.copy(tmp_path / "copy")


CHANGES: dict[str, tuple[Callable[[Kept], Any], set[str]]] = {
    "nothing": (lambda k: None, set()),
    "a file": (lambda k: k.load("a", "x,1"), A),
    "another file": (lambda k: k.load("b", "x,1"), {"b"} | BOTH),
    "a file that is new to the lake": (lambda k: k.load("c", "x,1"), set()),
    "a variable in a macro that a macro calls": (lambda k: k.variables.update(factor=3), SCALED),
    "a variable that a model and a test ask for": (lambda k: k.variables.update(as_of="x"), DAY),
    "a variable of a schema file": (lambda k: k.variables.update(schema_note="m"), {"noted"}),
    "a variable that is gone": (lambda k: k.variables.pop("factor"), SCALED),
    "a variable nobody asks for": (lambda k: k.variables.update(unused=2), set()),
}


@pytest.mark.parametrize("change, reached", CHANGES.values(), ids=CHANGES)
def test_what_a_change_reaches_runs_and_no_more(small: Kept, change: Any, reached: set[str]):
    change(small)
    children = {"of_a_day", *CLOCK} if "noted" in reached else CLOCK
    assert small.would_run() == reached | children


def test_a_lake_that_was_moved_goes_on(small: Kept):
    assert small.environment["SMALL_DB"] == str(small.warehouse)  # a copy, in another folder
    assert small.would_run() == CLOCK


def edited(name: str) -> Callable[[Kept, pytest.MonkeyPatch], None]:
    return lambda small, _: small.write(name, (small.dbt / name).read_text() + "\n")


def another_version(name: str) -> Callable[[Kept, pytest.MonkeyPatch], None]:
    def change(_: Kept, patch: pytest.MonkeyPatch) -> None:
        real = unchanged._version
        patch.setattr(unchanged, "_version", lambda n: "0" if n == name else real(n))

    return change


def covenants_code(small: Kept, patch: pytest.MonkeyPatch) -> None:
    real, home = unchanged._held, Path(unchanged.covenant.__file__).parent
    patch.setattr(unchanged, "_held", lambda at: [("x", "")] if at == home else real(at))


def written_in(small: Kept, _: object) -> None:
    with duckdb.connect(str(small.warehouse)) as con:
        con.execute("update a set v = 100")


def put_back(small: Kept, _: object) -> None:
    small.warehouse.write_bytes(small.warehouse.read_bytes())


def written_beside(small: Kept, _: object) -> None:
    beside = small.warehouse.with_name(f"{small.warehouse.name}.wal")
    beside.write_bytes(b"what a program that still runs wrote last")


def cut_off(small: Kept, _: object) -> None:
    small.record.write_text(small.record.read_text()[:-20])


@pytest.mark.parametrize(
    "change",
    [
        *map(edited, ("macros/inner.sql", "models/a.sql", "models/schema.yml", "seeds/s.csv")),
        *map(edited, ("dbt_project.yml", "profiles.yml")),
        *map(another_version, unchanged.VERSIONS),
        covenants_code,
        lambda small, _: small.environment.update(DBT_FULL_REFRESH="1"),
        lambda small, _: small.environment.update(SMALL_DB="elsewhere"),
        lambda small, _: small.environment.update(TZ="Asia/Tokyo"),
        written_in,
        put_back,
        written_beside,
        cut_off,
        lambda small, _: small.warehouse.unlink(),
        lambda small, _: small.look(),  # a run that began and never ended well
    ],
    ids=[
        *("a macro", "a model", "a contract", "a seed", "the project", "the profile"),
        *unchanged.VERSIONS,
        *("covenant's code", "a flag of dbt's", "what the profile asks for", "a time zone"),
        *(
            "written in the warehouse",
            "another file as warehouse",
            "written beside it",
            "a record cut off",
        ),
        *("no warehouse", "a run that was stopped"),
    ],
)
def test_everything_runs_after(small: Kept, monkeypatch: pytest.MonkeyPatch, change: Any):
    change(small, monkeypatch)
    assert small.look().flags() == []


def test_a_build_that_failed_is_none_to_go_on_from(small: Kept):
    small.load("a", "x,-1")  # which a test refuses
    assert small.rebuild()["a_and_dated"] == "fail"
    small.load("a", "x,1\ny,2")
    assert small.rebuild().keys() == EVERYTHING


@pytest.mark.parametrize("name", ["models/a.sql", "../data/b.csv"])
def test_a_file_that_changes_while_dbt_runs_is_none_to_go_on_from(small: Kept, name: str):
    run = small.look()
    small.build(*run.flags(), variables=small.variables)
    small.write(name, (small.dbt / name).read_text() + "\n")
    run.remember(small.target)
    assert small.look().flags() == []


def test_a_plugins_code_counts_and_has_to_be_named(small: Kept):
    plugin = small.root / "plugin.py"
    plugin.write_text("rows = 1")
    small.write("profiles.yml", PROFILE.replace("threads: 4", "threads: 4, plugins: [plugin]"))
    with pytest.raises(ValueError, match="plugins: so say in `code`"):
        small.look()
    small.code = [plugin]
    before = small.look()._now
    plugin.write_text("rows = 2")
    assert small.look()._now != before


def test_a_folder_outside_the_project_counts(small: Kept):
    small.write("dbt_project.yml", PROJECT.replace("[macros]", "[macros, ../shared]"))
    before = small.look()._now
    small.write("../shared/more.sql", "{% macro more() %}{% endmacro %}")
    assert small.look()._now != before


UNKNOWN = {
    "models/x.sql": "select now() as n",
    "models/x2.sql": "select today() - 1 as n",
    "models/x3.sql": "select CURRENT_TIMESTAMP as n",
    "models/x4.sql": "select ago(interval 1 day) as n",
    "models/x5.sql": "select uuid() as n",
    "models/x6.sql": "select k as n from {{ ref('a') }} using sample 1",
    "models/x7.sql": "select k as n from read_csv('data/' || 'a.csv')",
    "models/x8.sql": "select k as n from 'data/a.csv'",
    "models/x9.sql": 'select k as n from "data/a.csv"',
    "models/x10.sql": "select k as n from read_csv(['data/a.csv'])",
    "models/x11.sql": "select k as n from read_csv('data/../data/a.csv')",
    "models/x12.sql": "select '{{ env_var(\"HOME\") }}' as n",
    "models/x13.sql": "select '{{ run_started_at }}' as n",
    "models/x13b.sql": "select '{{ modules.datetime.datetime.now() }}' as n",
    "models/x14.sql": "{% set n = run_query('select 1').rows[0][0] if execute else 0 %}"
    "select {{ n }} as n",
    "models/known.sql": "select {{ modules.re.sub('[^0-9]', '', 'a1') }} as n",
    "models/x15.sql": "select (select count(*) from duckdb_tables()) as n",
    "models/x16.sql": "{{ config(materialized='ephemeral') }}select now() as n",
    "models/x17.sql": "select * from {{ ref('x16') }}",
    "models/x18.py": "def model(dbt, session):\n    return session.sql('select 1 as n')\n",
    "models/after.sql": "select * from {{ ref('x') }}",
    "models/warned.sql": "select 1 as n",
    "models/x19.sql": "select 1 as n",
    "models/x19.yml": "models:\n- name: x19\n  config: {meta: {n: \"{{ env_var('HOME') }}\"}}\n",
    "models/told.sql": "select 1 as n",
    "models/told.yml": "models:\n- name: told\n  columns:\n  - name: n\n    data_tests:\n"
    "    - accepted_values: {name: x20, arguments: {values: [1, \"{{ env_var('N', '2') }}\"], "
    "quote: false}}\n",
    "tests/warns.sql": "{{ config(severity='warn') }}select 1 from {{ ref('warned') }}",
}


def test_what_can_not_be_known_runs_each_time_with_all_that_is_made_from_it(tmp_path: Path):
    files = {k: v for k, v in FILES.items() if "noted" not in v and "seeded" not in k}
    odd = Kept(tmp_path / "odd", files | UNKNOWN)
    first = odd.rebuild()
    assert first["warns"] == "warn", odd.said
    again = odd.rebuild()
    unknown = {Path(name).stem for name in UNKNOWN} - {"warned", "x16", "known"} | {"x20"}
    assert again.keys() == unknown, odd.said


@pytest.mark.parametrize(
    "sql, reads, always",
    [
        ("select * from read_parquet('a.parquet')", {"a.parquet"}, False),
        ("select * from READ_CSV ( 'a.parquet' , header = true)", {"a.parquet"}, False),
        ("select 'read_csv(''x'')', \"from\" from t -- glob('x')", set(), False),
        ("select date_trunc('month', d), year(d) from t, unnest([1]), range(3)", set(), False),
        ("from outside.t", set(), True),
        ("with u as (select 1 as n) select * from u, t", set(), False),
        ("select * from (pivot t on k using sum(v))", set(), True),
        ("select * from read_xlsx('b.xlsx')", set(), True),
        ("select * from st_read('b.shp')", set(), True),
        ("select * from postgres_scan('dbname=x', 'public', 't')", set(), True),
        ("select * from query_table('t')", set(), True),
        ("select * from t tablesample 10%", set(), True),
        ("select getvariable('x')", set(), True),
        ("", set(), True),
        ("select * from rows_of()", set(), True),
        # A quoted name of a function is that function.
        ("select * from \"query_table\"('t')", set(), True),
        ("select * from main.\"query\"('select * from t')", set(), True),
        ("select * from \"QUERY_TABLE\" /* t */ ('t')", set(), True),
        ('select "now"() from t', set(), True),
        ("select * from \"read_parquet\"('a.parquet')", {"a.parquet"}, False),
        # A macro in the place of one of DuckDB\'s: in the warehouse, or made by a file.
        ("select lower(k) from t", set(), True),
        ("select s.upper(k) from t", set(), True),
        ("select reverse(k) from t", set(), True),
        # Each with a comment or other marks in the statement that made its macro.
        ("select ceil(k) from t", set(), True),
        ("select floor(k) from t", set(), True),
        ("select round(k) from t", set(), True),
        ("select sign(k) from t", set(), True),
        ("select trunc(k) from t", set(), True),
        ("select sqrt(k) from t", set(), True),
        ("select exp(k) from t", set(), True),
        ("select k, main.value_of(k) from t", set(), True),
        (
            "select 5!, -k, k like 'a%', k || 'a', coalesce(k, 1), count(*) over () from t",
            set(),
            False,
        ),
        # Deeper than Python calls itself.
        ("select " + " || ".join(["k"] * 300) + " from t", set(), False),
        ("select " + "abs(" * 300 + "k" + ")" * 300 + " from t", set(), False),
        (
            "select " + "case when k = 0 then 0 else " * 500 + "1" + " end" * 500 + " from t",
            set(),
            False,
        ),
    ],
)
def test_what_a_query_says_that_it_reads(tmp_path: Path, sql: str, reads: set[str], always: bool):
    node = {"resource_type": "model", "depends_on": {}, "compiled_code": sql}
    made = {"t": {"resource_type": "model", "name": "t", "schema": "main"}}
    node["unique_id"] = "own"
    (tmp_path / "dbt_project.yml").write_text(
        'on-run-start: "CREATE OR REPLACE TEMP MACRO {{ target.schema }}.reverse(x) AS 1"\n'
    )
    (tmp_path / "made.sql").write_text(
        "create macro /* c */ ceil(x) as 1;\n"
        "create /* c */ macro floor(x) as 1;\n"
        "create macro -- c\nround(x) as 1;\n"
        "create macro 'sign'(x) as 1;\n"
        '"create macro \\"trunc\\"(x) as 1"\n'
        "create {# c #} or replace {% if true %} temp {% endif %} macro sqrt(x) as 1;\n"
        'create function if not exists "my db" . /* c */ main . exp(x) as 1;\n'
    )
    with duckdb.connect(str(tmp_path / "kept.duckdb")) as con:
        con.execute("create schema s; create macro s.upper(x) as 1; create macro lower(x) as 2")
    macros = unchanged._macros_made([tmp_path], tmp_path / "kept.duckdb")
    found = unchanged._Looking(tmp_path, {}, ["a.parquet"], made, macros).at(node, "success")
    assert (found.files & {"a.parquet"}, bool(found.always)) == (reads, always), found.always


@pytest.mark.parametrize(
    "sql",
    [
        "select v from a",
        "select v from small.Main.A",
        "with a as (select v from a) select v from a",  # a CTE does not read itself
        "with a as (select 1 as n) select v from main.a",
        # Before `union` a CTE of the same name is the table.
        "with recursive a as (select k, v from a union all select k, v from a where v < 0) "
        "select v from a",
        "with recursive a as (select v from a union all select v + 1 from a where v < 0) "
        "select v from a",
    ],
)
def test_a_model_that_reads_a_table_by_name_runs_when_that_table_changes(tmp_path: Path, sql: str):
    files = {
        "profiles.yml": PROFILE.replace("threads: 4", "threads: 1"),
        "models/a.sql": "select * from read_csv('data/a.csv')",
        "models/b.sql": sql,
    }
    small = Kept(tmp_path / "by-name", files)
    assert small.rebuild() == {"a": "success", "b": "success"}, small.said
    small.load("a", "x,9\ny,8")
    run = small.look()
    assert "model.small.b" not in run.left_out
    assert small.rebuild() == {"a": "success", "b": "success"}, small.said
    assert small.asked("select * from a order by all") == [("x", 9), ("y", 8)]
    assert small.asked("select * from b order by all") == [(8,), (9,)]


@pytest.mark.parametrize(
    "line",
    [
        "create macro " + "{{}}." * 20_000,
        "create macro " + "a . " * 25_000,
        "create /* " * 12_000,
        "create {% " * 11_000 + "%}",
        "create " + "or " * 33_000,
        "create macro " + '"' * 100_000,
    ],
)
def test_a_long_line_is_searched_for_macros_in_no_time(tmp_path: Path, line: str):
    (tmp_path / "long.sql").write_text(line)
    duckdb.connect(str(tmp_path / "kept.duckdb")).close()
    began = time.monotonic()
    unchanged._macros_made([tmp_path], tmp_path / "kept.duckdb")
    assert time.monotonic() - began < 5


def test_taking_a_query_apart_leaves_duckdbs_shared_connection_free():
    unchanged._taken_apart("select v from a")
    assert duckdb.sql("select 1").fetchall() == [(1,)]


def test_a_model_that_reads_another_database_runs_when_that_table_changes(tmp_path: Path):
    other = tmp_path / "other.duckdb"
    with duckdb.connect(str(other)) as con:
        con.execute("create table t as select 1 as n")
    files = {
        "models/a.sql": "{{ config(pre_hook=\"attach if not exists '"
        + str(other)
        + "' as other\") }}\nselect n from other.t",
    }
    small = Kept(tmp_path / "attach", files)
    assert small.rebuild() == {"a": "success"}, small.said
    with duckdb.connect(str(other)) as con:
        con.execute("update t set n = 9")
    assert small.look().flags() == []
    assert small.rebuild() == {"a": "success"}, small.said
    assert small.asked("select * from a") == [(9,)]


def test_a_variable_of_a_macro_that_dbt_calls_by_itself_counts_for_every_model(tmp_path: Path):
    macro = (
        "{% macro generate_alias_name(custom_alias_name=none, node=none) %}"
        "{{ node.name ~ var('ending', '') }}{% endmacro %}"
    )
    one = Kept(tmp_path / "one", {"macros/names.sql": macro, "models/a.sql": FILES["models/a.sql"]})
    assert one.rebuild() == {"a": "success"}, one.said
    assert len(one.look().left_out) == 1
    one = Kept(one.root, {})
    assert one.rebuild() == {"a": "success"}
    one.variables["ending"] = "_x"
    assert one.rebuild() == {"a": "success"} and one.asked("select count(*) from a_x") == [(2,)]


def _typed(name: str) -> str:
    return (
        f"models:\n- name: {name}\n  config: {{contract: {{enforced: true}}}}\n"
        "  columns: [{name: k, data_type: varchar}, {name: v, data_type: bigint}]\n"
    )


VIEWS = {
    "models/a.sql": "select k, v::bigint as v from read_csv('data/a.csv')",
    "models/a.yml": _typed("a"),
    "models/seen.sql": "{{ config(materialized='view') }}"
    "select k, v from {{ ref('a') }} where v > 0",
    "models/seen.yml": _typed("seen"),
    "models/above.sql": "{{ config(materialized='view') }}select * from {{ ref('seen') }}",
    "models/asked.sql": "{{ config(materialized='view') }}"
    "select k, v * {{ var('factor') }} as v from {{ ref('a') }}",
    "models/loose.sql": "select * from read_csv('data/b.csv')",
    "models/on_loose.sql": "{{ config(materialized='view') }}select * from {{ ref('loose') }}",
    "models/counted.sql": "select count(*) as n from {{ ref('above') }}",
    "models/apart.sql": "select 1 as one",
    "tests/seen_is_small.sql": "select 1 from {{ ref('seen') }} where v > 100",
}
VIEW_MODELS = ("a", "seen", "above", "asked", "loose", "on_loose", "counted", "apart")


def test_a_view_that_would_be_written_word_for_word_again_stands(tmp_path: Path):
    kept = Kept(tmp_path / "kept", VIEWS)
    assert kept.rebuild().keys() == {*VIEW_MODELS, "seen_is_small"}, kept.said

    def same_as_a_full_build(name: str) -> None:
        full = kept.copy(tmp_path / name)
        full.record.unlink(), full.warehouse.unlink()
        assert {*full.rebuild().values()} == {"success", "pass"}
        for model in VIEW_MODELS:
            asked = f'select * from "{model}" order by all'
            assert kept.asked(asked) == full.asked(asked), model

    kept.load("a", "x,1\ny,2\nz,3")
    run = kept.copy(tmp_path / "looked").look()
    # Its rows are others now, so nobody may take it for one that stayed as it was.
    assert "model.small.seen" in run.standing and "model.small.seen" not in run.left_out
    assert kept.rebuild() == dict.fromkeys(("a", "counted"), "success") | {"seen_is_small": "pass"}
    same_as_a_full_build("rows")

    kept.variables["factor"] = 5
    assert kept.rebuild().keys() == {"asked"}
    same_as_a_full_build("variable")

    kept.load("b", "x,one")  # a table without types of its own has others now
    assert kept.rebuild().keys() == {"loose", "on_loose"}
    same_as_a_full_build("types")

    kept.load("a", "x,1\ny,200")  # what reads the view is not saved from its test
    assert kept.rebuild()["seen_is_small"] == "fail"
    assert kept.look().flags() == []


def test_dbt_leaving_out_more_than_was_meant_is_noticed(small: Kept):
    run = small.look()
    small.build("--exclude", "both", variables=small.variables)
    run.left_out.clear()
    with pytest.raises(ValueError, match="did not run both, not_null_both_k, .*never built"):
        run.remember(small.target)


def test_a_walk_of_changes_gives_the_tables_and_the_verdicts_of_full_builds(
    small: Kept, tmp_path: Path
):
    dice, left_out, refused = random.Random(7), 0, 0  # noqa: S311 - no secret
    for step in range(6):
        for _ in range(dice.choice([1, 1, 2])):
            what = dice.choice(["a", "b", "factor", "as_of", "nothing"])
            if what in ("a", "b"):  # less than zero breaks a rule
                small.load(
                    what, "\n".join(f"{k},{dice.choice([-1, *[1, 2, 3, 4] * 3])}" for k in "xyz")
                )
            elif what != "nothing":
                small.variables[what] = dice.choice(
                    [2, 3] if what == "factor" else ["2026-01-01", "2026-01-02"]
                )
        run = small.rebuild()
        full = small.copy(tmp_path / f"full-{step}")
        full.record.unlink(missing_ok=True), full.warehouse.unlink()
        whole = full.rebuild()
        good = {"success", "pass"}
        broken = {name for name, how in whole.items() if how not in good}
        assert {name for name, how in run.items() if how not in good} == broken
        left_out += len(whole) - len(run)
        refused += bool(broken)
        if not broken:
            assert small.tables() == full.tables()
            assert (
                json.loads(small.record.read_text())["nodes"]
                == json.loads(full.record.read_text())["nodes"]
            )
    assert left_out > 10 and refused, "the walk has to meet both"
