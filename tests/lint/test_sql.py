"""The `sql` gate: each kind of finding seen, and what is close to it let be."""

import copy
import datetime as dt
import re
from pathlib import Path

import duckdb
import pytest
import yaml
from incremental_shop import contract, furnish
from pydantic import ValidationError
from sqlfluff.core import Linter

from covenant import sqlforms, sqlties
from covenant.cli import main
from covenant.guard import ContractSqlRefused
from covenant.lint import FIXES
from covenant.lint import sql as gate
from covenant.project import SqlRules
from covenant.sqllayout import laid_out
from covenant.sqlread import Reader, Word, _Item, _State, parsed, unmarked
from covenant.sqlrules import Judge
from covenant.sqltree import depth

MODELS = "transform/models/intermediate"
MART = "contracts/models/fct_daily_sales.odcs.yaml"
TODAY = dt.date(2026, 6, 1)
STG = "{{ ref('stg_orders') }}"


def write(shop, **models: str) -> None:
    """Models by hand, and macros where a name begins with `macro_`."""
    for name, sql in models.items():
        folder = "transform/macros" if name.startswith("macro_") else MODELS
        shop.write(f"{folder}/{name}.sql", sql.replace("STG", STG))


def found(shop, kind: str, **models: str) -> list[str]:
    write(shop, **models)
    return [f.text for f in Judge(shop.project).findings() if f.kind == kind]


def rules(shop, **given) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(sql=given))


def excused(shop, *exceptions: dict[str, str]) -> None:
    rules(shop, exceptions=[{"reason": "the reason of a test"} | each for each in exceptions])


def named(contract: dict, name: str) -> dict:
    return next(p for p in contract["customProperties"] if p["property"] == name)


def shown(shop, capsys, today: dt.date = TODAY) -> tuple[int, str]:
    code = gate.run(shop.root, today=today)
    return code, capsys.readouterr().out


# ------------------------------------------------------------------- what is repeated

OPEN = "select order_id, amount from {} where status = 'open' and amount > 5"


def test_a_query_that_stands_twice_is_found_whatever_it_is_called(shop) -> None:
    (said,) = found(
        shop,
        "repeated_query",
        int_a="with big as (select status, sum(amount) as s from STG group by status)\n"
        "select status from big",
        int_b="select t.s from (\n  SELECT o.status, SUM(o.amount) AS s\n  FROM STG as o\n"
        "  GROUP BY o.status -- each\n) as t",
    )
    assert f"int_a ({MODELS}/int_a.sql:1), int_b ({MODELS}/int_b.sql:2)" in said
    assert "Make it a model of its own" in said


def test_a_query_that_stands_twice_in_one_model_is_found_too(shop) -> None:
    query = "select status, max(amount) as m from STG group by status"
    said = found(
        shop,
        "repeated_query",
        int_a=f"with a as ({query}),\nb as ({query})\nselect a.m from a inner join b on a.m = b.m",
    )
    assert len(said) == 1


def test_a_macro_that_writes_a_query_is_one_when_two_models_call_it(shop) -> None:
    said = found(
        shop,
        "repeated_query",
        macro_paid="{% macro paid() %}select order_id from {{ ref('stg_orders') }} where "
        "status = 'paid'{% endmacro %}",
        int_a="with p as ({{ paid() }}) select order_id from p",
        int_b="with q as ({{ paid() }}) select order_id from q",
    )
    assert len(said) == 1 and "int_a" in said[0] and "int_b" in said[0]


def test_a_repeated_query_that_reads_nothing_is_to_be_a_variable(shop) -> None:
    query = "with day as (select cast('2026-01-01' as date) as d) select d from day"
    (said,) = found(shop, "repeated_query", int_a=query, int_b=query.replace("day", "one"))
    assert "make it a variable or a macro" in said


def test_columns_taken_from_one_model_are_no_repeated_query(shop) -> None:
    query = "with o as (select order_id, status from STG) select status from o"
    joined = "select status from STG as o where exists (select 1 from STG as x where x.a = o.b)"
    other = joined.replace("status", "amount")
    assert not found(shop, "repeated_query", int_a=query, int_b=query, int_c=joined, int_d=other)


PER_DAY = "select status, ordered_on, sum(amount) as t from STG group by status, ordered_on"
Z = "{{ ref('int_z') }}"
JOINED = f"from STG as a inner join {Z} as b on b.order_id = a.order_id"


@pytest.mark.parametrize(
    "other",
    [
        PER_DAY,
        f"with a as ({PER_DAY}) select status, t from a",
        "select ordered_on, sum(s.amount) as t, s.status from STG as s group by ordered_on, status",
    ],
)
def test_a_whole_model_is_a_query_like_any_other(shop, other) -> None:
    (said,) = found(shop, "repeated_query", int_a=PER_DAY, int_b=other)
    assert "int_a" in said and "int_b" in said and "Make it a model" in said


def test_a_model_of_covenants_own_counts_with_one_by_hand(shop) -> None:
    (path,) = [p for p in shop.root.rglob("fct_daily_sales.sql") if "/models/" in str(p)]
    (said,) = found(shop, "repeated_query", int_a=path.read_text())
    assert "int_a" in said and "fct_daily_sales" in said


@pytest.mark.parametrize(
    ("one", "other", "kinds"),
    [
        # Two sides of a join are two tables.
        ("a.amount > 10", "b.amount > 10", set()),
        ("a.amount > 10", "a.amount > 10", {"repeated_query"}),
        ("10 < a.amount", "a.amount > 10.0", {"repeated_query"}),
        # A bare name says neither.
        ("a.amount > 10", "amount > 10", {"repeated_query"}),
        ("a.amount > 10 and b.amount < 5", "b.amount > 10 and a.amount < 5", set()),
        ("a.amount between 1 and 10", "a.amount >= 1 and a.amount <= 10", {"repeated_query"}),
        ("a.amount between 1 and 10", "b.amount between 1 and 10", set()),
        # Another table by the same name is another alias of it.
        ("a.status in ('x', 'y')", "b.status in ('x', 'y')", set()),
    ],
)
def test_behind_a_join_a_rule_is_of_the_table_it_names(shop, one, other, kinds) -> None:
    made = {
        name: f"with x as (select count(*) as n {JOINED} where {where}) select n from x"
        for name, where in (("int_a", one), ("int_b", other))
    }
    write(shop, int_z="select 'a' as order_id, 1 as amount, 'x' as status", **made)
    kept = [f for f in Judge(shop.project).findings() if f.kind.startswith("repeated")]
    assert {f.kind for f in kept} == kinds


def test_a_rule_follows_a_column_to_where_it_comes_from(shop) -> None:
    """int_b takes its amount from the orders, by way of a CTE, a star and a cast."""
    held = "with x as (select *, 1 as one from STG) select order_id, cast(amount as bigint) as "
    write(shop, int_z=f"{held}amount from x")
    rule = "select count(*) as n {} where {}.amount > 10"
    (said,) = found(shop, "repeated_rule", int_a=rule.format(JOINED, "a"),
                    int_b="select one from (select 1 as one, amount from {{ ref('int_z') }}) as q "
                    "where q.amount > 10")  # fmt: skip
    assert "int_a" in said and "int_b" in said
    # And in models that know nothing of each other the same words are one rule.
    write(shop, int_z="select 'a' as order_id, 1 as amount")
    assert found(shop, "repeated_rule", int_a="select 1 as x from STG where amount > 10")


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("select a from STG where a > 100", "select 1 as x from STG as o where 100<o.A"),
        ("select a from STG where a in ('x', 'y')", "select b from STG where a in ('x','y') and b"),
        ("select a from STG where a in ('x', 'y', 1)", "select 1 from t where a in (1,'y','x')"),
        ("select a from STG where a not in (1, 2)", "select b from STG where a not in (2, 1.0, 2)"),
        ("select a from STG where flag is not true", "select b from STG where flag is not true"),
        (
            "select case when a > 1 then 'x' else 'y' end as c from STG",
            "select d, case when a > 1 then 'x' else 'y' end as e from STG",
        ),
        ("select coalesce(a, 'none') as a from STG", "select b, coalesce(a, 'none') as c from STG"),
        (
            "select a from STG where paid and not sent",
            "select b from STG where b = 1 and not sent and paid",
        ),
        (
            "select a from STG qualify row_number() over (partition by k order by t desc, a) = 1",
            "select b from STG qualify row_number() over (partition by k order by t desc, b) = 1",
        ),
        ("select quantile_cont(p, 0.9) as q from STG", "select k, quantile_cont(p, 0.9) from STG"),
        (
            "select count(*) filter (where sent) as q from STG",
            "select k, count(*) filter (where sent) as r from STG",
        ),
        ("select a from STG where d between 1 and 9", "select b from STG where d between 1 and 9"),
        ("select a from STG where d between 1 and 9", "select b from STG where 9 >= d and d >= 1"),
        ("select a from STG where a > 100", "select b from STG where a > 100.0"),
        ("select a from STG where n < {{ var('m') }}", "select 1 from t where n < {{ var('m') }}"),
    ],
)  # fmt: skip
def test_a_rule_that_stands_in_two_models_is_found(shop, one, other) -> None:
    (said,) = found(shop, "repeated_rule", int_a=one, int_b=other)
    assert "int_a" in said and "int_b" in said and "Make it a column" in said


@pytest.mark.parametrize("other", ["a in ('x', 'z')", "a in ('x', b)", "'x' in (a, 'y')"])
def test_two_sets_that_differ_are_two_rules(shop, other) -> None:
    one = "select a from STG where a in ('x', 'y')"
    assert not found(shop, "repeated_rule", int_a=one, int_b=f"select b from STG where {other}")


@pytest.mark.parametrize(
    "sql",
    [
        "select a.x from STG as a inner join STG as b on a.k = b.k and a.d >= b.d",
        "select x from STG where x is not null and y is null",
        "select sum(x) as x, max(y) as y from STG",
        "select x from STG where status = 'open'",
        "select x from STG where amount > 0",
        "select coalesce(x, 0) as x, coalesce(y, '') as y from STG",
        "select first_name || ' ' || last_name as name from STG",
        "select x from read_parquet('f', hive_partitioning = false, filename = true)",
    ],
)
def test_what_decides_nothing_is_no_rule(shop, sql) -> None:
    assert not found(shop, "repeated_rule", int_a=sql, int_b=sql)


def test_a_rule_in_a_macro_and_in_a_model_stands_twice_and_in_a_macro_alone_once(shop) -> None:
    macro = "{% macro is_big(x) %}({{ x }} > 100 and paid is true){% endmacro %}"
    calls = "select a from STG where {{ is_big('amount') }}"
    assert not found(shop, "repeated_rule", macro_big=macro, int_a=calls, int_b=calls)
    again = "select a from STG where paid is true"
    (said,) = found(shop, "repeated_rule", int_c=again)
    assert "macro is_big (transform/macros/macro_big.sql:1)" in said and "int_c" in said


def test_a_rule_of_a_contract_counts_with_its_line(shop) -> None:
    shop.edit(MART, lambda d: named(d, "filter").update(value="amount > 100"))
    (said,) = found(shop, "repeated_rule", int_a="select a from STG where amount > 100")
    line = int(re.search(rf"{MART}:(\d+)", said)[1])
    assert "amount > 100" in (shop.root / MART).read_text().split("\n")[line - 1]


def test_both_sides_of_a_branch_are_read(shop) -> None:
    sql = "select a from STG {% if var('x') %}where n > 5{% else %}where n > 6{% endif %}"
    said = found(
        shop,
        "repeated_rule",
        int_a=sql,
        int_b="select b from STG where n > 5",
        int_c="select c from STG where n > 6",
    )
    assert len(said) == 2


# ------------------------------------------------------------------------- stacked


@pytest.mark.parametrize(
    ("sql", "deep"),
    [
        ("select a from t", 0),
        ("with x as (select a from t) select a from x", 1),
        ("with x as (select a from t), y as (select a from u) select x.a from x join y on true", 1),
        ("with x as (select a from t), y as (select a from x) select a from y", 2),
        ("select a from (select a from t) as x", 1),
        ("select a from (select a from (select a from t) as x) as y", 2),
        ("with x as (select a from t) select a from t where exists (select 1 from x)", 1),
        ("with x as (select a from t), y as (select a from t where a in (select a from x)) "
         "select a from y", 2),
        ("with recursive x as (select 1 as a union all select a + 1 as a from x) "
         "select a from x", 1),
    ],
)  # fmt: skip
def test_how_deep_queries_stack(sql, deep) -> None:
    assert len(depth(parsed(sql))) == deep


def test_a_stacked_model_is_named_with_its_queries(shop) -> None:
    sql = "with x as (select a from STG), y as (select a from x) select a from y"
    (said,) = found(shop, "stacked", int_a=sql)
    assert "int_a stacks 2 queries" in said and "y < x" in said
    with pytest.raises(ValidationError, match="less than or equal to 1"):
        SqlRules(depth=2)


def test_a_test_of_dbts_may_not_stack_queries_either(shop, capsys) -> None:
    sql = "with x as (\n    select a from STG\n), y as (select a from x)\n\nselect a from y\n"
    shop.write("transform/tests/a_is_known.sql", sql.replace("STG", STG))
    code, said = shown(shop, capsys)
    assert code == 1 and "FAIL stacked: a_is_known stacks 2 queries" in said
    excused(shop, {"kind": "stacked", "model": "a_is_known", "approved_by": "ana, 2026-05-30"})
    assert shown(shop, capsys)[0] == 0


# ------------------------------------------------------------------------- by hand


def test_a_model_by_hand_is_a_finding_unless_it_is_an_algorithm(shop) -> None:
    recursive = (
        "with recursive x as (select 1 as a union all select a + 1 as a from x where a < 9)"
        "\nselect a from x"
    )
    text = "select regexp_extract(a, '[0-9]+') as a from STG"
    write(shop, int_a="select a from STG", int_walk=recursive, int_text=text)
    write(shop, int_files="select a from {{ from_files() }}")
    shop.write("transform/macros/f.sql", "{% macro from_files() %}read_csv('x'){% endmacro %}")
    code = "def model(dbt, session):\n    from shop.rules import tidy\n\n    return tidy(session)\n"
    shop.write(f"{MODELS}/int_python.py", code)
    shop.edit("covenant.yaml", lambda d: d["build"].update(packages=["shop"]))
    whys = {"walk": "recursive", "text": "parsing", "files": "files", "python": "package"}
    assert len(found(shop, "by_hand")) == 5
    excused(shop, *({"kind": "by_hand", "model": f"int_{n}", "what": w} for n, w in whys.items()))
    (said,) = found(shop, "by_hand")
    assert "int_a.sql is written by hand" in said


@pytest.mark.parametrize("what", ["recursive", "parsing", "files", "package"])
def test_a_reason_the_model_does_not_bear_is_a_finding(shop, what) -> None:
    excused(shop, {"kind": "by_hand", "model": "int_a", "what": what})
    (said,) = found(shop, "by_hand", int_a="select a, max(b) over (partition by a) as b from STG")
    assert f"excused as {what}, and nothing in " in said


@pytest.mark.parametrize(
    "taken",
    [
        "regexp_extract(a, 'x')", "string_split(a, ',')[1]", "split_part(a, ',', 1)", "unnest(b)",
        "strptime(a, '%d %b')", "json_extract(a, '$.b')", "a ->> 'b'", "a -> 'b'", "substr(a, 2)",
        "a similar to 'x+'", "{{ outer(a) }}",
    ],
)  # fmt: skip
def test_what_takes_a_value_apart_is_parsing(shop, taken) -> None:
    """A macro that calls another does what that one does."""
    macros = "{% macro inner(t) %}regexp_replace({{ t }}, 'x', ''){% endmacro %}\n"
    macros += "{% macro outer(t) %}lower({{ inner(t) }}){% endmacro %}\n"
    shop.write("transform/macros/parts.sql", macros.replace("(a)", "('a')"))
    excused(shop, {"kind": "by_hand", "model": "int_a", "what": "parsing"})
    sql = f"select {taken.replace('outer(a)', "outer('a')")} as c from STG"
    assert found(shop, "by_hand", int_a=sql) == []


@pytest.mark.parametrize(
    ("line", "packages", "borne"),
    [
        ("from shop import rules", ["shop"], True),
        ("import shop.rules", ["shop"], True),
        ("from shop import rules", [], False),  # no build pins what that code is
        ("import shopping", ["shop"], False),
        ("import pyarrow", ["shop"], False),
    ],
)
def test_a_model_in_python_is_there_to_run_the_projects_package(shop, line, packages, borne):
    code = f"def model(dbt, session):\n    {line}\n\n    return None\n"
    shop.write(f"{MODELS}/int_python.py", code)
    shop.edit("covenant.yaml", lambda d: d["build"].update(packages=packages))
    excused(shop, {"kind": "by_hand", "model": "int_python", "what": "package"})
    assert (found(shop, "by_hand") == []) is borne


@pytest.mark.parametrize(
    ("expression", "said"),
    [
        ("(select max(amount) from stg_orders)", "a query"),
        ("case when a > 1 then case when b > 1 then 1 end end", "a case inside a case"),
        (" + ".join(f"abs(c{n})" for n in range(8)), "15 calls, comparisons and choices"),
        ("sum(amount) filter (where status = 'paid')", None),
    ],
)
def test_an_expression_of_a_contract_has_a_limit(shop, monkeypatch, expression, said) -> None:
    """The guard refuses some of these as well; here only the length is asked."""
    judge = Judge(shop.project)
    table = judge.tables["fct_daily_sales"]
    monkeypatch.setattr(type(table), "custom", lambda self, key: {"filter": expression}.get(key))
    judge.sources.contracts = judge._said(table)
    texts = [f.text for f in judge._long_expressions()]
    assert [said in text for text in texts] == ([True] if said else [])


# ---------------------------------------------------------------------------- forms

NEWEST = "select a from t qualify row_number() over (partition by k order by {}) = 1"
OTHERS = [
    ("one_row_per_key", "select distinct on (k) k, a from STG"),
    ("one_row_per_key", "select a from STG order by t desc limit 1"),
    ("one_row_per_key", "select k, any_value(a) as a from STG group by k"),
    ("one_row_per_key", "select k, arg_max(a, t) as a from STG group by k"),
    ("one_row_per_key", "select arg_max(a, (t, k)) as a, arg_max(b, (t, k)) as b from STG"),
    ("one_row_per_key", NEWEST.format("t desc")),
    ("one_row_per_key", "select n from (select row_number() over () as n from t) where n = 1"),
    ("one_row_per_key", "select a from t qualify row_number() over (order by b, a) = 1 or b > 1"
     " or rank() over (order by b, a) = 1"),
    ("one_row_per_key", "select a, dense_rank() over (order by b, a) as r from t qualify r <= 1"),
    ("one_row_per_key", "with n as (select a, row_number() over (order by b, a) as nth from t) "
     "select t.a from t left join n on n.a = t.a and n.nth = 1"),
    ("one_row_per_key", "with n as (select a, row_number() over (order by b, a) as nth from t) "
     "select a from n qualify nth < 3"),
    ("one_row_per_key", "select k, mode(a) as a from STG group by k"),
    ("one_row_per_key", "select a from STG limit 5"),
    ("one_row_per_key", "select a from STG tablesample 10%"),
    ("one_row_per_key", "select a from STG using sample 5 rows"),
    ("one_row_per_key", "select k, string_agg(a, ',') as a from STG group by k"),
    ("one_row_per_key", "select k, list(a)[1] as a from STG group by k"),
    ("one_row_per_key", "select lag(a) over (partition by k) as a from STG"),
    ("present_or_absent", "select a from STG where a in (select b from t)"),
    ("present_or_absent", "select a from STG where a not in (select b from t)"),
    ("present_or_absent", "select a from STG as s left join t on s.a = t.b where t.b is null"),
    ("present_or_absent", "select a from STG as s anti join t on s.a = t.b"),
    ("empty_values_compared", "select a from STG where coalesce(a, '') = coalesce(b, '')"),
    ("choice", "select if(a, 1, 2) as x from STG"),
    ("conditional_aggregate", "select sum(case when a then b end) as x from STG"),
    ("conditional_aggregate", "select sum(case when a then 1 else 0 end) as x from STG"),
    ("conditional_aggregate", "select count_if(a) as x from STG"),
    ("type", "select try_cast(a as date) as x from STG"),
    ("names_of_columns", "select a, sum(b) as b from STG group by all"),
    ("rows_below_each_other", "select a from STG union select a from t"),
    ("rows_below_each_other", "select a from STG union by name select a from t"),
    ("rows_below_each_other", "select a from STG union all select a from t"),
    ("distinct", "select distinct s.a from STG as s inner join t on s.a = t.a"),
    ("no_order", "select a from STG order by a"),
    ("join", "select s.a from STG as s natural join t"),
]  # fmt: skip
COMMITTED = [
    NEWEST.format("t desc, a"),
    "select k, arg_max(a, (t, a)) as a, arg_max(b, (t, b)) as b from STG group by k",
    "select a from STG as s where not exists (select 1 from t where t.b = s.a)",
    "select a from STG as s left join t on s.a = t.b where t.other is null",
    "select a from STG where a is distinct from b and coalesce(a, 1) = 1",
    "select case when a then 1 else 2 end as x from STG",
    "select sum(b) filter (where a) as x, sum(case when a then 1 when b then 2 end) as y from STG",
    "select max(case when a then b else 0 end) as x, sum(case when a then b else c end) from t",
    "select cast(a as date) as x from STG",
    "select case when a is null or b then try_cast(a as date) else error('no day') end as x from t",
    "select a, sum(b) as b from STG group by a",
    "select a from STG union all by name select a from t",
    "select distinct a from STG",
    "select a from t order by a, b limit 10",
    "select first_value(a) over (partition by b order by c) as x from t",
    "select a, rank() over (order by b) as place from STG",
    "with n as (select a, row_number() over (order by b, a) as nth from t) "
    "select a from n where nth > 1",
    "select a from STG qualify rank() over (partition by k order by b) <= 3",
    "select a from STG where exists (select 1 from t where t.a = b limit 1)",
    "select k, string_agg(a, ',' order by a) as a, list(b) as b from STG group by k",
    "select sum(a) over (order by b) as x, max(a) over (partition by k) as y from STG",
]


@pytest.mark.parametrize(("form", "sql"), OTHERS)
def test_what_is_written_another_way_is_found(shop, form, sql) -> None:
    said = found(shop, "form", int_a=sql)
    assert said and all(f"({form})" in text for text in said)


ONLY = "filter (where a > 5)"
GROUPS = "(values (1, 3), (1, 8), (1, 9), (2, 4), (3, 7), (4, null)) as t (k, a)"


@pytest.mark.parametrize(
    ("figure", "instead", "advice"),
    [
        ("sum(case when a > 5 then a end)", f"sum(a) {ONLY}", "`sum(…) filter (where …)`"),
        ("sum(if(a > 5, a))", f"sum(a) {ONLY}", "`sum(…) filter (where …)`"),
        ("avg(if(a > 5, a, null))", f"avg(a) {ONLY}", "`avg(…) filter (where …)`"),
        ("count(iff(a > 5, 1, null))", f"count(1) {ONLY}", "`count(…) filter (where …)`"),
        ("sum(case when a > 5 then a else 0 end)", f"coalesce(sum(a) {ONLY}, 0)",
         "`coalesce(sum(…) filter (where …), 0)`"),
        ("sum(if(a > 5, 1, 0))", f"coalesce(sum(1) {ONLY}, 0)",
         "`coalesce(sum(…) filter (where …), 0)`"),
        ("avg(if(a > 5, a, 0))", f"avg(a) {ONLY}", None),
        ("count(if(a > 5, 1, 0))", f"count(1) {ONLY}", None),
        ("min(if(a > 5, a, 0))", f"min(a) {ONLY}", None),
        ("sum(if(a > 5, a, k))", f"sum(a) {ONLY}", None),
    ],
)  # fmt: skip
def test_the_form_that_is_named_gives_the_same_figure(shop, figure, instead, advice) -> None:
    said = found(shop, "form", int_a=f"select k, {figure} as x from STG group by k")
    said = [text for text in said if "(conditional_aggregate)" in text]
    assert [f" is {advice}" in text for text in said] == ([True] if advice else [])
    runs = figure.replace("iff(", "if(").replace("a > 5, a)", "a > 5, a, null)")
    one, other = (
        duckdb.sql(f"select k, {x} from {GROUPS} group by k order by k").fetchall()
        for x in (runs, instead)
    )
    assert (one == other) is bool(advice)


@pytest.mark.parametrize("sql", COMMITTED)
def test_the_committed_form_passes(shop, sql) -> None:
    assert not found(shop, "form", int_a=sql)


def test_an_order_that_misses_the_known_key_leaves_ties_however_long_it_is(shop) -> None:
    """int_orders holds one row for each order_id."""
    newest = NEWEST.replace("from t ", "from {{{{ ref('int_orders') }}}} ")
    (said,) = found(shop, "form", int_a=newest.format("ordered_on desc, status"))
    assert "(order_id)" in said
    assert not found(shop, "form", int_a=newest.format("order_id"))


OVER = "over (partition by status order by {})"


@pytest.mark.parametrize(
    "sql",
    [
        f"select status from STG qualify row_number() {OVER} = 1",
        f"select status from STG qualify row_number() {OVER} <= 3",
        f"select status, row_number() {OVER} as rn from STG qualify rn = 1",
        f"select status, row_number() {OVER} as rn from STG",
        "select status from STG window w as (partition by status order by {}) "
        "qualify 1 = row_number() over w",
        f"select first_value(amount) {OVER} as x from STG",
        f"select last_value(amount) {OVER} as x from STG",
        f"select nth_value(amount, 2) {OVER} as x from STG",
        f"select lag(amount) {OVER} as x from STG",
        f"select lead(amount) {OVER} as x from STG",
        f"select ntile(4) {OVER} as x from STG",
        "select sum(amount) over (partition by status order by {} rows unbounded preceding) as x "
        "from STG",
        "select order_id, status, updated_at from STG order by {}, status limit 5",
        "select list(amount order by {})[1] as x from STG group by status",
        "select array_agg(amount order by {}) as x from STG group by status",
        "select string_agg(order_id, ',' order by {}) as x from STG group by status",
    ],
)
def test_whatever_takes_a_row_by_its_place_needs_an_order_without_ties(shop, sql) -> None:
    """stg_orders holds one row for each order_id and updated_at."""
    (said,) = found(shop, "form", int_a=sql.replace("{}", "ordered_on"))
    assert "its order leaves ties" in said and "(order_id, updated_at)" in said
    assert not found(shop, "form", int_a=sql.replace("{}", "ordered_on, updated_at, order_id"))


@pytest.mark.parametrize(
    ("sql", "ties"),
    [
        # Rows that tie have the same value.
        ("select first_value(status) over (partition by amount order by status) as x from STG", 0),
        ("select amount, list(status order by status) as x from STG group by amount", 0),
        # The rows of a window over groups are the groups.
        ("select status, lag(sum(amount)) over (order by status) as x from STG group by status", 0),
        ("select status, lag(sum(amount)) over (order by count(*)) as x from STG "
         "group by status", 1),
        ("select status, sum(amount) as t from STG group by status order by t desc limit 3", 1),
        ("select status, sum(amount) as t from STG group by status order by t, status limit 3", 0),
        # A distinct query holds each of its rows once.
        ("with d as (select distinct status, amount from STG) select status from d "
         "qualify row_number() over (partition by status order by amount) = 1", 0),
        ("with d as (select distinct status, amount, ordered_on from STG) select status from d "
         "qualify row_number() over (partition by status order by amount) = 1", 1),
        ("select distinct status, amount from STG order by amount limit 3", 1),
        ("select distinct status, amount from STG order by amount, status limit 3", 0),
        # An order that holds a known key picks one row.
        ("select status, arg_max(amount, (updated_at, order_id)) as x from STG group by status", 0),
        ("select order_id, arg_max(amount, (updated_at, ordered_on)) as x from STG "
         "group by order_id", 0),
        ("select status, arg_max(amount, (updated_at, ordered_on)) as x from STG "
         "group by status", 1),
        ("select status, last(amount order by updated_at, order_id) as x from STG "
         "group by status", 0),
        ("select status, last(amount order by updated_at, amount) as x, count(*) as n from STG "
         "group by status", 0),
        ("select status, last(amount order by updated_at) as x from STG group by status", 1),
        ("select status, last(amount) as x from STG group by status", 1),
        ("select status, arg_max_null(amount, updated_at) as x from STG group by status", 1),
        ("select status, last(amount order by updated_at, order_id) as x, "
         "last(ordered_on order by updated_at, order_id) as y from STG group by status", 1),
        # Each skips the rows where its own value is empty, so two of them may take two rows.
        ("select status, arg_max(amount, (updated_at, order_id)) as x, "
         "arg_max(ordered_on, (updated_at, order_id)) as y from STG group by status", 1),
    ],
)  # fmt: skip
def test_what_settles_an_order(shop, sql, ties) -> None:
    assert len(found(shop, "form", int_a=sql)) == ties


@pytest.mark.parametrize(
    ("on", "ties"),
    [
        ("o.order_id = s.order_id and o.updated_at <= s.updated_at", False),
        ("o.status = s.status and o.updated_at <= s.updated_at", True),
    ],
)
def test_an_asof_join_takes_the_nearest_row_of_those_that_are_unique(shop, on, ties) -> None:
    sql = f"select s.order_id, o.amount from STG as s asof left join STG as o on {on}"
    assert bool(found(shop, "form", int_a=sql)) is ties


ONE_ROW = "select order_id from e qualify row_number() over (partition by order_id order by x) = 1"


@pytest.mark.parametrize(
    ("given", "ties"),
    [
        ("status as x", False),
        ("list_value(status) as x", False),
        ("(select max(x) from (select unnest([1, 2]) as x)) as x", False),
        ("unnest([status, 'x']) as x", True),
        ("unlist([1, 2]) + 1 as x", True),
        ("generate_subscripts([status], 1) as x", True),
        ("regexp_split_to_table(status, ' ') as x", True),
    ],
)
def test_a_list_taken_apart_in_a_select_leaves_no_key(shop, given, ties) -> None:
    """int_orders holds one row for each order_id, and each element of the list repeats it."""
    chosen = f"select order_id, {given} from {{{{ ref('int_orders') }}}}"
    assert bool(found(shop, "form", int_a=f"with e as ({chosen}) {ONE_ROW}")) is ties
    assert bool(found(shop, "form", int_a=f"{chosen} order by order_id limit 3")) is ties


def test_the_functions_that_give_several_rows_in_a_select_are_all_known() -> None:
    """A macro of DuckDB's own that takes a list apart, by its text, or by that of another."""
    asked = "select function_name, macro_definition from duckdb_functions() where "
    asked += "function_type = 'macro' and macro_definition is not null"
    macros = duckdb.sql(asked).fetchall()
    known = {"unnest", "unlist"}
    for _ in range(3):
        known |= {n for n, text in macros if any(f"{one}(" in text for one in known)}
    assert known == sqlties._MULTIPLIES


def test_an_order_in_a_contract_is_held_to_the_same(shop) -> None:
    def running(order: str) -> list[str]:
        shop.edit(
            "contracts/models/int_orders.odcs.yaml",
            lambda d: d["schema"][0]["properties"][-1].update(
                customProperties=[
                    {"property": "expression", "value": f"lag(status) over (order by {order})"}
                ]
            ),
        )
        shop.sync()
        return [f.text for f in Judge(shop.project).findings() if f.kind == "form"]

    with pytest.raises(
        ContractSqlRefused, match=r"int_orders.*order leaves ties.*\(order_id, updated"
    ):
        running("ordered_on")  # refused before there is a model to judge (sqlorder.py)
    assert not running("ordered_on, order_id, updated_at")


ORDERS = "{{ ref('int_orders') }} as o on"
LAST = "qualify row_number() over (partition by {} order by {}) = 1"


@pytest.mark.parametrize(
    ("join", "ties"),
    [
        (f"left join {ORDERS} o.order_id = s.order_id", False),
        (f"inner join {ORDERS} s.order_id = o.order_id and o.status = 'x'", False),
        (f"left join {ORDERS} o.status = s.status", True),
        (f"left join {ORDERS} o.order_id > s.order_id", True),
        # Which of the two has the second name is not said.
        (f"left join {ORDERS} o.order_id = status", True),
        ("left join {{ ref('int_unknown') }} as o on o.order_id = s.order_id", True),
    ],
)
def test_a_key_holds_through_a_join_that_adds_no_row(shop, join, ties) -> None:
    """stg_orders holds one row for each order_id and updated_at, and int_orders for order_id."""
    sql = f"select s.order_id from STG as s {join} {LAST.format('s.order_id', 's.updated_at desc')}"
    assert bool(_ties(shop, sql)) is ties


def _ties(shop, sql: str) -> list[str]:
    return [text for text in found(shop, "form", int_a=sql) if "its order" in text]


@pytest.mark.parametrize(
    ("kind", "per", "order", "said"),
    [
        ("left", "s.status", "s.updated_at desc, s.order_id", None),
        # The other side's column of that name is no key of these rows.
        ("left", "s.status", "o.updated_at desc, o.order_id", "leaves ties"),
        ("inner", "s.status", "o.updated_at desc, o.order_id", "leaves ties"),
        # Nor is one that is equal to the key, if it may be empty.
        ("inner", "s.status", "s.updated_at desc, o.id", None),
        ("left", "s.status", "s.updated_at desc, o.id", "leaves ties"),
        # A bare name says neither.
        ("left", "status", "updated_at desc, order_id", None),
        ("left", "order_id", "updated_at desc", "has one term"),
        ("left", "status", "s.amount desc, order_id", "leaves ties"),
    ],
)
def test_behind_a_join_a_column_counts_for_the_relation_it_is_of(
    shop, kind, per, order, said
) -> None:
    text = contract("int_ids", ["id VARCHAR*", "order_id VARCHAR", "updated_at TIMESTAMP"])
    shop.write("contracts/models/int_ids.odcs.yaml", text)
    join = f"{kind} join {{{{ ref('int_ids') }}}} as o on s.order_id = o.id"
    ties = _ties(shop, f"select s.status from STG as s {join} {LAST.format(per, order)}")
    assert (said in ties[0]) if said else not ties


@pytest.mark.parametrize(
    ("chosen", "ties"),
    [
        ("s.order_id, s.updated_at", False),
        ("s.*", False),
        ("*, o.status as other", False),
        ("o.order_id, s.updated_at", True),
        ("o.status as order_id, s.order_id, s.updated_at", True),
        ("o.*, s.order_id, s.updated_at", True),
        ("s.* exclude (order_id), o.order_id", True),
    ],
)
def test_a_query_over_a_join_gives_a_key_on_only_as_it_is(shop, chosen, ties) -> None:
    held = f"select {chosen} from STG as s left join {ORDERS} o.order_id = s.order_id"
    sql = f"with a as ({held}) select order_id from a {LAST.format('order_id', 'updated_at desc')}"
    assert bool(_ties(shop, sql)) is ties


def test_a_cast_that_may_fail_belongs_in_the_first_typed_layer(shop) -> None:
    shop.write("transform/models/staging/stg_more.sql", "select try_cast(a as date) as a from t")
    assert not [f for f in Judge(shop.project).findings() if f.what == "type"]


@pytest.mark.smoke
def test_each_form_is_checked_and_the_page_shows_the_table() -> None:
    names = [form.name for form in sqlforms.FORMS]
    assert set(sqlforms.CHECKS) <= set(names) and len(set(names)) == len(names)
    listed = gate._RULES.findall(gate.CONFIG.read_text())[0].split(",")
    for form in sqlforms.FORMS:
        assert form.rules or form.name in sqlforms.CHECKS
        assert set(form.rules) <= set(listed)
    page = (Path(__file__).parents[2] / "docs/sql.md").read_text()
    assert sqlforms.table() in page, "docs/sql.md: put in what covenant.sqlforms.table() writes"


# ----------------------------------------------------------- exceptions and the switch


def test_an_exception_names_the_model_and_one_that_excuses_nothing_fails(shop, capsys) -> None:
    write(shop, int_a="select a from STG where n > 5\n", int_b="select b from STG where n > 5\n")
    code, said = shown(shop, capsys)
    assert code == 1 and "FAIL repeated_rule: `n > 5` stands in int_a" in said
    excused(shop, {"kind": "repeated_rule", "model": "int_b", "what": "5 < N"})
    assert shown(shop, capsys)[0] == 0
    excused(
        shop,
        {"kind": "repeated_rule", "model": "int_b", "what": "n > 5"},
        {"kind": "stacked", "model": "int_b", "approved_by": "ana, 2026-05-30"},
        {"kind": "form", "model": "int_a", "what": "choice"},
        {"kind": "sqlfluff", "model": "int_a", "what": "LT01"},
        {"kind": "by_hand", "model": "int_gone", "what": "parsing"},
    )
    code, said = shown(shop, capsys)
    assert code == 1 and said.count("which breaks no such rule: take it out") == 4


def test_an_exception_lets_each_kind_through(shop, capsys) -> None:
    write(
        shop,
        int_a="with x as (select A from STG), y as (select a from x)\n"
        "select if(a, 1, 2) as b, split_part(a, '-', 1) as c from y\n",
    )
    assert shown(shop, capsys)[0] == 1
    excused(
        shop,
        {"kind": "stacked", "model": "int_a", "approved_by": "ana, 2026-05-30"},
        {"kind": "form", "model": "int_a", "what": "choice"},
        {"kind": "by_hand", "model": "int_a", "what": "parsing"},
    )  # fmt: skip
    assert shown(shop, capsys) == (0, "")


@pytest.mark.parametrize(
    "exception",
    [
        {"kind": "stacked", "model": "m", "reason": "short", "approved_by": "ana, today"},
        {
            "kind": "stacked",
            "model": "m",
            "reason": "long enough",
            "what": "x",
            "approved_by": "ana, today",
        },
        {"kind": "stacked", "model": "m", "reason": "long enough"},
        {
            "kind": "form",
            "model": "m",
            "reason": "long enough",
            "what": "choice",
            "approved_by": "ana, today",
        },
        {"kind": "form", "model": "m", "reason": "long enough"},
        {"kind": "by_hand", "model": "m", "reason": "long enough", "what": "quicker"},
        {"kind": "other", "model": "m", "reason": "long enough"},
    ],
)
def test_an_exception_needs_its_parts(exception) -> None:
    with pytest.raises(ValidationError):
        SqlRules(exceptions=[exception])


def test_a_warning_ends_and_only_by_hand_may_stay_one(shop, capsys) -> None:
    write(shop, int_a="select if(a, 1, 2) as b from STG\n")
    code, said = shown(shop, capsys)
    line = "sql:\n  levels: {form: {warn_until: 2026-07-01}}"
    assert code == 1 and line in said and "WARN by_hand" in said
    given = yaml.safe_load(said[said.index("sql:\n") :])
    shop.edit("covenant.yaml", lambda d: d.update(given))
    code, said = shown(shop, capsys, dt.date(2026, 7, 1))
    assert code == 0 and "WARN form" in said and "note: 1 of form are warnings" in said
    assert shown(shop, capsys, dt.date(2026, 7, 2))[0] == 1
    rules(shop, levels={"by_hand": "error"})
    assert "FAIL by_hand" in shown(shop, capsys)[1]
    with pytest.raises(ValidationError, match="warn_until"):
        SqlRules(levels={"form": "warn"})


def test_a_warning_that_has_nothing_left_to_warn_of_is_noted(shop, capsys) -> None:
    rules(shop, levels={"stacked": {"warn_until": TODAY}})
    assert "stacked finds nothing any more" in shown(shop, capsys)[1]


# -------------------------------------------------------- sqlfluff, and what cannot be read


def test_one_layout_is_asked_and_fix_writes_it(shop, capsys) -> None:
    before = (
        "SELECT a,\n       Sum(b)::DOUBLE total, c != 2 as d -- why\n"
        "from {{ ref('stg_orders') }} s\nJOIN t on s.a = t.a\ngroup by a, c\n"
    )
    write(shop, int_a=before)
    code, said = shown(shop, capsys)
    codes = set(re.findall(r"\(([A-Z]{2}\d\d)\)$", said, re.MULTILINE))
    assert code == 1 and {"LT02", "CP01", "CP03", "AL01", "AM05", "CV01", "CV11"} <= codes
    FIXES["sql"](shop.root)
    after = (shop.root / MODELS / "int_a.sql").read_text()
    assert "cast(sum(b) as double) as total, c <> 2 as d -- why" in after.replace("\n", " ")
    assert "inner join t on s.a = t.a" in after
    assert shown(shop, capsys)[0] == 0


def test_fix_leaves_what_would_read_otherwise(shop, monkeypatch, capsys) -> None:
    before = "select a, b  from {{ ref('stg_orders') }}\n"
    write(shop, int_a=before)

    class Other:
        templated_file = "one"

        def lint_string(self, *_, **__):
            return self

        def get_violations(self):
            return []

        def fix_string(self):
            return before.replace("a, b", "b, a"), True

    monkeypatch.setattr(gate, "_linter", lambda root, config, rules: (shop.project, Other()))
    monkeypatch.setattr(gate, "_each", lambda does, p, names: ((n, does(p.root, n)) for n in names))
    gate.fix(shop.root)
    assert (shop.root / MODELS / "int_a.sql").read_text() == before
    assert "int_a.sql is as it was" in capsys.readouterr().out


def test_no_model_sets_sqlfluff_itself(shop, capsys) -> None:
    write(shop, int_a="-- sqlfluff:rules:CP01\nselect a FROM STG -- noqa\n")
    code, said = shown(shop, capsys)
    assert code == 1 and "sets sqlfluff itself" in said and "(CP01)" in said


def test_more_of_sqlfluffs_rules_can_be_asked(shop, capsys) -> None:
    write(shop, int_a='select "name" from STG\n')
    assert shown(shop, capsys)[0] == 0
    rules(shop, more_rules=["RF06"])
    assert "(RF06)" in shown(shop, capsys)[1]


def test_a_file_that_cannot_be_read_is_named(shop, capsys) -> None:
    write(shop, int_a="select from where\n", int_b="{% if %}\n", macro_c="{% macro c( %}")
    code, said = shown(shop, capsys)
    named = re.findall(r"FAIL (\S+) cannot be read as SQL", said)
    assert code == 1
    assert {Path(name).stem for name in named} == {"int_a", "int_b", "macro_c"}


def test_an_expression_that_is_no_sql_is_named(shop, capsys) -> None:
    shop.edit(MART, lambda d: d["schema"][0]["properties"][-1].update(customProperties=[NO_SQL]))
    path = shop.root / MART
    line = 1 + path.read_text()[: path.read_text().index("sum(amount +")].count("\n")
    _, said = shown(shop, capsys)
    name = yaml.safe_load(path.read_text())["schema"][0]["properties"][-1]["name"]
    assert f"{MART}:{line} ({name}) is no SQL, and is not judged: see `covenant check`" in said


def test_a_macro_that_asks_the_database_is_noted(shop, capsys) -> None:
    write(
        shop,
        macro_c="{% macro c() %}{{ run_query('x').columns[0].values()[0] + 1 / 0 }}{% endmacro %}",
    )
    code, said = shown(shop, capsys)
    named = "macros c (transform/macros/macro_c.sql: ZeroDivisionError: division by zero)"
    assert code == 0 and f"only a build knows what they write: {named}" in said


NO_SQL = {"property": "expression", "value": "sum(amount +"}
HELD = """{% macro in_turn(text) %}
{% set ns = namespace(sql=text) %}
{% for c in ['a', 'b'] %}{% set ns.sql = "replace(" ~ ns.sql ~ ", '" ~ c ~ "', '')" %}{% endfor %}
{{ return(ns.sql) }}
{% endmacro %}
{% macro tidy(text) %}
trim({{ in_turn(text) }}, '-')
{% endmacro %}
{% macro words() %}{{ return(['x', 'y']) }}{% endmacro %}
{% macro all_known() %}{{ words() | join(' is not null and ') }} is not null{% endmacro %}
"""


def test_a_macro_goes_on_after_another_of_its_file_has_returned(shop) -> None:
    """dbt has each macro by itself, so that `return` ends the one it stands in and no other."""
    write(shop, macro_text=HELD)
    reader = Reader(shop.project.dbt_dir, shop.project.relative)
    said = {
        name: unmarked(read.sql.decode()).split()
        for name in reader.bodies
        for read in reader.macro(name)
    }
    assert "".join(said["tidy"]) == "selecttrim(macro__in_turn(text),'-')"
    assert " ".join(said["all_known"]) == "select x is not null and y is not null"
    assert " ".join(said["in_turn"]) == "select replace(replace(text, 'a', ''), 'b', '')"
    assert "words" not in said and not reader.unknown


def test_what_a_macro_says_behind_one_that_returned_is_judged(shop) -> None:
    rule = (
        "{% macro held() %}{{ words() | length }} + case when amount > 5 then 1 end{% endmacro %}"
    )
    write(shop, macro_text=HELD + rule)
    (said,) = found(
        shop, "repeated_rule", int_a="select 2 + case when amount > 5 then 1 end as b from STG\n"
    )
    assert "macro held" in said and "macro_text.sql:11" in said


def read_of_sides(shop) -> list[str]:
    (read,) = Reader(shop.project.dbt_dir, shop.project.relative).macro("sides")
    return unmarked(read.sql.decode()).split()


def test_a_list_of_a_macro_in_a_later_file_is_gone_through(shop) -> None:
    write(
        shop, macro_a="{% macro sides() %}{% for x in words() %}{{ x }} {% endfor %}{% endmacro %}"
    )
    write(shop, macro_text=HELD)
    assert read_of_sides(shop) == ["select", "x", "y"]


@pytest.mark.parametrize("file", ["dbt_project.yml", "vars.yml"])
def test_a_loop_over_a_list_of_the_project_is_read_whole(shop, file) -> None:
    write(
        shop,
        macro_a="{% macro sides() %}{% for x in var('words') %}{{ x }} {% endfor %}{% endmacro %}",
    )
    if file == "vars.yml":
        shop.write(f"transform/{file}", "vars: {words: [x, y]}\n")
    else:
        shop.edit(f"transform/{file}", lambda d: d.update(vars={"words": ["x", "y"]}))
    assert read_of_sides(shop) == ["select", "x", "y"]


def test_a_macro_that_calls_itself_is_read(shop, capsys) -> None:
    again = (
        "{% macro again(text, times=3) %}{% if times > 0 %}"
        "{{ again('trim(' ~ text ~ ')', times - 1) }}{% else %}{{ text }}{% endif %}{% endmacro %}"
    )
    write(shop, macro_again=again, int_a="select {{ again('a') }} as a from STG\n")
    judge = Judge(shop.project)
    assert not judge.unknown and "macro again" in {model.name for model in judge.sources.macros}
    endless = "{% macro again() %}{{ again() }}{{ again() }}{% endmacro %}"
    write(shop, macro_again=endless, int_a="select a from STG\n")
    assert "macros again (transform/macros/macro_again.sql: Rec" in shown(shop, capsys)[1]


def test_the_other_side_of_a_macros_if_is_judged(shop) -> None:
    rule = "case when amount > 5 then 1 end"
    sides = "{% macro side(x) %}{% if var('all') %}{{ x }} + 1{% else %}{{ x }} + RULE{% endif %}"
    write(shop, macro_side=(sides + "{% endmacro %}").replace("RULE", rule))
    (said,) = found(shop, "repeated_rule", int_a=f"select {rule} as b from STG\n")
    assert "macro side" in said


@pytest.mark.parametrize(
    ("macro", "lines"),
    [
        # A piece of SQL that no model calls.
        ("\nwhere a = 1\n  and b = 2\n", "2,3"),
        ("\n{% do run_query('delete from t') %}\n", "2"),
        ("{% call statement('x') %}\ndelete from t\n{% endcall %}", "2"),
        ("a{% endmacro %}\n-- a note\nselect 1\n{% macro c() %}b", "3"),
        ("\n{% set b %}\nselect 1\n{% endset %}\na\n", "3"),
        ("\n{% if x is string and x is mapping %}\nb\n{% endif %}a", "3"),
    ],
)
def test_a_macros_text_that_nothing_reads_is_named(shop, capsys, macro, lines) -> None:
    write(shop, macro_c=f"{{% macro one(x) %}}{macro}{{% endmacro %}}")
    code, said = shown(shop, capsys)
    assert code == 0 and f"of transform/macros/macro_c.sql nothing reads line {lines}:" in said


def test_a_models_text_that_nothing_reads_is_named(shop, capsys) -> None:
    write(shop, int_a="{% if false %}\nselect 2 as a\n{% endif %}select a from STG\n")
    assert f"of {MODELS}/int_a.sql nothing reads line 2:" in shown(shop, capsys)[1]


@pytest.mark.parametrize(
    "macro",
    [
        "\n{% if not execute %}{{ return('') }}{% endif %}\n{{ x }} + 1\n",
        "{# where a = 1 #}\n-- where a = 1\n/* and\n b = 1 */\n{{ x }}\n",
        "\n{% for each in x %}\n{{ each }} > 1\n{% if not loop.last %} and {% endif %}{% endfor %}",
        "{% do log('it is done') %}{{ return(none) }}",
    ],
)
def test_nothing_is_said_of_a_macro_that_is_read_whole(shop, capsys, macro) -> None:
    write(shop, macro_c=f"{{% macro one(x) %}}{macro}{{% endmacro %}}")
    assert shown(shop, capsys) == (0, "")


def test_macros_stand_where_the_dbt_project_says(shop) -> None:
    path = shop.project.dbt_dir / "dbt_project.yml"
    said = yaml.safe_load(path.read_text()) | {"macro-paths": ["macros", "more"]}
    path.write_text(yaml.safe_dump(said))
    shop.write("transform/more/one.sql", "{% macro one() %}1 + 1{% endmacro %}")
    assert "one" in Reader(shop.project.dbt_dir, shop.project.relative).bodies


def test_a_template_reaches_no_python(shop, tmp_path) -> None:
    """The gate reads templates, also those of a pull request. dbt renders them in a sandbox too."""
    left = tmp_path / "left"
    opened = f"cycler.__init__.__globals__.os.mkdir('{left}')"
    write(shop, int_a="select 1 as a -- {{ " + opened + " }}")
    Judge(shop.project).findings()
    assert not left.exists()


# ----------------------------------------------------------------- what covenant writes


def test_what_covenant_writes_passes(shop, capsys) -> None:
    assert main(["--root", str(shop.root), "lint", "sql"]) == 0
    assert capsys.readouterr().out == ""


def test_the_sql_of_a_history_a_view_and_a_join_passes_too(shop, capsys) -> None:
    fields = {"order_id": "string", "valid_from": "timestamp", "status": "string"}
    kinds = {"string": "VARCHAR", "timestamp": "TIMESTAMP", "array": "VARCHAR[]"}
    made = {"valid_to": "timestamp", "change": "string", "ending": "string"}
    made |= {"changed_columns": "array"}
    listed = [
        {"name": name, "logicalType": kind, "physicalType": kinds[kind], "description": "d"}
        | (
            {"items": {"logicalType": "string", "physicalType": "VARCHAR"}}
            if kind == "array"
            else {}
        )
        for name, kind in (fields | made).items()
    ]
    for place in (1, 2):
        listed[place - 1] |= {"required": True, "primaryKey": True, "primaryKeyPosition": place}
    document = yaml.safe_load((shop.root / "contracts/models/int_orders.odcs.yaml").read_text())
    document |= {"id": "int_order_history"}
    document["schema"] = [
        {"name": "int_order_history", "physicalType": "table", "description": "d"}
        | {"properties": listed}
    ]
    document["customProperties"] = [
        {"property": "layer", "value": "intermediate"},
        {"property": "source", "value": "orders"},
        {"property": "history", "value": {"from": "snapshots"}},
    ]
    shop.write("contracts/models/int_order_history.odcs.yaml", yaml.safe_dump(document))
    wrote = shop.sync()
    assert any("int_order_history.sql" in name for name in wrote)
    assert shown(shop, capsys) == (0, "")


def test_the_macros_of_an_incremental_table_pass_too(shop) -> None:
    judge = Judge(furnish(shop).project)
    by_others = [f.text for f in judge.findings() if f.kind != "by_hand"]
    assert not by_others and not judge.unread and not judge.unknown and not judge.unseen


def test_each_of_sqlfluffs_rules_is_taken_or_left_out_for_a_reason() -> None:
    """A release of sqlfluff with a new rule asks for a decision."""
    config = gate.CONFIG.read_text()
    rules_there = {rule.code for rule in Linter(dialect="duckdb").rule_tuples()}
    assert rules_there <= set(re.findall(r"\b[A-Z]{2}\d\d\b", config))


def test_names_keep_their_case_and_a_text_its_blanks() -> None:
    before = (
        "SELECT\n  CAST(src.\"A\" AS TIMESTAMPTZ) AS \"A\", 'It''S  AND\n  x', Day,\n"
        "  struct_pack(Name := 1), SUM(x) FILTER (WHERE y IS NOT NULL) -- WHY\n"
        "FROM {{ ref('X_Y') }} AS src\n"
    )
    assert laid_out(before) == (
        "select\n    cast(src.\"A\" as timestamptz) as \"A\", 'It''S  AND\n  x', Day,\n"
        "    struct_pack(Name := 1), sum(x) filter (where y is not null) -- WHY\n"
        "from {{ ref('X_Y') }} as src\n"
    )


def test_a_branch_that_neither_reading_reaches_is_laid_out_too(shop) -> None:
    """sqlfluff then turns the condition round in a copy of all that the template was given."""
    write(
        shop,
        int_a="{% set most = var('most') %}\nselect a\nfrom {{ ref('stg_orders') }}\n"
        "{% for each in most.items() %}{% if each and false %}\nWHERE a = {{ each }}\n{% endif %}"
        "{% endfor %}\n",
    )
    assert "CP01" in {code for _, code, _, _ in gate._lint(shop.root, "intermediate/int_a.sql")}


def test_a_word_is_itself_in_a_copy() -> None:
    state = _State()
    for word in (Word("most", state), _Item("most", state)):
        assert copy.copy(word) is word
        assert copy.deepcopy([word])[0].state is state


def test_a_file_that_sqlfluff_breaks_on_is_named_and_the_others_are_judged(shop, monkeypatch):
    def breaks(*_: object, **__: object) -> None:
        raise TypeError("not this one")

    write(shop, int_a="select a from {{ ref('stg_orders') }}")
    _, linter = gate._linter(shop.root, None)
    monkeypatch.setattr(linter, "lint_string", breaks)
    found = gate._lint(shop.root, "intermediate/int_a.sql")
    assert found == [("int_a", "TMP", 1, "TypeError: not this one")]


TERMS = """{% macro found_terms(texts, words, vocabularies) %}
select texts.review_id, words.term
from {{ texts }} as texts
inner join {{ ref(words) }} as words on contains(texts.body, words.term)
where words.vocabulary in (
    {% for each in vocabularies %}'{{ each }}'{{ ', ' if not loop.last }}{% endfor %}
)
{% endmacro %}
"""
IS_BIG = "{% macro is_big(x) %}{{ x }} > 100{% endmacro %}"


@pytest.mark.parametrize(
    "call",
    [
        """found_terms(ref('int_review_texts'), "taste_words", ["axis", "word"])""",
        "is_big(1)",
        "is_big(\n    1\n)",
    ],
)
def test_a_model_that_is_one_call_of_a_macro_is_judged_and_laid_out(shop, capsys, call) -> None:
    name, path = "intermediate/int_a.sql", shop.root / MODELS / "int_a.sql"
    write(shop, macro_terms=TERMS, macro_big=IS_BIG)
    write(shop, int_a=f"-- The terms that stand in each stored review.\n{{{{{call}}}}}\n")
    assert [code for _, code, _, _ in gate._lint(shop.root, name)] == ["JJ01"]
    FIXES["sql"](shop.root)
    laid = f"-- The terms that stand in each stored review.\n{{{{ {call} }}}}\n"
    assert path.read_text() == laid and not gate._lint(shop.root, name)
    assert "sqlfluff cannot read" not in shown(shop, capsys)[1]


def test_a_macro_that_returns_a_text_it_puts_together_is_read(shop, capsys) -> None:
    path = """{{ return("'" ~ var(dir) ~ '/' ~ file ~ "'") }}"""
    write(shop, macro_path=f"{{% macro lake_path(file, dir='data_dir') %}}{path}{{% endmacro %}}")
    write(shop, int_a="select a from read_json({{ lake_path('x.json') }})\n")
    assert "macro lake_path" not in shown(shop, capsys)[1]
    reader = Reader(shop.project.dbt_dir, shop.project.relative)
    (read,) = reader.macro("lake_path")
    assert str(read.place(0)).endswith("macro_path.sql:1")


def test_a_call_in_each_branch_is_judged_too(shop) -> None:
    write(shop, macro_big=IS_BIG)
    write(shop, int_a="{% if var('all') %}{{ is_big(2) }}{% else %}{{is_big(3)}}{% endif %}\n")
    said = {code for _, code, _, _ in gate._lint(shop.root, "intermediate/int_a.sql")}
    assert "JJ01" in said and not said & gate._UNREAD


def test_a_file_that_sqlfluff_passes_over_is_named_and_left_as_it_is(
    shop, monkeypatch, capsys
) -> None:
    """It says nothing of its own of a file whose rendering it finds at odds with itself."""
    from sqlfluff.core.errors import SQLFluffSkipFile
    from sqlfluff.core.templaters import JinjaTemplater

    def at_odds(*_: object, **__: object) -> None:
        raise SQLFluffSkipFile("the lengths differ")

    name, sql = "intermediate/int_a.sql", "SELECT a from {{ ref('stg_orders') }}\n"
    write(shop, int_a=sql)
    monkeypatch.setattr(JinjaTemplater, "process_with_variants", at_odds)
    assert gate._lint(shop.root, name) == [("int_a", "TMP", 1, "it was not rendered")]
    assert gate._fix(shop.root, name) and (shop.root / MODELS / "int_a.sql").read_text() == sql
    monkeypatch.setattr(
        gate, "_each", lambda does, project, names: [(n, does(project.root, n)) for n in names]
    )
    assert (
        "sqlfluff cannot read all of transform/models/intermediate/int_a.sql"
        in shown(shop, capsys)[1]
    )


def test_a_template_is_read_without_dbt(shop) -> None:
    sql = (
        "{{ config(materialized='table') }}\n{% set most = var('most') %}\n"
        "select a from {{ source('raw', 'orders') }}\n"
        "where {% for each in run_query('x') %}a = {{ each }} and {% endfor %}true\n"
        "{% if is_incremental() %}and b > (select max(b) from {{ this }}){% endif %}\n"
    )
    write(shop, int_a=sql)
    reader = Reader(shop.project.dbt_dir, shop.project.relative)
    assert len(reader.model(shop.root / MODELS / "int_a.sql")) == 2
    assert not reader.unread
