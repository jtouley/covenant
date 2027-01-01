"""A value of the project's own that a contract names, such as a tolerance or the day of a build."""

import datetime as dt
import re
from decimal import Decimal
from types import SimpleNamespace

import duckdb
import jinja2
import pytest
import yaml
from builds import ask, land
from conftest import Shop, custom
from incremental_shop import ANY, HISTORY, beside_a_plain_one, contract
from models import ROWS, built, run, table

from covenant import roads
from covenant.build import release
from covenant.build.run import BuildFailed, build
from covenant.contracts import ContractError
from covenant.generate import MACROS
from covenant.settings import asked_of_dbt, named

KINDS = {
    "as_of": {"type": "DATE"},
    "dear_from": {"type": "DECIMAL(9, 2)", "var": "limits.dear_from"},
    "usual": {"type": "VARCHAR"},
    "share": {"type": "DOUBLE"},
}


@pytest.fixture
def kept(cups) -> Shop:
    return cups.edit("covenant.yaml", lambda d: d.update(settings=KINDS))


def rows(shop, fields: dict, values: dict[str, str], **customs) -> list[tuple]:
    """The rows of the model as covenant generates it, with these values for its settings."""
    table(shop, "int_made", fields, **({"source": "int_cups"} | customs))
    sql = shop.generate()["models/intermediate/int_made.sql"]
    for name, value in values.items():
        first, _, rest = str(KINDS[name].get("var", name)).partition(".")
        asked = f'var("{first}")' + (f'["{rest}"]' if rest else "")
        kind = KINDS[name]["type"].replace(", ", ",")
        call = f'{{{{ covenant_setting({asked}, "{name}", "{kind}") }}}}'
        assert call in sql, sql
        sql = sql.replace(call, f"cast('{value}' as {kind})")
    return sorted(run(sql, ROWS), key=str)


def test_a_setting_stands_in_sql_and_wherever_a_value_does(kept) -> None:
    ranked = {"key": ["shop"], "order": [{"column": "grade", "ranking": ["$usual"]}, "cup"]}
    fields = {"shop": "VARCHAR!", "cup": "INTEGER"}
    assert rows(kept, fields, {"usual": "bad"}, latest=ranked) == [("a", 2), ("b", 4)]
    fields = {
        "cup": "INTEGER!",
        "is_dear": ("BOOLEAN", {"expression": "price >= $dear_from"}),
        "grade": ("VARCHAR", {"default": "$usual"}),
        "rank": ("VARCHAR", {"sourceField": "grade", "mapped": {"map": {"bad": "$usual"},
                 "otherwise": "other"}}),
    }  # fmt: skip
    given = {"dear_from": "3.00", "usual": "it''s", "as_of": "2026-01-02"}
    assert rows(kept, fields, given, filter="day <= $as_of") == [
        (1, False, "good", "other"),
        (2, True, "bad", "it's"),
        (4, True, "best", "other"),
    ]
    fields = {"shop": "VARCHAR!", "p": ("DOUBLE", {"measure": {"quantile": "price", "at":
              "$share"}})}  # fmt: skip
    assert rows(kept, fields, {"share": "0.25"}, grain=["shop"]) == [("a", 2.25), ("b", 5)]
    where = {"grade": "$usual", "price": "$dear_from"}
    fields = {"shop": "VARCHAR!", "n": ("BIGINT", {"measure": {"count": "rows", "where": where}})}
    given = {"usual": "bad", "dear_from": "3.00"}
    assert rows(kept, fields, given, grain=["shop"]) == [("a", 1), ("b", 0)]


def test_rows_are_not_told_by_a_setting_that_may_be_empty(kept) -> None:
    kept.edit("covenant.yaml", lambda d: d["settings"]["usual"].update(may_be_empty=True))
    count = {"count": "rows", "where": {"grade": "$usual"}}
    fields = {"shop": "VARCHAR!", "n": ("BIGINT", {"measure": count})}
    table(kept, "int_made", fields, source="int_cups", grain=["shop"])
    with pytest.raises(ContractError, match=r"\$usual may be empty by covenant.yaml, and then no"):
        kept.generate()


BY_PATH = {"is_dear": ("BOOLEAN", {"expression": "price >= $dear_from"})}


@pytest.mark.parametrize(
    ("fields", "customs"),
    [
        (BY_PATH, {}),
        (BY_PATH, {"keep": ["is_dear"]}),
        ({"loud": ("VARCHAR", {"expression": "louder(cast($dear_from as varchar))"})}, {}),
        ({"cost": ("DECIMAL(9, 2)", {"sourceField": "grade", "mapped": {
            "map": {"bad": "$dear_from"}}}),
          "said": ("VARCHAR", {"expression": "concat(cup, cost)"})}, {}),
        ({"price": "DECIMAL(9, 2)"}, {"source": [
            {"model": "int_cups", "filter": "price < $dear_from"},
            {"model": "int_cups", "filter": "price > $dear_from",
             "values": {"price": "$dear_from"}}]}),
    ],
)  # fmt: skip
def test_a_setting_inside_a_variable_stands_wherever_one_does(kept, fields, customs) -> None:
    if "loud" in fields:
        kept.write(
            "transform/macros/louder.sql", "{% macro louder(x) %}upper({{ x }}){% endmacro %}"
        )
        rule = {"arguments": ["VARCHAR"], "returns": "VARCHAR", "macro": "louder",
                "description": "a name, but louder"}  # fmt: skip
        kept.edit("covenant.yaml", lambda d: d.update(rules={"louder": rule}))
    table(kept, "int_made", {"cup": "INTEGER", **fields}, **({"source": "int_cups"} | customs))
    sql = kept.generate()["models/intermediate/int_made.sql"]
    assert 'covenant_setting(var("limits")["dear_from"], "dear_from", "DECIMAL(9,2)")' in sql


@pytest.mark.parametrize(
    "text",
    ["grade = '$usual off'", "regexp_matches(grade, 'foo$as_of|x$')", "cup > 0 /* $usual */"],
)
def test_what_only_looks_like_a_setting_inside_a_text_is_none(kept, text) -> None:
    assert asked_of_dbt(text, kept.project.config.settings) == text
    table(kept, "int_made", {"cup": "INTEGER!"}, source="int_cups", filter=text)
    assert "covenant_setting" not in kept.generate()["models/intermediate/int_made.sql"]


def test_a_value_is_a_setting_only_as_a_whole(kept) -> None:
    assert named("$usual") == "usual"
    assert [named(text) for text in ("$5 off", "foo$", "in $usual", "$", 5)] == [None] * 5
    fields = {"cup": "INTEGER!", "grade": ("VARCHAR", {"default": "$5 off"})}
    assert rows(kept, fields, {})[2] == (3, "$5 off")


@pytest.mark.parametrize(
    ("kind", "words", "said"),
    [
        ("BOOLEAN", {"expression": "price > $limit"}, r"\$limit is no setting of this project. D"),
        ("INTEGER", {"default": "$limit"}, r"covenant.yaml, as settings: {limit: {type: DATE}}"),
        ("INTEGER", {"default": "$share"}, r"\$share is a DOUBLE by covenant.yaml, and a INTEGER"),
    ],
)
def test_a_setting_that_is_not_declared_or_does_not_fit_is_refused(kept, kind, words, said) -> None:
    table(kept, "int_made", {"cup": (kind, words)}, source="int_cups")
    with pytest.raises(ContractError, match=said) as refused:
        kept.generate()
    assert "contracts/models/int_made.odcs.yaml" in str(refused.value)


def test_a_quality_rule_names_none(kept) -> None:
    rule = {"name": "r", "type": "sql", "query": "select count(*) from {object} where 1 > $share",
            "mustBe": 0}  # fmt: skip
    kept.edit("contracts/orders.odcs.yaml", lambda d: d["schema"][0].update(quality=[rule]))
    with pytest.raises(ValueError, match="orders.odcs.yaml.*names no setting: compare with it in"):
        kept.generate()


def test_the_filter_of_a_history_names_none(kept) -> None:
    given = [("source", "stg_orders"), ("history", {"from": "snapshots", "mayEnd": ANY})]
    text = contract("int_past", HISTORY, *given, ("filter", "ordered_on <= $as_of"))
    kept.write("contracts/models/int_past.odcs.yaml", text)
    said = r"int_past.odcs.yaml.*names no setting: put that condition in the filter of a model"
    with pytest.raises(ContractError, match=said):
        kept.generate()


@pytest.mark.parametrize(
    "kind",
    ["VARCHAR[][]", "JSON", "JSON[]", "STRUCT(a INTEGER)[]", "MAP(VARCHAR, INTEGER)", "NUMBERS"],
)
def test_a_setting_is_one_value_of_a_type_or_a_list_of_some(shop, kind) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(settings={"x": {"type": kind}}))
    with pytest.raises(ValueError, match="type"):
        _ = shop.project


def test_an_expression_with_a_setting_is_still_only_a_default(kept) -> None:
    asked = {"expression": "coalesce(grade, $usual)"}
    table(kept, "int_made", {"grade": ("VARCHAR", asked)}, source="int_cups")
    (found,) = roads.found(kept.tables)
    assert found.instead == {"default": "$usual"}
    # As a value this text would be a setting, so no word says it.
    asked = {"expression": "coalesce(grade, '$usual')"}
    table(kept, "int_made", {"grade": ("VARCHAR", asked)}, source="int_cups")
    assert roads.found(kept.tables) == []
    assert "$usual" in built(kept, "int_made")


def give(shop: Shop, file: str, given: dict) -> None:
    """Variables in one of the two files where dbt reads them."""
    if file == "vars.yml":
        shop.write(f"transform/{file}", yaml.safe_dump(given))
    else:
        shop.edit(f"transform/{file}", lambda d: d.update(given))


@pytest.mark.parametrize("file", ["dbt_project.yml", "vars.yml"])
def test_another_value_works_out_again_the_models_that_name_it_and_no_other(
    shop, capfd, file
) -> None:
    beside_a_plain_one(shop, "int_dear", "is_dear BOOLEAN", "amount >= $dear_from")
    shop.edit("covenant.yaml", lambda d: d.update(settings=KINDS))

    def built_with(**limits) -> dict[str, str | None]:
        given = {"vars": {"limits": limits}}
        give(shop, file, given)
        manifest = build(shop.project)
        return {name: said.get("why") for name, said in manifest.carried.items()}

    def dear() -> int:
        return ask(shop, "select count(*) from intermediate.int_dear where is_dear")[0][0]

    shop.sync()
    land(shop, shop.sample)
    built_with(dear_from=20)
    before = dear()
    assert built_with(dear_from=20, other=1) == {"int_plain": None, "int_dear": None}
    why = "the dbt variable limits.dear_from is another"
    assert built_with(dear_from=0, other=1) == {"int_plain": None, "int_dear": why}
    assert dear() > before
    said = {"needs one value": [{}, {"dear_from": [1]}], "would round": [{"dear_from": 1.005}]}
    for why, values in said.items():
        for value in values:
            capfd.readouterr()
            with pytest.raises(BuildFailed):
                built_with(**value)
            assert why in "".join(capfd.readouterr())


@pytest.mark.parametrize("file", ["dbt_project.yml", "vars.yml"])
def test_a_macro_that_only_a_variable_names_counts(shop, file) -> None:
    beside_a_plain_one(shop, "int_dear", "is_dear BOOLEAN", "amount >= 20")
    given = {"vars": {"least": "{{ least_value() }}"}}
    give(shop, file, given)

    def built_with(value: int) -> str:
        macro = f"{{% macro least_value() %}}{value}{{% endmacro %}}"
        shop.write("transform/macros/least.sql", macro)
        return str(build(shop.project).carried["int_dear"].get("why"))

    shop.sync()
    land(shop, shop.sample)
    built_with(1000000)
    assert "the macro least_value" in built_with(0)


def as_dbt_writes(kind: str, value: object) -> str:
    """What the macro makes of a value, or the refusal, as dbt gives it."""

    def refuse(said: str) -> None:
        raise ValueError(said)

    # An HTML file would be escaped. This is SQL from a string, in which a quote has to stay one.
    env = jinja2.Environment(
        autoescape=jinja2.select_autoescape(default_for_string=False, default=False)
    )
    env.globals |= {"execute": True, "exceptions": SimpleNamespace(raise_compiler_error=refuse)}
    env.globals |= {"value": value, "kind": kind, "modules": SimpleNamespace(re=re)}
    macro = (MACROS / "setting.sql").read_text()
    return env.from_string(macro + "{{ covenant_setting(value, 'x', kind) }}").render().strip()


WHOLE = [f"{sign}{size}" for sign in ("", "U") for size in ("TINYINT", "SMALLINT", "INTEGER",
         "BIGINT", "HUGEINT")]  # fmt: skip


@pytest.mark.parametrize(
    ("kind", "value", "said"),
    [
        *((kind, 1.5, f"the setting \\$x is 1.5, which {kind} would round") for kind in WHOLE),
        ("DATE", "2026-01-01 10:00:00", "DATE would cut off the time; give the day alone"),
        ("DATE", dt.datetime(2026, 1, 1, 10), "DATE would cut off the time"),
        ("DATE", "2026-01-01T10:00", "DATE would cut off the time"),
        # Each of these was cut short or moved without a word.
        ("TIMESTAMP_S", "2026-01-01 10:00:00.5", "TIMESTAMP_S"),
        ("TIMESTAMP_MS", "2026-01-01 10:00:00.0005", "TIMESTAMP_MS"),
        ("TIMESTAMP", "2026-01-01 10:00:00.0000005", "TIMESTAMP"),
        ("TIMESTAMP", "2026-01-01 10:00:00+05:00", "TIMESTAMP"),
        ("TIME", "10:00 PM", "TIME"),
        ("DOUBLE", 9007199254740993, "DOUBLE"),
        ("FLOAT", 0.1234567891, "FLOAT"),
        ("DOUBLE", "0.12345678901234567891", "DOUBLE"),
        ("DOUBLE", "1e-400", "DOUBLE"),
        ("DOUBLE", "nan", "DOUBLE"),
        ("FLOAT", "1e-50", "FLOAT"),
        ("FLOAT", 16777217, "FLOAT"),
        # dbt reads YAML of 2005, in which these are no texts.
        ("VARCHAR", False, "Put it in quotes"),
        ("VARCHAR", 1.1, "Put it in quotes"),
        ("DATE", "epoch", "no day as DATE takes one"),
        ("DATE", "26-01-02", "no day as DATE takes one"),
        ("TIMESTAMP WITH TIME ZONE", "2026-01-01 10:00:00.1234567Z", "TIMESTAMP WITH"),
        ("TIMESTAMP WITH TIME ZONE", "2026-01-01 10:00:00 BST", "TIMESTAMP WITH"),
        ("TIME WITH TIME ZONE", "10:00:00.1234567+02", "TIME WITH"),
    ],
)
def test_a_value_that_its_type_would_change_stops_the_build(kind, value, said) -> None:
    with pytest.raises(ValueError, match=said):
        as_dbt_writes(kind, value)


@pytest.mark.parametrize(
    ("kind", "value", "held"),
    [
        *((kind, 7, 7) for kind in WHOLE),
        ("UINTEGER", 2.0, 2),
        ("DATE", "2026-01-01", dt.date(2026, 1, 1)),
        ("DATE", dt.date(2026, 1, 1), dt.date(2026, 1, 1)),
        ("TIMESTAMP", "2026-01-01 10:00:00", dt.datetime(2026, 1, 1, 10)),
        ("DECIMAL(9,2)", 1.05, Decimal("1.05")),
        ("DOUBLE", 9007199254740992, 9007199254740992.0),
        ("DOUBLE", 0.1 + 0.2, 0.1 + 0.2),
        ("DOUBLE", -1e-300, -1e-300),
        ("DOUBLE", 0, 0.0),
        ("DOUBLE", 2**60, 2.0**60),
        ("VARCHAR", "no", "no"),
        ("VARCHAR", 2026, "2026"),
        (
            "TIME WITH TIME ZONE",
            "10:00:00+02",
            dt.time(10, tzinfo=dt.timezone(dt.timedelta(hours=2))),
        ),
        ("FLOAT", 16777216, 16777216.0),
        ("FLOAT", 0.5, 0.5),
    ],
)
def test_a_value_that_its_type_holds_is_that_value(kind, value, held) -> None:
    assert duckdb.sql(f"select {as_dbt_writes(kind, value)}").fetchall() == [(held,)]


LISTS = {
    "too_common": {"type": "VARCHAR[]", "var": "words.common"},
    "sizes": {"type": "INTEGER[]"},
}
LEFT = """{% macro left_over(words, others) %}
list_filter({{ words }}, lambda w: not list_contains({{ others }}, w))
{% endmacro %}"""


def test_a_list_is_a_setting_that_sql_a_rule_and_a_default_take(shop, capfd) -> None:
    left = {"arguments": ["VARCHAR[]", "VARCHAR[]"], "returns": "VARCHAR[]", "macro": "left_over",
            "description": "the words that say something"}  # fmt: skip
    shop.edit("covenant.yaml", lambda d: d.update(settings=LISTS, rules={"left_over": left}))
    shop.write("transform/macros/left_over.sql", LEFT)
    said = {
        "is_rare BOOLEAN": {"expression": "not list_contains($too_common, status)"},
        "words VARCHAR[]": {"expression": "left_over([status, 'it''s', 'new'], $too_common)"},
        "size BIGINT": {"expression": "list_max($sizes)"},
        "usual VARCHAR[]": {"default": "$too_common", "expression": "nullif([status], [status])"},
    }
    path = "contracts/models/int_words.odcs.yaml"
    shop.write(path, contract("int_words", ["order_id VARCHAR*", *said], ("source", "int_orders")))

    def says(document) -> None:
        columns = document["schema"][0]["properties"][1:]
        for column, words in zip(columns, said.values(), strict=True):
            for word, value in words.items():
                custom(column, word, value)

    shop.edit(path, says)
    assert any("setting_list.sql" in name for name in shop.sync())
    land(shop, shop.sample)

    def built_with(**values) -> None:
        shop.edit("transform/dbt_project.yml", lambda d: d.update(vars=values))
        build(shop.project)

    built_with(words={"common": ["it's", "placed"]}, sizes=[2, 3])
    found = ask(shop, "select distinct is_rare, words, size, usual from intermediate.int_words"
                " join intermediate.int_orders using (order_id) where status='placed'")  # fmt: skip
    assert found == [(False, ["new"], 3, ["it's", "placed"])]
    built_with(words={"common": []}, sizes=[])
    found = ask(shop, "select distinct is_rare, size, usual from intermediate.int_words")
    assert found == [(True, None, [])]
    for common, why in (("placed", "needs a list"), ([None], "needs one value")):
        capfd.readouterr()
        with pytest.raises(BuildFailed):
            built_with(words={"common": common}, sizes=[1])
        assert why in "".join(capfd.readouterr())


@pytest.mark.parametrize(
    ("kind", "wrong"),
    [
        ("DECIMAL(9, 2)", "none at all"),
        ("DECIMAL(4, 1)", "0.25"),
        ("DOUBLE", ""),
        ("DOUBLE", None),
        ("DOUBLE", [1, 2]),
        ("VARCHAR[]", "no list"),
    ],
)
def test_a_wrong_setting_stops_a_report_and_no_build_that_does_not_read_it(
    shop, capfd, kind, wrong
) -> None:
    """dbt reads the report's model in every step, also in the one that is judged. Where the model
    is no report, the same value stops the build before it is served."""
    one = {"build": {"report_only": "report"}, "settings": {"limit": {"type": kind}}}
    shop.edit("covenant.yaml", lambda d: d.update(one))
    asked = {"expression": "$limit"}
    fields = {"order_id": "VARCHAR!", "told": (kind, asked)}
    table(shop, "int_told", fields, source="int_orders", reportOnly="a person reads it")

    def given(d) -> None:
        d["vars"] = {"limit": wrong}
        layer = d["models"].setdefault(d["name"], {}).setdefault("intermediate", {})
        layer["int_told"] = {"+tags": ["report"]}

    shop.edit("transform/dbt_project.yml", given)
    shop.sync()
    land(shop, shop.sample)
    made = build(shop.project)
    assert made.report["status"] == "failed"
    assert "the setting $limit" in "".join(capfd.readouterr())
    table(shop, "int_told", fields, source="int_orders")
    shop.edit("transform/dbt_project.yml", lambda d: d["models"][d["name"]].pop("intermediate"))
    shop.sync()
    with pytest.raises(BuildFailed):
        build(shop.project)
    assert "the setting $limit" in "".join(capfd.readouterr())
    assert release.latest_id(shop.project.lake() / "builds") == made.build_id


def test_the_macro_of_lists_is_written_where_a_setting_is_one(kept) -> None:
    assert not [name for name in kept.generate() if "setting_list" in name]


def test_a_setting_that_only_some_builds_are_given_is_null_in_the_others(shop, capfd) -> None:
    run_of = {"type": "DATE", "var": "as_of_run", "may_be_empty": True}
    shop.edit("covenant.yaml", lambda d: d.update(settings={"run_of": run_of}))
    path = "contracts/models/int_runs.odcs.yaml"
    fields = ["order_id VARCHAR*", "run_of DATE"]
    shop.write(path, contract("int_runs", fields, ("source", "int_orders")))
    shop.edit(path, lambda d: custom(d["schema"][0]["properties"][1], "expression", "$run_of"))
    shop.sync()
    land(shop, shop.sample)
    for value, held in (("", None), (None, None), ("2026-02-03", dt.date(2026, 2, 3))):
        shop.edit("transform/dbt_project.yml", lambda d, v=value: d.update(vars={"as_of_run": v}))
        build(shop.project)
        assert ask(shop, "select distinct run_of from intermediate.int_runs") == [(held,)]
    shop.edit("covenant.yaml", lambda d: d["settings"]["run_of"].pop("may_be_empty")).sync()
    for nothing in (None, "", " "):
        shop.edit("transform/dbt_project.yml", lambda d, v=nothing: d.update(vars={"as_of_run": v}))
        capfd.readouterr()
        with pytest.raises(BuildFailed):
            build(shop.project)
        assert "needs one value" in "".join(capfd.readouterr())
