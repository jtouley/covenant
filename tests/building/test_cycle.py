"""The whole way of a wrong value, with real dbt: rows that keep every promise are served, one row
that breaks each of them is not, the report names every promise that it broke and no other, what
was served before stays in use as it was, and mended rows are served again.

A build that stops for another reason is no proof of any of it, so what failed is read from the
build's own record and compared whole."""

import json

import pytest
from builds import HEADER, ask, land, row, served
from models import table

from covenant.build.run import BuildFailed, build

# By column: its type, what the contract says of it, a value that keeps it and one that breaks it.
# The last is the neighbour of one that would be right wherever there is one: the next cent, the
# next whole number past what a DOUBLE holds, the next microsecond. The code 'c' keeps the rule that
# asks for one letter, which once took the place of the list.
MANY = {
    "cents": ("DECIMAL(38, 2)", "number", {"enum": [{"value": 70368744177663.93}]},
              "70368744177663.93", "70368744177663.94"),
    "sizes": ("DECIMAL(9, 2)[]", "array",
              {"items": {"logicalType": "number", "physicalType": "DECIMAL(9, 2)",
                         "enum": [{"value": 0.29}, {"value": 1.5}]}},
              "[0.29, 1.50]", "[0.29, 0.30]"),
    "at_most": ("BIGINT", "integer", {"logicalTypeOptions": {"maximum": 9007199254740992}},
                "9007199254740992", "9007199254740993"),
    "sevens": ("BIGINT", "integer", {"logicalTypeOptions": {"multipleOf": 7}},
               "9223372036854775807", "9223372036854775806"),
    "ratio": ("DOUBLE", "number", {"logicalTypeOptions": {"minimum": 0}},
              "0.5::double", "'nan'::double"),
    "until": ("TIMESTAMP", "timestamp",
              {"logicalTypeOptions": {"exclusiveMaximum": "2026-02-01T00:00:00Z"}},
              "'2026-01-31 23:59:59.999999'", "'2026-02-01 00:00:00'"),
    "is_open": ("BOOLEAN", "boolean", {"enum": [{"value": True}]}, "true", "false"),
    "code": ("VARCHAR", "string",
             {"enum": [{"value": "a"}, {"value": "b"}],
              "quality": [{"name": "code_is_short", "type": "library", "metric": "invalidValues",
                           "arguments": {"pattern": "[a-z]"}, "mustBe": 0}]},
             "'a'", "'c'"),
    "facts": ("JSON", "object",
              {"properties": [
                  {"name": "n", "logicalType": "integer", "required": True},
                  {"name": "day", "logicalType": "date"},
              ]},
              """'{"n": 1, "day": "2026-01-02"}'""", """'{"n": null, "day": "soon"}'"""),
    "tags": ("JSON", "array", {"items": {"logicalType": "string"}},
             """'["a"]'""", """'{"a": 1}'"""),
}  # fmt: skip
BROKEN = {
    "enum_cents", "enum_sizes", "between_at_most", "multiple_of_sevens", "between_ratio",
    "exclusive_maximum_until", "enum_is_open", "enum_code", "inside_facts__n",
    "inside_facts__day", "type_tags",
}  # fmt: skip


def with_many(shop, *only: str) -> None:
    fields = {"order_id": "VARCHAR!"}
    for name in only or MANY:
        kind, _, _, good, bad = MANY[name]
        made = f"cast(case when status = 'shipped' then {bad} else {good} end as {kind})"
        fields[name] = ("VARCHAR", {"expression": made})
    table(shop, "int_many", fields, source="int_orders")

    def say(d) -> None:
        for column in d["schema"][0]["properties"]:
            if column["name"] in MANY:
                kind, logical, words, _, _ = MANY[column["name"]]
                column |= {"physicalType": kind, "logicalType": logical} | words

    shop.edit("contracts/models/int_many.odcs.yaml", say)


@pytest.mark.parametrize("tests_per", ["rule", "table"])
def test_what_breaks_a_promise_is_named_and_never_served(shop, tests_per) -> None:
    with_many(shop)
    shop.edit(
        "covenant.yaml", lambda d: d.update(tests_per=tests_per, enum_severity="error")
    ).sync()
    land(shop, HEADER + row("A1") + row("A2"))
    good = build(shop.project)
    assert [r for r in good.quality if r.status != "pass"] == []
    held = "select order_id, sales from intermediate.int_many, marts.fct_daily_sales order by all"
    rows = ask(shop, held)

    land(shop, HEADER + row("A3", "2026-02-04", "shipped"), "2026-02")
    with pytest.raises(BuildFailed) as failed:
        build(shop.project)
    # Each rule ran and found one row, and nothing else went wrong: a build that stopped for
    # another reason would say nothing of these.
    told = [line.strip() for line in str(failed.value).splitlines() if "int_many." in line]
    named = dict(line.removeprefix("int_many.").split(": ", 1) for line in told)
    assert set(named) == BROKEN
    assert {said.rsplit(". ", 1)[1] for said in named.values()} == {"1 breaks this."}
    (record,) = (shop.project.lake() / "builds").glob("*/failure.json")
    verdict = json.loads(record.read_text())["verdict"]
    nothing = ("model_errors", "rule_errors", "not_evaluated", "skipped", "incomplete")
    assert [verdict[kind] for kind in nothing] == [[]] * len(nothing)
    assert len(verdict["rule_failures"]) == (len(BROKEN) if tests_per == "rule" else 1)
    # What was served is served still, to the last row.
    assert served(shop) == good.build_id and ask(shop, held) == rows

    land(shop, HEADER + row("A3", "2026-02-04"), "2026-02")
    mended = build(shop.project)
    assert [r for r in mended.quality if r.status != "pass"] == []
    assert served(shop) == mended.build_id != good.build_id
    assert len(ask(shop, held)) == 6


@pytest.mark.parametrize("name", MANY)
def test_each_of_them_alone_keeps_a_build_out(shop, name) -> None:
    """With the others in the same build, one that let its value through would still be held."""
    with_many(shop, name)
    shop.edit("covenant.yaml", lambda d: d.update(enum_severity="error")).sync()
    land(shop, HEADER + row("A1", status="shipped"))
    with pytest.raises(BuildFailed) as failed:
        build(shop.project)
    broken = {line.split(".")[1].split(":")[0] for line in str(failed.value).splitlines()
              if line.startswith("  int_many.")}  # fmt: skip
    assert broken and broken <= BROKEN and all(name in one for one in broken)
    assert served(shop) is None
