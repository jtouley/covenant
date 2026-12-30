"""A test that passed without having looked at anything is told from one that did: in the gate, in
the build's record, on the screen and in what is served."""

import json
import os
from pathlib import Path

import pytest
import yaml
from builds import HEADER, land, log, row, served, settings, singular
from conftest import Shop, columns
from plain_dbt import PROJECT, Plain

from covenant.build import looked, release, run
from covenant.build.looked import Asking, at_nothing
from covenant.build.run import BuildFailed, BuildHeld, build
from covenant.cli import main
from covenant.project import Config, Project
from covenant.status import lines

# What a macro of covenant's leaves in a test, as a text and a comment of somebody else's have it.
SAYS = '/* covenant_not_evaluated {"why": "of a text"} */'
HAS_PRICES = (
    "{{ covenant_judges_if('(select count(*) from ' ~ ref('prices') ~ ') > 1', 'no prices') }}"
)
# Each test, and how it ended without having looked, or None where it looked.
TESTS = {
    "plain": ("select 1 as x where false", "not_evaluated"),
    "a_null": ("select null as newest where false", "not_evaluated"),
    "compared_with_nothing": (
        "select * from {{ ref('prices') }} where day > cast(nullif('', '') as date)",
        "not_evaluated",
    ),
    "claims": (
        "with claims as (select null::integer as price where false) "
        "select p.* from claims c join {{ ref('prices') }} p using (price)",
        "not_evaluated",
    ),
    "claims_twice": (
        "with claims as materialized (select null::integer as price where false) "
        "select a.* from claims a join claims b using (price)",
        "not_evaluated",
    ),
    "none_left_to_ask": ("select * from {{ ref('prices') }} limit 0", "not_evaluated"),
    "says_so": ("{{ covenant_not_evaluated('no day */ of the \"build\"') }}", "not_evaluated"),
    "no_reference": (
        "{{ covenant_judges_if('(select count(*) from ' ~ ref('nobody') ~ ') > 0', 'no shops') }}"
        "select * from {{ ref('prices') }} p left join {{ ref('nobody') }} n using (price) "
        "where n.price is null and p.price < 0",
        "not_evaluated",
    ),
    "asks_wrongly": (
        "{{ covenant_judges_if('nothing_of_that_name()', 'no shops') }}"
        "select * from {{ ref('prices') }} where price < 0",
        "not_evaluated",
    ),
    "nothing_to_do_yet": (
        "{{ covenant_skips_if('not exists (from ' ~ ref('nobody') ~ ')', 'the first') }}"
        "{{ covenant_judges_if('exists (from ' ~ ref('nobody') ~ ')', 'no shops') }}"
        "select * from {{ ref('prices') }} where price < 0",
        "skipped_on_purpose",
    ),
    "something_to_do": (
        "{{ covenant_skips_if('not exists (from ' ~ ref('prices') ~ ')', 'the first') }}"
        "{{ covenant_judges_if('exists (from ' ~ ref('nobody') ~ ')', 'no shops') }}"
        "select * from {{ ref('prices') }} where price < 0",
        "not_evaluated",
    ),
    "may_not_skip": (
        "{{ covenant_skips_if('nothing_of_that_name()', 'the first') }}"
        "select * from {{ ref('prices') }} where price < 0",
        "not_evaluated",
    ),
    "over_an_empty_table": ("select * from {{ ref('nobody') }} where price < 0", "no_rows"),
    "through_one_that_dbt_writes_in": ("select * from {{ ref('through') }}", "no_rows"),
    # DuckDB knows that no price is under zero, and reads no row to say so.
    "known_from_the_statistics": ("select * from {{ ref('prices') }} where price < 0", None),
    "never_null": ("select * from {{ ref('prices') }} where price is null", None),
    "of_the_columns": (
        "select * from information_schema.columns where column_name = 'secret'",
        None,
    ),
    "never_null_by_its_view": ("select * from {{ ref('named') }} where name is null", None),
    "of_a_description": (
        "select * from (describe {{ ref('prices') }}) where column_type = 'BLOB'",
        None,
    ),
    "against_a_list": (
        "select * from (values (1), (2)) v(price) "
        "where not exists (select 1 from {{ ref('prices') }} p where p.price = v.price)",
        None,
    ),
    "one_table_is_empty": (
        "select * from {{ ref('prices') }} semi join {{ ref('nobody') }} using (price)",
        None,
    ),
    # A macro that the project made in DuckDB is not there where the query is planned.
    "by_a_macro_of_duckdb": (
        "select * from {{ ref('prices') }} where is_low(price) and false",
        "could_not_be_told",
    ),
    "has_what_it_needs": (
        HAS_PRICES + "select * from {{ ref('prices') }} where price < 0",
        None,
    ),
    "asks_a_view_of_a_file": (
        "{{ covenant_judges_if('exists (from ' ~ ref('in_a_file') ~ ')', 'no file') }}"
        "select * from {{ ref('prices') }} where price < 0",
        None,
    ),
    "asks_more_than_one_thing": (
        "{{ covenant_judges_if('true); select (true', 'one condition') }}"
        "select * from {{ ref('prices') }} where price < 0",
        "not_evaluated",
    ),
    # What a test says of itself stands in a comment that a macro of covenant's left there.
    "holds_such_a_text": (
        f"select * from {{{{ ref('prices') }}}} where day::varchar = '{SAYS}'",
        None,
    ),
    "says_it_beside_such_a_text": (
        HAS_PRICES + f"select * from {{{{ ref('prices') }}}} where day::varchar = '{SAYS}'",
        None,
    ),
    "reads_a_model_with_such_a_comment": (
        HAS_PRICES + "select * from {{ ref('commented') }} where price < 0",
        None,
    ),
}


@pytest.fixture(scope="module")
def ran(tmp_path_factory) -> Plain:
    macros = (Path(looked.__file__).parents[1] / "macros/not_evaluated.sql").read_text()
    models = {
        "prices": "select i as price, date '2026-01-01' as day from range(1, 4) t(i)",
        "nobody": "select 1 as price where false",
        "named": "{{ config(materialized='view') }} select 'x' as name from {{ ref('prices') }}",
        "through": "{{ config(materialized='ephemeral') }} select * from {{ ref('nobody') }}",
        "commented": "{{ config(materialized='ephemeral') }} "
        f"select {SAYS} * from {{{{ ref('prices') }}}}",
        "in_a_file": f"{{{{ config(materialized='view') }}}} select * from read_text('{__file__}')",
    }
    files = {f"models/{name}.sql": text for name, text in models.items()}
    files |= {f"tests/{name}.sql": sql for name, (sql, _) in TESTS.items()}
    low = 'on-run-start: ["create or replace macro is_low(p) as p < 0"]\n'
    files |= {"macros/looked.sql": macros, "dbt_project.yml": PROJECT + low}
    plain = Plain(tmp_path_factory.mktemp("plain"), files)
    ended = plain.build()
    assert {ended[name] for name in TESTS} == {"pass"}, plain.said  # dbt tells none apart
    return plain


@pytest.mark.parametrize("name", TESTS)
def test_a_test_that_read_nothing_is_told_from_one_that_found_nothing(ran, name) -> None:
    found = {f.test: f for f in at_nothing(ran.target, Asking(ran.warehouse)).values()}
    asked = TESTS[name][1]
    assert (found[name].outcome if name in found else None) == asked


def test_it_says_why(ran) -> None:
    found = {f.test: f.why for f in at_nothing(ran.target, Asking(ran.warehouse)).values()}
    assert found["says_so"] == 'no day */ of the "build"'
    assert found["no_reference"] == found["something_to_do"] == "no shops"
    assert found["nothing_to_do_yet"] == "the first"
    assert "could not be asked (CatalogException): no shops" in found["asks_wrongly"]
    assert "(ParserException): one condition" in found["asks_more_than_one_thing"]
    assert "can give no row" in found["plain"]
    asked = "its query could not be planned after the run (CatalogException)"
    assert found["by_a_macro_of_duckdb"] == asked
    assert found["over_an_empty_table"] == "no row stands in small.main.nobody"


def test_a_test_that_a_build_may_do_without_was_skipped_on_purpose(ran) -> None:
    asking = Asking(ran.warehouse, {"plain": "by hand", "over_an_empty_table": "by hand"})
    found = {f.test: f for f in at_nothing(ran.target, asking).values()}
    assert found["plain"].outcome == "skipped_on_purpose"
    assert found["plain"].why.startswith("by hand (its query can give no row")
    assert found["over_an_empty_table"].outcome == "no_rows"


def test_without_the_database_the_query_alone_still_tells(ran) -> None:
    found = {f.test: f.outcome for f in at_nothing(ran.target, Asking(None)).values()}
    assert found["plain"] == found["says_so"] == "not_evaluated"
    # Whether there are shops is not known, so nobody says that there were.
    assert found["has_what_it_needs"] == "not_evaluated"
    assert "claims" not in found and "over_an_empty_table" not in found
    assert "could_not_be_told" not in found.values()  # else it would be every test
    assert at_nothing(ran.root / "none", Asking(None)) == {}


# In a build ----------------------------------------------------------------------

# As the day of a build is asked for: the check has nothing to compare with when it is not given.
FRESH = """{% if var('today', '') %}
select max(ordered_on) as newest from {{ ref('stg_orders') }}
having max(ordered_on) < cast('{{ var("today", "") }}' as date) - 9999
{% else %}
{{ covenant_not_evaluated("no day of the build was given (today)") }}
{% endif %}"""
HOLLOW = "select 1 as skipped where false"


def given(shop: Shop, **variables) -> None:
    shop.edit("transform/dbt_project.yml", lambda d: d.update(vars=variables))


def test_a_check_that_was_not_evaluated_holds_the_build(landed, capsys) -> None:
    singular(landed, "orders_are_fresh", FRESH)
    singular(landed, "nobody_said", HOLLOW)
    assert "macros/covenant/not_evaluated.sql" in " ".join(landed.sync())
    with pytest.raises(BuildFailed) as refused:
        build(landed.project)
    said = str(refused.value)
    assert "2 rule(s) not evaluated (" in said
    assert "orders_are_fresh passed and was not evaluated: no day of the build was given" in said
    assert "nobody_said passed and was not evaluated: its query can give no row" in said
    assert "build.may_skip" in said and served(landed) is None
    record = json.loads(next(landed.project.lake().glob("builds/*/failure.json")).read_text())
    assert record["verdict"]["not_judged"]["nobody_said"]["outcome"] == "not_evaluated"
    # With the day, the one is a check like any other. The other says why it may be skipped.
    given(landed, today="2026-02-01")
    settings(landed, may_skip={"nobody_said": "nothing to say on this machine"})
    capsys.readouterr()
    assert main(["--root", str(landed.root), "build"]) == 0
    line = "nobody_said passed, and was skipped on purpose: nothing to say on this machine (its"
    assert line in capsys.readouterr().err
    made = run.read_manifest(landed.project.lake(), served(landed))
    assert made.not_judged == {
        "nobody_said": {
            "outcome": "skipped_on_purpose",
            "why": f"nothing to say on this machine ({looked.GIVES_NOTHING})",
            "severity": "error",
        }
    }
    (logged,) = release.read_records(landed.project.lake() / "builds" / release.RUNS)[-1:]
    assert logged["not_judged"] == {"nobody_said": "skipped_on_purpose"}
    assert any(line in told for told in lines(landed.project, made.built_at.date()))


def test_one_that_only_warns_is_told_and_holds_nothing(landed, capsys) -> None:
    singular(landed, "warns", "{{ config(severity='warn') }} " + HOLLOW)
    singular(landed, "cheap", "select * from {{ ref('int_none') }} where amount < 0")
    landed.write(
        "transform/models/intermediate/int_none.sql",
        "select * from {{ ref('stg_orders') }} where amount < 0",
    )
    made = build(landed.project)
    assert served(landed) == made.build_id
    outcomes = {name: (said["outcome"], said["severity"]) for name, said in made.not_judged.items()}
    assert outcomes == {"warns": ("not_evaluated", "warning"), "cheap": ("no_rows", "error")}
    err = capsys.readouterr().err
    assert "WARN warns passed, and was not evaluated" in err
    assert "\ncheap passed, and judged no row: no row stands in" in err


def test_one_that_could_not_be_asked_is_a_pass_that_says_so(landed, capsys) -> None:
    low = "create or replace macro is_low(p) as p < 0"
    landed.edit("transform/dbt_project.yml", lambda d: d["on-run-start"].append(low))
    singular(landed, "none_is_low", "select * from {{ ref('stg_orders') }} where is_low(amount)")
    settings(landed, servable_if=["none_is_low"])
    made = build(landed.project)
    assert served(landed) == made.build_id
    assert made.not_judged["none_is_low"]["outcome"] == "could_not_be_told"
    said = "none_is_low passed, and whether it looked at anything could not be told: its query"
    assert f"\n{said} could not be planned" in capsys.readouterr().err


def test_no_build_is_served_before_a_named_test_has_looked(landed) -> None:
    singular(landed, "warns", "{{ config(severity='warn') }} " + HOLLOW)
    settings(landed, servable_if=["warns"])
    with pytest.raises(BuildHeld, match=r"before these tests pass: warns \(not evaluated\)"):
        build(landed.project)
    settings(landed, may_skip={"warns": "nothing to say on this machine"})
    with pytest.raises(BuildHeld, match=r"warns \(skipped on purpose\)"):
        build(landed.project)
    assert served(landed) is None and log(landed)[-1]["action"] == "hold"


def test_only_a_test_of_the_projects_own_may_be_skipped(landed) -> None:
    rule = "odcs__fct_daily_sales__sales_are_positive"
    contract = "contracts/models/fct_daily_sales.odcs.yaml"
    query = "select count(*) from {object} where sales < 0"
    said = {"name": "sales_are_positive", "type": "sql", "query": query, "mustBe": 0}
    said |= {"description": "Every day sold something.", "dimension": "accuracy"}
    landed.edit(contract, lambda d: d["schema"][0].update(quality=[said])).sync()
    settings(landed, may_skip={"nothing_like_it": "a long reason", rule: "a long reason"})
    with pytest.raises(BuildFailed) as refused:
        build(landed.project)
    assert "may_skip names nothing_like_it, which is no test of the dbt project" in str(
        refused.value
    )
    assert f"may_skip names {rule}, which is a contract's rule" in str(refused.value)
    with pytest.raises(ValueError, match="may_skip"):
        settings(landed, may_skip={"x": "short"})
        Project.load(landed.root)
    assert Config(version=1, name="shop").build.may_skip == {}


def test_what_only_reports_says_so_too(landed) -> None:
    landed.write(
        "transform/models/intermediate/changes.sql",
        "{{ config(tags=['report']) }} select * from {{ ref('stg_orders') }}",
    )
    singular(landed, "of_changes", "select * from {{ ref('changes') }} limit 0")
    settings(landed, report_only="report")
    report = build(landed.project).report
    assert report["nodes"]["test.shop.of_changes"] == "not_evaluated"


# The rules of a contract ----------------------------------------------------------


def codes(d: dict) -> None:
    status = columns(d)["status"]
    del status["required"], status["enum"]
    status["quality"] = [
        {"name": "known", "metric": "invalidValues", "arguments": {"validValues": ["placed"]},
         "mustBe": 0, "description": "Known.", "dimension": "conformity", "severity": "warning"}
    ]  # fmt: skip


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_a_rule_that_found_no_value_was_not_evaluated(shop, tests_per) -> None:
    shop.edit("contracts/orders.odcs.yaml", codes)
    shop.edit("covenant.yaml", lambda d: d.update(tests_per=tests_per)).sync()
    land(shop, HEADER + row("1", status=""), "2026-01")
    with pytest.raises(BuildFailed) as refused:
        build(shop.project)
    said = str(refused.value)
    assert "orders.known: no row has a value in status, so nothing was judged" in said
    assert "1 rule(s) not evaluated (" in said and "could not run" not in said


def test_a_rule_says_nothing_of_itself_with_a_text(landed) -> None:
    """A test by hand may say what it lacks. A rule judges what its contract says."""
    rule = {"name": "no_such_day", "type": "sql", "mustBe": 0, "dimension": "accuracy"}
    rule |= {"description": "No day is called that."}
    rule |= {"query": f"select count(*) from {{object}} where ordered_on::varchar = '{SAYS}'"}
    contract = "contracts/models/fct_daily_sales.odcs.yaml"
    landed.edit(contract, lambda d: d["schema"][0].update(quality=[rule])).sync()
    made = build(landed.project)
    assert served(landed) == made.build_id and not made.not_judged


def test_a_rule_over_no_row_is_no_pass(shop) -> None:
    """The table is there, its source too, and it holds nothing. A rule that compares it with
    another table did look."""
    positive = {"name": "sales_are_positive", "metric": "nullValues", "mustBe": 0}
    positive |= {"description": "Every day sold something.", "dimension": "accuracy"}
    mart = "contracts/models/fct_daily_sales.odcs.yaml"
    shop.edit(mart, lambda d: columns(d)["sales"].update(quality=[positive])).sync()
    land(shop, HEADER + row("1", status="cancelled"), "2026-01")
    made = build(shop.project)
    of_mart = {r.rule: r.status for r in made.quality if r.contract == "fct_daily_sales"}
    assert made.outputs["tables"]["marts.fct_daily_sales"]["rows"] == 0
    assert of_mart == {"sales_are_positive": "no_data", "sales_match_orders": "pass"}
    assert {r.status for r in made.quality if r.contract == "orders"} == {"pass"}


# The gate of a project that runs dbt itself ---------------------------------------


def test_the_gate_asks_the_database_it_is_told_of(landed, capsys, monkeypatch) -> None:
    claims = "with c as (select 1 as amount where false) "
    claims += "select c.* from c join {{ ref('stg_orders') }} using (amount)"
    singular(landed, "claims", claims)
    settings(landed, may_skip={"claims": "a long enough reason"})
    folder = landed.project.lake() / "builds" / build(landed.project).build_id
    settings(landed, may_skip={})
    asked = ["--root", str(landed.root), "gate", "--target", str(folder / "dbt")]
    monkeypatch.delenv("COVENANT_WAREHOUSE", raising=False)
    assert main(asked) == 0
    assert main([*asked, "--warehouse", str(folder / "none")]) == 1
    capsys.readouterr()
    assert main([*asked, "--warehouse", str(folder / "warehouse.duckdb")]) == 1
    assert "HOLD 1 rule(s) not evaluated (claims)" in capsys.readouterr().err
    monkeypatch.setitem(os.environ, "COVENANT_WAREHOUSE", str(folder / "warehouse.duckdb"))
    assert main(asked) == 1
    assert yaml.safe_load((landed.root / "covenant.yaml").read_text())["build"]["may_skip"] == {}
