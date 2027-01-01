"""A rule that the project names once, as a macro of its dbt project, and that contracts call."""

import re

import jinja2
import pytest
from builds import ask, land
from incremental_shop import ANY, HISTORY, beside_a_plain_one, contract
from models import CUPS, ROWS, run, table

from covenant import roads
from covenant.build.run import build
from covenant.contracts import ContractError, load_tables
from covenant.sqlrules import Judge

MACROS = """
{#- A name in the form names are matched in. -#}
{% macro tidy(text) -%}
    trim(regexp_replace({{ in_steps("lower(" ~ text ~ ")", var("name_steps")) }}, '\\s+', ' ', 'g'))
{%- endmacro %}

{% macro in_steps(text, steps) -%}
    {%- set ns = namespace(sql=text) -%}
    {%- for pattern, replacement in steps -%}
        {%- set ns.sql = "replace(" ~ ns.sql ~ ", " ~ in_quotes(pattern) ~ ", " ~ in_quotes(replacement) ~ ")" -%}
    {%- endfor -%}
    {{ return(ns.sql) }}
{%- endmacro %}

{% macro in_quotes(text) %}'{{ text | replace("'", "''") }}'{% endmacro %}

{% macro is_ours(shop, grade) -%}
{{ shop }} = 'a' or {{ grade }} is null
{%- endmacro %}

{% macro in_words(a, b, between=' ') %}concat_ws('{{ between }}', {{ a }}, {{ b }}){% endmacro %}

{% macro without(items, word) %}list_filter({{ items }}, lambda note: note <> {{ word }}){% endmacro %}

{% macro numbered(items) %}list_transform({{ items }}, lambda note, place: note || place){% endmacro %}

{% macro clean(text) %}nullif(trim({{ text }}), ''){% endmacro %}

{% macro half(amount) %}cast({{ amount }} / 2 as decimal(9, 2)){% endmacro %}
"""  # noqa: E501
WHY = "invented for these tests"
RULES = {
    "tidy_name": {"arguments": ["VARCHAR"], "returns": "VARCHAR", "macro": "tidy",
                  "variables": ["name_steps"], "description": WHY},
    "is_ours": {"arguments": ["VARCHAR", "VARCHAR"], "returns": "BOOLEAN", "macro": "is_ours",
                "description": WHY},
    "in_words": {"arguments": ["VARCHAR", "VARCHAR"], "returns": "VARCHAR", "macro": "in_words",
             "description": WHY},
    "without": {"arguments": ["VARCHAR[]", "VARCHAR"], "returns": "VARCHAR[]", "macro": "without",
                "description": WHY},
    "numbered": {"arguments": ["VARCHAR[]"], "returns": "VARCHAR[]", "macro": "numbered",
                 "description": WHY},
    "clean": {"arguments": ["VARCHAR"], "returns": "VARCHAR", "macro": "clean",
              "description": WHY},
    "half": {"arguments": ["DECIMAL(18, 2)"], "returns": "DECIMAL(9, 2)", "macro": "half",
             "description": WHY},
}  # fmt: skip
STEPS = [["o", "0"], ["it's", "its"]]


@pytest.fixture
def named(cups):
    cups.write("transform/macros/text.sql", MACROS)
    settings = {"word": {"type": "VARCHAR"}}
    cups.edit("covenant.yaml", lambda d: d.update(sql_functions=["concat_ws"], settings=settings))
    return cups


def with_rules(shop, *names: str, **more) -> None:
    rules = {name: RULES[name] for name in names} | more
    shop.edit("covenant.yaml", lambda d: d.update(rules=rules))


def written(shop, sql: str, values: dict) -> str:
    """The SQL as dbt writes it out, with the project's macros."""

    def returned(value: str) -> str:
        return value

    macros = [p.read_text() for p in (shop.root / "transform/macros").glob("*.sql")]
    env = jinja2.Environment(extensions=["jinja2.ext.do"])  # noqa: S701  # it writes SQL
    env.globals |= {"var": values.get, "ref": str, "return": returned}
    env.globals["covenant_setting"] = lambda value, _, kind: f"cast('{value}' as {kind})"
    return env.from_string("".join([*macros, sql])).render()


def rows(shop, fields: dict, values: dict | None = None, **customs) -> list[tuple]:
    with_rules(shop, *(name for name in RULES if name + "(" in repr([fields, customs])))
    table(shop, "int_made", fields, **({"source": "int_cups"} | customs))
    sql = shop.generate()["models/intermediate/int_made.sql"]
    given = {"name_steps": STEPS, "word": "sour"} | (values or {})
    return sorted(run(written(shop, sql, given), ROWS), key=str)


def by_hand(sql: str) -> list[tuple]:
    return sorted(run(sql, ROWS), key=str)


def refused(shop, said: str, fields: dict, **customs) -> str:
    table(shop, "int_made", fields, **({"source": "int_cups"} | customs))
    with pytest.raises(ValueError, match=said) as found:
        shop.generate()
    return str(found.value)


ONE = {"cup": "INTEGER!"}


def test_a_contract_calls_a_rule_and_dbt_writes_its_text(named) -> None:
    fields = {
        **ONE,
        "tidy": ("VARCHAR", {"expression": "tidy_name(grade)"}),
        "word": ("VARCHAR", {"expression": "upper(tidy_name(in_words(grade, shop || '  O')))"}),
        "is_other": ("BOOLEAN", {"expression": "not is_ours(shop, grade) and cup > 1"}),
    }
    found = rows(named, fields, filter="cup < 9 and is_ours(shop, 'x') or is_big")
    assert found == by_hand("""
        select cup, trim(replace(lower(grade), 'o', '0')),
            upper(regexp_replace(replace(lower(concat_ws(' ', grade, shop || ' O')), 'o', '0'),
                '^ | $', '', 'g')),
            not (shop = 'a' or grade is null) and cup > 1
        from int_cups where (cup < 9 and shop = 'a') or is_big""")
    assert found[0][:2] == (1, "g00d") and found[2][1] is None
    sql = named.generate()["models/intermediate/int_made.sql"]
    assert '({{ tidy("grade") }})' in sql
    assert """upper({{ tidy("(" ~ in_words("grade", "(shop || '  O')") ~ ")") }})""" in sql
    assert """(not ({{ is_ours("shop", "grade") }}) and cup > 1)""" in sql


def test_it_stands_in_every_place_that_takes_sql(named) -> None:
    kept = {**ONE, "ours": ("BOOLEAN", {"expression": "is_ours(shop, grade)"})}
    assert rows(named, kept, keep=["not ours"]) == [(4, False)]
    fields = {"shop": "VARCHAR!", "least": ("VARCHAR", {"expression": "min(tidy_name(grade))"}),
              "half": ("DECIMAL(9, 2)", {"expression": "half(sum(price))"})}  # fmt: skip
    asked = "select shop, min(replace(grade, 'o', '0')), sum(price) / 2 from int_cups group by shop"
    # A sum is a DECIMAL(38, 2), so its type is said again.
    with_rules(named, "half", "tidy_name")
    refused(named, r"half takes a DECIMAL\(18,2\), and sum\(price\) is DECIMAL\(38,2\)", fields,
            grain=["shop"])  # fmt: skip
    fields["half"] = ("DECIMAL(9, 2)", {"expression": "half(cast(sum(price) as decimal(18, 2)))"})
    assert rows(named, fields, grain=["shop"]) == by_hand(asked)
    both = [
        {"model": "int_cups", "filter": "is_ours(shop, grade)",
         "values": {"word": {"expression": "tidy_name(grade)"}}},
        {"model": "int_cups", "values": {"word": "x"}, "filter": "not is_ours(shop, grade)"},
    ]  # fmt: skip
    found = rows(named, {**ONE, "word": "VARCHAR"}, source=both)
    assert found == [(1, "g00d"), (2, "bad"), (3, None), (4, "x")]
    fields = {**ONE, "place": "INTEGER!", "note": "VARCHAR",
              "word": ("VARCHAR", {"expression": "tidy_name(note)"})}  # fmt: skip
    spread = {"of": "notes", "element": "note", "position": "place"}
    assert (1, 1, "sour", "s0ur") in rows(named, fields, elements=spread)
    latest = {"key": ["shop"], "order": ["cup desc"]}
    fields = {"shop": "VARCHAR!", "word": ("VARCHAR", {"expression": "tidy_name(grade)"})}
    assert rows(named, fields, latest=latest) == [("a", None), ("b", "best")]


def test_a_rule_may_hold_an_empty_text(named) -> None:
    fields = {**ONE, "word": ("VARCHAR", {"expression": "clean(grade)"})}
    asked = "select cup, nullif(trim(grade), '') from int_cups order by cup"
    assert rows(named, fields) == by_hand(asked)


def test_a_choice_for_each_value_of_a_variable(named) -> None:
    """With none of them it is `case end`, which stops the build and gives no wrong answer."""
    macro = """{% macro word_in(text) %}case
        {% for word, words in var("words").items() %}
        when {{ text }} in ({% for one in words -%}
        {{ in_quotes(one) }}{% if not loop.last %}, {% endif %}{% endfor %})
        then {{ in_quotes(word) }}
        {% endfor %}end{% endmacro %}"""
    named.write("transform/macros/own.sql", macro)
    rule = {**RULES["tidy_name"], "macro": "word_in", "variables": ["words"]}
    with_rules(named, word_in=rule)
    fields = {**ONE, "word": ("VARCHAR", {"expression": "word_in(grade)"})}
    table(named, "int_made", fields, source="int_cups")
    sql = named.generate()["models/intermediate/int_made.sql"]
    given = {"words": {"it's": ["good", "best"], "no": ["bad"]}}
    assert sorted(run(written(named, sql, given), ROWS)) == [
        (1, "it's"), (2, "no"), (3, None), (4, "it's")]  # fmt: skip


def test_a_macro_that_changed_is_read_again_though_no_contract_did(named) -> None:
    with_rules(named, "clean")
    table(named, "int_more", CUPS)
    fields = {"cup": "INTEGER!", "other": ("INTEGER!", {"from": "more.cup"}),
              "made": ("VARCHAR", {"expression": "clean(src.grade)"})}  # fmt: skip
    pairs = {"more": {"model": "int_more", "on": {"shop": "shop"}}}
    table(named, "int_made", fields, source="int_cups", pairs=pairs)
    project = named.project
    assert load_tables(project)  # which has read its macros by now
    assert named.tables
    numbered = "{% macro clean(text) %}max({{ text }}) over (){% endmacro %}"
    named.write("transform/macros/text.sql", numbered)
    with pytest.raises(ContractError, match="made looks along the rows"):
        _ = named.tables
    # A project reads its macros once, and what it gets by them is not taken for what they say now.
    table(named, "int_other", {"cup": "INTEGER!"})
    assert "int_other" in load_tables(project)
    with pytest.raises(ContractError, match="made looks along the rows"):
        _ = named.tables


def test_a_setting_and_any_text_reach_the_macro_as_they_are(named) -> None:
    odd = """in_words(shop || '}} "x" \\d %}', $word)"""
    fields = {**ONE, "kept": ("VARCHAR[]", {"expression": "without(src.notes, $word)"}),
              "odd": ("VARCHAR", {"expression": odd})}  # fmt: skip
    assert rows(named, fields) == by_hand("""
        select cup, list_filter(notes, lambda n: n <> 'sour'),
            concat_ws(' ', shop || '}} "x" \\d %}', 'sour') from int_cups""")


def test_a_rule_runs_on_each_value_of_a_list(named) -> None:
    with_rules(named, "tidy_name")
    asked = "list_transform(notes, lambda n: tidy_name({}))"
    fields = {**ONE, "all": ("VARCHAR[]", {"expression": asked.format("n")})}
    refused(named, r"type of n can't be told there; write cast\(n as VARCHAR\)", fields)
    fields["all"] = ("VARCHAR[]", {"expression": asked.format("cast(n as varchar)")})
    assert rows(named, fields)[0] == (1, ["s0ur", "sweet"])


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        ("tidy_name(cup)", "tidy_name takes a VARCHAR, and cup is INTEGER"),
        ("tidy_name(grade, shop)", "tidy_name takes VARCHAR, and is given 2 values"),
        ("tidy_name()", "tidy_name takes VARCHAR, and is given 0 values"),
        ("tidy_name(distinct grade)", r"called as tidy_name\(<value>\), and nothing more"),
        ("grade.tidy_name()", r"called as tidy_name\(<value>\), and nothing more"),
        ("tidy_name(nothing)", "nothing"),
        ("tidy(grade)", "tidy is not on the list.*a macro of the project under rules"),
        ("tidy_name(random()::varchar)", "random"),
    ],
)
def test_what_a_rule_is_given_has_to_fit(named, asked, said) -> None:
    with_rules(named, "tidy_name")
    told = refused(named, said, {**ONE, "word": ("VARCHAR", {"expression": asked})})
    assert "contracts/models/int_made.odcs.yaml" in told


def test_a_column_named_as_a_value_of_the_macros_own_is_refused(named) -> None:
    with_rules(named, "without")
    table(named, "int_cups", {"cup": "INTEGER!", "note": "VARCHAR", "notes": "VARCHAR[]"})
    asked = {"expression": "without(notes, note)"}
    refused(named, r"calls a value of its own note.*write src.note",
            {**ONE, "kept": ("VARCHAR[]", asked)})  # fmt: skip
    fields = {**ONE, "kept": ("VARCHAR[]", {"expression": "without(notes, src.note)"})}
    table(named, "int_made", fields, source="int_cups")
    given = {"int_cups": "(1, 'a', ['a', 'b'])) t(cup, note, notes)"}
    sql = named.generate()["models/intermediate/int_made.sql"]
    assert run(written(named, sql, {}), given) == [(1, ["b"])]


def test_a_macro_may_count_the_values_of_a_list(named) -> None:
    """DuckDB's parse gives the two names of a lambda as a call of `row`, which it is not."""
    with_rules(named, "numbered")
    fields = {**ONE, "kept": ("VARCHAR[]", {"expression": "numbered(src.notes)"})}
    assert rows(named, fields)[0] == (1, ["sour1", "sweet2"])


BODY = "lower({{ text }})"


@pytest.mark.parametrize(
    ("body", "said"),
    [
        ("(select max(x) from {{ ref('int_cups') }})", "it reads the table int_cups"),
        ("(select {{ text }})", "it holds a query"),
        ("lag({{ text }}) over (order by {{ text }})", "it holds a window"),
        ("lower({{ text }}) || now()", r"arguments alone \(now is not on the list"),
        ("lower({{ text }}) || current_date", "current_date can differ between two builds"),
        ("lower({{ text }}) || random()", "random is not on the list"),
        ("(select content from read_text({{ text }}))", "it holds a query"),
        ("getenv({{ text }})", "getenv is not on the list"),
        ("lower({{ text }}) || grade", 'arguments alone .*"grade" not found'),
        ("lower({{ text }}), 1", "alone .it is not one expression"),
        ("lower({{ text }}) -- so it is", "its text is not one expression"),
        ("lower('{{ text }}')", "it puts an argument inside a text"),
        ("{{ text }}", "it computes nothing"),
        ("length({{ text }})", "it gives a BIGINT; write returns: BIGINT, or cast it there"),
        ("lower({{ text }}) || '{{ var('steps') }}'",
         r"asks for the dbt variable steps. Declare it, as variables: \[steps\]"),
        ("lower({{ text }}) || '{{ var('name_steps') }}'", "variable name_steps holds becomes SQL"),
        ("lower({{ text }}) || {{ var('name_steps') }}", "variable name_steps holds becomes SQL"),
        ("regexp_matches({{ text }}, '^ {{ var('name_steps') }} $')",
         "variable name_steps holds becomes SQL"),
        ("case when {{ text }} = 'a {{ var('name_steps') }}' then 'b' end",
         r"becomes SQL. Put it in quotes, .*, '\{\{ var\('name_steps'\) \| replace"),
        ("case when {{ text }} = '{{ var('name_steps') | replace(\"'\", \"''\") }}' then 'b' of",
         "its text is not one expression"),
        ("lower({{ text }}) || {{ var('name_steps') | replace(\"'\", '') | replace(' ', '_') }}",
         "holds becomes SQL"),
        ("lower({{ text }}) || '{{ env_var('HOME') }}'", "the environment variable HOME"),
        ("lower({{ text }}) || '{{ run_query('select 1') }}'", "can't be written out without dbt"),
        ("lower({{ text }}{{ missing }})", "can't be written out without dbt"),
    ],
)  # fmt: skip
def test_a_rule_only_computes_from_its_arguments(named, body, said) -> None:
    named.write("transform/macros/own.sql", f"{{% macro own(text) %}}{body}{{% endmacro %}}")
    given = {**RULES["tidy_name"], "macro": "own"}
    with_rules(named, own_rule=given)
    told = refused(named, said, {**ONE, "word": ("VARCHAR", {"expression": "own_rule(grade)"})})
    assert told.startswith("covenant.yaml, rules: own_rule (macro own in transform/macros/own.sql")


def test_a_rule_rounds_with_the_macro_that_does_it_alike_on_every_version(named) -> None:
    body = "round({{ price }} * 0.335, 2)"
    rule = {"arguments": ["DOUBLE"], "returns": "DOUBLE", "macro": "share", "description": WHY}
    fields = {**ONE, "third": ("DOUBLE", {"expression": "third(cast(price as double))"})}

    def says(body: str) -> None:
        named.write(
            "transform/macros/share.sql", f"{{% macro share(price) %}}{body}{{% endmacro %}}"
        )
        with_rules(named, third=rule)

    says(body)
    told = refused(
        named, r"rounds a DOUBLE.*covenant_round\('<value>', 2\) }} in the macro", fields
    )
    assert "third (macro share in transform/macros/share.sql)" in told
    says("{{ covenant_round(price ~ ' * 0.335', 2) }}")
    sql = named.generate()["models/intermediate/int_made.sql"]
    macro = named.generate()["macros/covenant/round.sql"]
    found = by_hand(written(named, macro + sql, {}))
    assert found == [(1, 0.67), (2, 1.01), (3, None), (4, 1.68)]


@pytest.mark.parametrize(
    ("name", "more", "said"),
    [
        ("lower", {}, "DuckDB has a function or a word of that name"),
        ("coalesce", {}, "DuckDB has a function or a word of that name"),
        ("concat_ws", {}, "DuckDB has a function or a word of that name"),
        ("own", {"macro": "nowhere"}, "no macro nowhere stands under the dbt project's macros"),
        ("own", {"arguments": ["VARCHAR", "VARCHAR"]}, "the macro takes text, and arguments list"),
        ("own", {}, "no contract calls it; take it out"),
    ],
)
def test_a_name_that_is_taken_and_a_rule_that_nobody_calls(named, name, more, said) -> None:
    with_rules(named, **{name: {**RULES["tidy_name"], **more}})
    refused(named, f"covenant.yaml, rules: {name}.*{said}", ONE)


@pytest.mark.parametrize("more", [{"returns": "TEXTS"}, {"arguments": []}, {"variable": "x"}])
def test_a_rule_has_types_that_there_are(named, more) -> None:
    with_rules(named, own={**RULES["tidy_name"], **more})
    with pytest.raises(ValueError, match="rules"):
        _ = named.project


def test_a_quality_rule_and_a_history_call_none(named) -> None:
    with_rules(named, "tidy_name")
    fields = {**ONE, "word": ("VARCHAR", {"expression": "tidy_name(grade)"})}
    table(named, "int_used", fields, source="int_cups")
    given = [("source", "stg_orders"), ("history", {"from": "snapshots", "mayEnd": ANY})]
    text = contract("int_past", HISTORY, *given, ("filter", "tidy_name(order_id) = 'x'"))
    named.write("contracts/models/int_past.odcs.yaml", text)
    refused(named, "int_past.odcs.yaml.*the filter of a history calls no rule, as tidy_name", ONE)
    (named.root / "contracts/models/int_past.odcs.yaml").unlink()
    rule = {"name": "r", "type": "sql", "mustBe": 0,
            "query": "select count(*) from {object} where tidy_name(order_id) = 'x'"}  # fmt: skip
    named.edit("contracts/orders.odcs.yaml", lambda d: d["schema"][0].update(quality=[rule]))
    refused(named, "orders.odcs.yaml.*a quality rule calls no rule of covenant.yaml, as tidy", ONE)


def of_a_group(shop, macro: str, returns: str, expression: str) -> dict:
    shop.write("transform/macros/own.sql", f"{{% macro own(a, b) %}}{macro}{{% endmacro %}}")
    asked = {"arguments": ["VARCHAR", "INTEGER"], "returns": returns, "macro": "own",
             "description": WHY}  # fmt: skip
    with_rules(shop, own_rule=asked)
    fields = {"shop": "VARCHAR!", "x": (returns, {"expression": expression})}
    table(shop, "int_made", fields, source="int_cups", grain=["shop"], filter="shop is not null")
    return shop.generate()


def test_a_rule_leaves_no_ties_where_a_contract_calls_it(named) -> None:
    """Its text is judged there, for only there is it known which rows it reads."""
    joined = "string_agg({{ a }}, ', ' order by {{ b }})"
    of_a_group(named, joined, "VARCHAR", "own_rule(grade, cup)")
    with pytest.raises(ValueError, match="int_made.x: .*string_agg: its order leaves ties"):
        of_a_group(named, joined, "VARCHAR", "own_rule(grade, cast(length(grade) as integer))")


def test_the_text_of_a_rule_in_an_expression_is_its_name(named) -> None:
    with_rules(named, "is_ours", "tidy_name")
    fields = {
        **ONE,
        "one": ("BOOLEAN", {"expression": "shop = 'a' OR coalesce(grade, 'x') IS NULL"}),
        "two": ("BOOLEAN", {"expression": "shop = 'b' or grade is null"}),
        "three": ("BOOLEAN", {"expression": "is_ours(shop, tidy_name(grade))"}),
    }
    table(named, "int_made", fields, source="int_cups")
    (found,) = roads.found(named.tables)
    assert found.column.name == "one"
    assert found.instead == {"expression": "is_ours(shop, coalesce(grade, 'x'))"}
    assert "is what the rule is_ours of covenant.yaml says" in str(found)
    roads.fix(named.root)
    assert roads.found(named.tables) == []
    sql = named.generate()["models/intermediate/int_made.sql"]
    assert """({{ is_ours("shop", "coalesce(grade, 'x')") }})""" in sql


def test_a_rule_that_would_not_take_the_value_is_not_put(named) -> None:
    """An average is a DOUBLE, and generate would refuse half(avg(price))."""
    with_rules(named, "half")
    told = {"x": "max(price)", "y": "avg(price)"}
    fields = {name: ("DECIMAL(9, 2)", {"expression": f"cast({of} / 2 as decimal(9, 2))"})
              for name, of in told.items()}  # fmt: skip
    fields["z"] = ("DECIMAL(9, 2)", {"expression": "half(min(price))"})
    group = {"grain": ["shop"], "filter": "shop is not null"}
    table(named, "int_made", {"shop": "VARCHAR!", **fields}, source="int_cups", **group)
    assert [road.instead for road in roads.found(named.tables)] == [
        {"expression": "half(max(price))"}
    ]
    roads.fix(named.root)
    named.generate()


def test_the_gate_finds_the_text_of_a_rule_by_hand(named) -> None:
    with_rules(named, "in_words", "is_ours")
    fields = {**ONE, "word": ("VARCHAR", {"expression": "in_words(grade, shop)"}),
              "ours": ("BOOLEAN", {"expression": "is_ours(shop, grade)"})}  # fmt: skip
    table(named, "int_made", fields, source="int_cups", filter="shop = 'a' or shop is null")
    named.write(
        "transform/models/intermediate/int_cups.sql",
        "select cup, concat_ws(' ', a.shop, upper(kind)) as shop, concat_ws('-', shop, kind) as x, "
        "{{ in_words('shop', 'kind') }} as y from {{ ref('stg_orders') }} as a",
    )
    found = [str(f) for f in Judge(named.project).findings() if f.kind == "repeated_rule"]
    assert len(found) == 2
    assert any(re.search("int_cups.sql:1.*is the rule in_words of covenant.yaml", f) for f in found)
    assert any("int_made.odcs.yaml" in f and "is the rule is_ours" in f for f in found)


def test_another_text_works_out_again_the_tables_that_call_it_and_no_other(shop) -> None:
    beside_a_plain_one(shop, "int_tidy", "word VARCHAR", "tidy_name(status)")
    with_rules(shop, "tidy_name")

    def built_with(macros: str, steps: list) -> dict[str, str | None]:
        shop.write("transform/macros/text.sql", macros)
        shop.edit("transform/dbt_project.yml", lambda d: d.update(vars={"name_steps": steps}))
        manifest = build(shop.project)
        return {name: said.get("why") for name, said in manifest.carried.items()}

    def words() -> set:
        return {w for (w,) in ask(shop, "select distinct word from intermediate.int_tidy")}

    shop.write("transform/macros/text.sql", MACROS)
    shop.sync()
    land(shop, shop.sample)
    built_with(MACROS, [["a", "A"]])
    before = words()
    other = MACROS.replace("/ 2", "/ 3")  # of a macro that nobody calls here
    assert built_with(other, [["a", "A"]]) == {"int_plain": None, "int_tidy": None}
    # A macro that the rule's macro calls.
    deep = other.replace('"replace(" ~ ns.sql', "\"replace(replace(\" ~ ns.sql ~ \", 'p', 'P')\"")
    why = built_with(deep, [["a", "A"]])
    assert why["int_plain"] is None and "the macro in_steps" in why["int_tidy"]
    assert words() != before
    why = built_with(deep, [["a", "e"]])
    assert why == {"int_plain": None, "int_tidy": "the dbt variable name_steps is another"}


CLOCKS = """
{% macro here(moment) %}timezone('Europe/Paris', timezone('UTC', {{ moment }})){% endmacro %}
{% macro to_the_minute(moment) %}strftime({{ here(moment) }}, '%H:%M'){% endmacro %}
{% macro hour_of(moment) %}hour({{ OF_ITS_OWN }}){% endmacro %}
"""
OF_ITS_OWN = "timezone('Europe/Paris', timezone('UTC', {{ moment }}))"
HERE = {"arguments": ["TIMESTAMP"], "returns": "TIMESTAMP", "macro": "here",
        "description": "a moment as the clock on the wall there has it"}  # fmt: skip


def test_a_macro_that_calls_a_rule_does_not_repeat_it(named) -> None:
    """Nor does a model that calls such a macro. One that writes the text out does."""
    named.edit("covenant.yaml", lambda d: d.update(rules={"here": HERE}))
    table(named, "int_made", {"day": ("TIMESTAMP", {"expression": "here(cast(day as timestamp))"})},
          source="int_cups")  # fmt: skip
    path = "transform/models/intermediate/int_by_hand.sql"

    def said(own: str) -> list[str]:
        text = CLOCKS.replace("{{ OF_ITS_OWN }}", own)
        named.write("transform/macros/clocks.sql", text)
        found = Judge(named.project).findings()
        return [str(f) for f in found if "is the rule here" in str(f)]

    named.write(path, "select {{ to_the_minute('day') }} as at, {{ here('day') }} as b from days\n")
    assert said("{{ here(moment) }}") == []
    (again,) = said(OF_ITS_OWN)
    assert "macros/clocks.sql:4" in again
    named.write(path, f"select {OF_ITS_OWN.replace('{{ moment }}', 'day')} as at from days\n")
    (by_hand,) = said("{{ here(moment) }}")
    assert "int_by_hand.sql:1" in by_hand
