"""A value stays the one it was, wherever covenant reads it, writes it down, compares or copies it.
Each test here is a fault that was found by listing every such place, and not by its symptom."""

import ast
import time
from decimal import Decimal
from pathlib import Path

import duckdb
import pytest
from builds import HEADER, ask, land, row
from conftest import Shop, columns, custom
from models import made, rule, seed, table

import covenant
from covenant import seeds
from covenant.build import manifest, moved, rows
from covenant.build.run import build
from covenant.contracts import Allowance, ContractError
from covenant.guard import ContractSqlRefused
from covenant.parquet import kept_whole
from covenant.quality import _other_tables, checks
from covenant.sqlread import Rendered, parsed
from covenant.sqltext import IN_UTC, file_literal, plainly, shown
from covenant.sqltree import Model

INT = "contracts/models/int_orders.odcs.yaml"
ORDERS = "contracts/orders.odcs.yaml"


def of_status(shop: Shop, **words) -> None:
    """Another column in the place of the status of an order."""
    shop.edit(INT, lambda d: columns(d)["status"].update(words))


def with_x(shop: Shop, **words) -> dict:
    """The checks of a table with a column x of its own."""
    table(shop, "int_x", {"order_id": "VARCHAR!", "x": ("VARCHAR", {"expression": "null"})},
          source="int_orders")  # fmt: skip
    shop.edit("contracts/models/int_x.odcs.yaml", lambda d: columns(d)["x"].update(words))
    return {check.name: check for check in checks(shop.tables["int_x"], shop.tables)}


# ------------------------------------------------------------- numbers, as they are written


def test_a_long_number_is_written_with_all_of_its_digits() -> None:
    """Python's own arithmetic rounds a decimal to 28 digits, and so does normalize()."""
    long = Decimal("9" * 37 + ".10")
    assert plainly(long) == "9" * 37 + ".1"
    assert shown(long).replace(",", "") == "9" * 37 + ".1"
    assert [plainly(Decimal(n)) for n in ("1E+3", "-0.50", "-0", "0.00")] == [
        *("1000", "-0.5", "0", "0")
    ]
    assert [shown(n) for n in (Decimal("1234.50"), 14.285714285714286, 1e6, Decimal("-0.5"))] == [
        *("1,234.5", "14.285714285714286", "1,000,000", "-0.5")
    ]


def test_two_long_numbers_in_sql_are_two() -> None:
    def shape(last: int) -> str:
        sql = f"select n from t where n > {'1' * 34}{last}"
        model = Model(Rendered("", sql.encode(), parsed(sql), ("",), ((0, 0, 1),)))
        return model.shape(model.read.tree)

    assert shape(1) == shape(1) != shape(2)


@pytest.mark.parametrize(
    ("given", "kind", "held"),
    [
        (1e23, "DECIMAL(38, 0)", Decimal(10**23)),  # which a DOUBLE holds as a little less
        (0.1, "DOUBLE", 0.1),
        (1e300, "DOUBLE", 1e300),
    ],
)
def test_a_fixed_number_is_the_one_the_contract_writes(cups, given, kind, held) -> None:
    grades = {"good": given, "bad": 1, "best": 2}
    fields = {"cup": "INTEGER!", "x": (kind, {"sourceField": "grade", "mapped": {"map": grades}})}
    assert made(cups, fields, filter="cup = 1") == [(1, held)]


@pytest.mark.parametrize(
    ("kind", "given", "held"),
    [
        ("TIMESTAMP", "2026-01-01T02:00:00+02:00", False),
        ("TIMESTAMP", "2026-01-01 02:00:00.1234567", False),
        ("TIMESTAMP", "2026-01-01T02:00:00Z", True),
        ("DATE", "2026-01-01 23:59", False),
        ("DATE", "epoch", False),
        ("DATE", "2026-01-01", True),
    ],
)
def test_a_fixed_moment_is_one_that_its_type_holds(cups, kind, given, held) -> None:
    grades = {"good": given, "bad": "2026-01-02", "best": "2026-01-03"}
    fields = {"cup": "INTEGER!", "x": (kind, {"sourceField": "grade", "mapped": {"map": grades}})}
    if held:
        assert len(made(cups, fields)) == 4
    else:
        with pytest.raises(ContractError, match="x"):
            made(cups, fields)


def test_a_sum_keeps_the_decimals_of_what_it_adds_up(cups) -> None:
    """An average is rounded, as contracts.md says. A sum was too, and nothing said so."""

    def by_shop(figure: str, kind: str) -> list[tuple]:
        fields = {"shop": "VARCHAR!", "x": (kind, {"measure": {figure: "price"}})}
        return made(cups, fields, source="int_cups", grain=["shop"])

    with pytest.raises(ContractError, match=r"x is DECIMAL\(18,1\), and int_cups.price, .* by sum"):
        by_shop("sum", "DECIMAL(18, 1)")
    assert by_shop("sum", "DECIMAL(18, 3)")[0] == ("a", Decimal(5))
    assert by_shop("average", "DECIMAL(18, 0)")[0] == ("a", Decimal(3))  # of 2.50


# ------------------------------------------------------------------- copies in Parquet


def test_a_copy_in_parquet_holds_what_the_table_held(tmp_path) -> None:
    """DuckDB writes a whole number of 128 bits as a DOUBLE, an interval by the thousandth of a
    second, and a time of day without its zone. It says nothing."""
    held = {
        "h": "9007199254740993::hugeint",
        "u": "9007199254740993::uhugeint",
        "i": "interval '1 second' + interval '1 microsecond'",
        "z": "'10:00:00+05'::timetz",
        "at": "'2026-01-01 10:00:00.123456+05'::timestamptz",
        'a "b"': "0.1::decimal(38, 2)",
    }
    path = file_literal(tmp_path / "copy.parquet")
    with duckdb.connect() as con:
        con.execute(IN_UTC)
        names = [f'"{name.replace(chr(34), chr(34) * 2)}"' for name in held]
        taken = ", ".join(f"{v} as {n}" for n, v in zip(names, held.values(), strict=True))
        con.execute(f"create table t as select {taken}")
        kinds = {r[0]: r[1] for r in con.execute("describe t").fetchall()}
        con.execute(f"copy (select {kept_whole(kinds, 't')} from t) to {path} (format parquet)")
        said = f"select {', '.join(f'cast({n} as varchar)' for n in names)} from "
        assert con.execute(f"{said} t").fetchall() == con.execute(said + path).fetchall()
        for kind in ("HUGEINT[]", "STRUCT(a INTERVAL)", "MAP(VARCHAR, TIME WITH TIME ZONE)"):
            with pytest.raises(ValueError, match=r"t\.x is .* can't hold its"):
                kept_whole({"x": kind}, "t")
        assert "CAST" not in kept_whole({"x": "TIMESTAMP WITH TIME ZONE[]"}, "t")
        with pytest.raises(duckdb.Error):  # too long for its copy, and loud
            con.execute(f"select {kept_whole({'x': 'UHUGEINT'}, 't')} from (select {2**127} as x)")


def test_a_large_whole_number_comes_back_from_the_build_before(shop) -> None:
    """What was served is read again from its copy, in which 9007199254740993 was one less."""
    big = ("HUGEINT", {"expression": "cast('9007199254740993' as hugeint)"})
    shop.edit("covenant.yaml", lambda d: d.pop("products"))
    table(shop, "mart_orders", {"order_id": "VARCHAR!", "n": big}, source="int_orders",
          layer="marts")  # fmt: skip
    table(shop, "int_before", {"order_id": "VARCHAR!", "n": "HUGEINT"},
          source={"served": "mart_orders"})  # fmt: skip
    table(shop, "int_moved", {"order_id": "VARCHAR!", "was": ("HUGEINT", {"from": "before.n"})},
          source="int_orders",
          joins={"before": {"model": "int_before", "on": {"order_id": "order_id"}}})  # fmt: skip
    shop.edit("contracts/models/mart_orders.odcs.yaml", whole)
    shop.edit("contracts/models/int_before.odcs.yaml", whole)
    shop.edit("contracts/models/int_moved.odcs.yaml", whole)
    land(shop, HEADER + row("A"))
    shop.sync()
    build(shop.project)
    land(shop, HEADER + row("C", "2026-02-04"), "2026-02")
    build(shop.project)
    held = "select order_id, was from intermediate.int_moved order by order_id"
    assert ask(shop, held) == [("A", 9007199254740993), ("C", None)]


def whole(d) -> None:
    for column in d["schema"][0]["properties"]:
        if column["physicalType"] == "HUGEINT":
            column["logicalType"] = "integer"


# --------------------------------------------------------------- the rows of two builds


def moves(tmp_path, old: str, new: str) -> tuple[int, int]:
    """How many rows changed, by the list for a person and by the sums of the guard."""
    files = []
    for name, sql in (("a", old), ("b", new)):
        files.append(tmp_path / f"{name}.duckdb")
        with duckdb.connect(str(files[-1])) as con:
            con.execute(f"create schema marts; create table marts.t as {sql}")
    moved.write(*files, "marts.t", ["id"], tmp_path / "moved.parquet")
    path = file_literal(tmp_path / "moved.parquet")
    ((listed,),) = duckdb.sql(
        f"select count(*) from {path} where _change_type = 'update_postimage'"
    ).fetchall()
    count = duckdb.sql(f"select count(*) from ({old}) t").fetchall()[0][0]
    with rows.side_by_side(*files, tmp_path, "1GB") as con:
        held = {"old": count, "new": count}
        return listed, rows._past(con, "marts.t", ["id"], held, (), ())["changed"]


@pytest.mark.parametrize(
    ("old", "new", "changed"),
    [
        ("cast([] as integer[])", "null::integer[]", True),  # one hash, in DuckDB
        ("interval 30 day", "interval 1 month", True),
        ("9007199254740991::double", "9007199254740990::double", True),  # an id in a DOUBLE
        ("1::double", "2::double", True),
        ("0.3::double", "0.1::double + 0.2::double", False),
        ("[1, 2]", "[1, 2]", False),
    ],
)
def test_a_row_that_holds_another_value_has_changed(tmp_path, old, new, changed) -> None:
    said = moves(tmp_path, f"select 1 as id, {old} as v", f"select 1 as id, {new} as v")
    assert said == (changed, changed)


def test_a_key_that_stands_there_twice_says_which_row_is_none(tmp_path) -> None:
    twice = "select 1 as id, unnest(['a', 'b']) as v"
    with pytest.raises(ValueError, match="a key of marts.t stands there twice"):
        moves(tmp_path, twice, twice)


def test_the_share_of_a_limit_is_the_one_it_says() -> None:
    """29 of 100 is 29%, and 0.29 as a float times 100 is a little less."""
    given = Allowance.read("mayLose", {"limit": "29%", "reason": "days are taken back often"})
    assert given.covers(29, 100) and not given.covers(30, 100)
    assert str(given) == "29%" and given.most_of("n") == "0.29 * n"


# ------------------------------------------------------------------------- time zones


@pytest.fixture
def far_from_utc(monkeypatch):
    """A machine in New York, where DuckDB takes its zone from."""
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_moment_is_the_same_on_every_machine(shop, far_from_utc) -> None:
    """dbt tested in UTC, and the gate, the keys of broken rows and code that reads a seed did
    not: a rule on a day passed there and failed here."""
    zoned = {"word": "VARCHAR!", "at": "TIMESTAMP WITH TIME ZONE"}
    seed(shop, "word,at\na,2026-01-01 02:00\n", zoned)
    ((held),) = (one["at"].timestamp() for one in seeds.rows(shop.project, "flavor_lexicon"))
    early = "select count(*) from {object} where cast(seen as date) < cast('2026-01-04' as date)"
    fields = {"order_id": "VARCHAR!",
              "seen": ("TIMESTAMP WITH TIME ZONE",
                     {"expression": "cast('2026-01-04 02:00:00+00' as timestamptz)"})}  # fmt: skip
    table(shop, "int_at", fields, source="int_orders")
    shop.edit("contracts/models/int_at.odcs.yaml",
              lambda d: d["schema"][0].update(quality=[rule("not_early", early)]))  # fmt: skip
    shop.sync()
    land(shop, HEADER + row("A"))
    done = build(shop.project)
    assert {r.status for r in done.quality if r.contract == "int_at"} == {"pass"}
    assert ask(shop, 'select epoch("at") from seeds.flavor_lexicon') == [(held,)]
    assert held == 1767232800  # 02:00 in UTC


def test_every_connection_to_a_build_says_its_zone() -> None:
    """The next one is found here, and not by a build that differs by five hours."""
    lacking = []
    for path in Path(covenant.__file__).parent.rglob("*.py"):
        text = path.read_text()
        for node in ast.walk(ast.parse(text)):
            if not isinstance(node, ast.With):
                continue
            opened = ast.unparse(node.items[0])
            held = ast.unparse(node)
            # Not what asks for the names of tables, or whether a relation has a row.
            names_only = (
                "duckdb_tables" in held or "duckdb_views" in held or "fetchone() is None" in held
            )
            if "read_only=True" in opened and "IN_UTC" not in held and not names_only:
                lacking.append(f"{path.name}:{node.lineno}")
    assert lacking == []


def with_zone(shop, under: str, zone: dict) -> None:
    def change(d) -> None:
        for output in next(iter(d.values()))["outputs"].values():
            output["settings"].pop("TimeZone")
            output[under] = output.get(under, {}) | zone

    shop.edit("transform/profiles.yml", change)


@pytest.mark.parametrize("zone", ["Etc/UTC", "utc"])
def test_a_profile_may_name_utc_as_it_likes(shop, zone) -> None:
    with_zone(shop, "config_options", {"TimeZone": zone})
    shop.generate()
    shop.write("transform/profiles.yml", "")  # nothing in it says that it leaves the zone out
    shop.generate()


@pytest.mark.parametrize("zone", [None, "America/New_York"])
def test_a_profile_that_leaves_the_zone_to_the_machine_is_refused(shop, zone) -> None:
    with_zone(shop, "settings", {"timezone": zone} if zone else {})
    with pytest.raises(ContractError, match=r"profiles\.yml: .* leaves the time zone to the"):
        shop.generate()


# ------------------------------------------------------------------ what is not guessed


@pytest.mark.parametrize("layout", ["%Y", "%Y-%d", "%d/%m", "%Y-%M-%d", "%Y-%m-%m-%d"])
def test_a_layout_of_a_date_has_a_day_a_month_and_a_year(shop, layout) -> None:
    """What it lacked was the first: 2026 was the first of January, and %M are minutes."""
    shop.edit(ORDERS, lambda d: custom(columns(d)["ordered_on"], "dateFormat", layout))
    with pytest.raises(ContractError, match="dateFormat"):
        shop.generate()


@pytest.mark.parametrize("name", ["missingCodes", "booleanValues"])
def test_a_code_with_a_point_stands_in_quotes(shop, name) -> None:
    """YAML keeps 1.1 of 1.10, and the file says 1.10."""
    given = {"missingCodes": [1.1], "booleanValues": {"true": [1.1], "false": ["0"]}}[name]

    def change(d) -> None:
        amount = columns(d)["amount"]
        if name == "booleanValues":
            amount.update(physicalType="BOOLEAN", logicalType="boolean")
            amount.pop("logicalTypeOptions", None)
        else:
            amount.pop("required")
        custom(amount, name, given)

    shop.edit(ORDERS, change)
    with pytest.raises(ContractError, match="in quotes where"):
        _ = shop.tables


@pytest.mark.parametrize(
    ("kind", "logical", "text", "want"),
    [
        ("STRUCT(n BIGINT)", "object", '{"n": 9007199254740993}', "{'n': 9007199254740993}"),
        ("STRUCT(n BIGINT)", "object", '{"n": 9007199254740993.0}', None),
        ("STRUCT(n BIGINT)", "object", '{"n": 1.0000000000000000}', "{'n': 1}"),
        ("DECIMAL(38, 2)[]", "array", "[123456789012345678.91]", None),
        ("DECIMAL(9, 2)[]", "array", "[1234567.89]", "[1234567.89]"),
        ("VARCHAR[]", "array", "[0.12345678901234567]", None),
        ("VARCHAR[]", "array", '["0.12345678901234567"]', "[0.12345678901234567]"),
        ("DOUBLE[]", "array", "[0.12345678901234567]", "[0.12345678901234566]"),  # one DOUBLE
    ],
)
def test_a_number_in_json_text_is_read_with_its_digits_or_not_at_all(
    shop, kind, logical, text, want
) -> None:
    """DuckDB reads one with a fraction as a DOUBLE, whatever it is cast to afterwards."""
    from covenant.staging import typed as reading

    def change(d) -> None:
        inner = {"properties": [{"name": "n", "logicalType": "integer"}]}
        item = "string" if kind.startswith("VARCHAR") else "number"
        inner = inner if logical == "object" else {"items": {"logicalType": item}}
        d["schema"][0]["properties"].append(
            {"name": "x", "physicalType": kind, "logicalType": logical, "description": "d"} | inner
        )

    shop.edit(ORDERS, change)
    column = shop.tables["orders"].column("x")
    ((held,),) = duckdb.execute(
        f"select cast(({reading(column)}) as varchar) from (select ? as x)", [text]
    ).fetchall()
    assert held == want


# --------------------------------------------------------- a rule asks what its contract says


def test_a_table_named_inside_a_text_stays_text(shop) -> None:
    """The rule that looks for 'moved from orders' looked for 'moved from stg_orders'."""
    asked = "select count(*) from {object} where status = 'moved from orders' or \"status\" = 'x'"
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[rule("no_moved", asked)]))
    tables = shop.tables
    (check,) = (c for c in checks(tables["int_orders"], tables) if c.name == "no_moved")
    assert "'moved from orders'" in check.query and check.reads == {}


@pytest.mark.parametrize("query", [
    "select count(*) from {object} where status = '{object}'",
    "select count(*) from {object} where status <> 'a' -- of {object}",
])  # fmt: skip
def test_a_placeholder_in_quotes_is_refused(shop, query) -> None:
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[rule("asked", query)]))
    with pytest.raises(ContractError, match="stands for a table, also in quotes"):
        checks(shop.tables["int_orders"], shop.tables)


def test_a_comment_at_the_end_of_a_rule_hides_nothing(shop) -> None:
    query = "select count(*) from {object} -- every order"
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[rule("some", query)]))
    with pytest.raises(ContractSqlRefused):
        shop.generate()


@pytest.mark.parametrize("query", [
    "select 'none' from {object}",
    "select max(status) from {object}",
    "select count(*) = 0 from {object}",
])  # fmt: skip
def test_a_rule_that_returns_no_number_is_refused(shop, query) -> None:
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[rule("asked", query)]))
    with pytest.raises(ContractSqlRefused):
        shop.generate()


def test_two_rules_that_would_be_one_test_are_refused(shop) -> None:
    """Rule b__c of int_x and rule c of int_x__b had one name in dbt, and one result."""
    fields = {"order_id": "VARCHAR!"}
    for name, own in (("int_x", "b__c"), ("int_x__b", "c")):
        table(shop, name, fields, source="int_orders")
        asked = [rule(own, "select count(*) from {object} where order_id is null")]
        shop.edit(f"contracts/models/{name}.odcs.yaml",
                  lambda d, asked=asked: d["schema"][0].update(quality=asked))  # fmt: skip
    with pytest.raises(ContractError, match="are both the test .* Give one of them another name"):
        shop.generate()


def test_a_part_of_a_key_that_is_empty_breaks_it(shop) -> None:
    """The key was unique, with an order that has no number."""
    shop.edit(INT, lambda d: columns(d)["order_id"].pop("required"))
    tables = shop.tables
    (check,) = (c for c in checks(tables["int_orders"], tables, True) if c.name == "unique_key")
    held = "(select * from (values ('A', 1), (null, 2)) t(order_id, amount))"
    assert duckdb.sql(check.sql({"{object}": held})).fetchall() == [(1,)]
    assert "No part of it is empty" in check.description


@pytest.mark.parametrize("kind", ["INTEGER", "DOUBLE"])
def test_a_foreign_key_has_the_type_of_what_it_names(shop, kind) -> None:
    """Shelf '2.4' was found, as DuckDB made a 2 of it."""
    table(shop, "int_shelves", {"shelf": f"{kind}!"}, source="int_orders")
    shop.edit(
        INT, lambda d: columns(d)["status"].update(relationships=[{"to": "int_shelves.shelf"}])
    )
    with pytest.raises(ContractError, match=f"status is VARCHAR, and int_shelves.shelf, .*{kind}"):
        checks(shop.tables["int_orders"], shop.tables, True)


def test_a_column_that_names_two_of_one_parent_is_held_to_both(shop) -> None:
    table(shop, "int_pairs", {"one": "VARCHAR!", "two": "VARCHAR*"}, source="int_orders")
    both = [{"to": "int_pairs.one"}, {"to": "int_pairs.two"}]
    of_status(shop, relationships=both)
    names = {c.name for c in checks(shop.tables["int_orders"], shop.tables, True)}
    assert {"status_in_int_pairs_as_one", "status_in_int_pairs_as_two"} <= names


@pytest.mark.parametrize("asked", ["unique", "primaryKey", "relationships", "duplicateValues"])
def test_a_json_is_not_compared_as_its_text(shop, asked) -> None:
    said = {"relationships": [{"to": "orders.order_id"}]}.get(asked, True)
    more = {"quality": [{"name": "twice", "type": "library", "metric": asked, "mustBe": 0}]}
    more = more if asked == "duplicateValues" else {asked: said}

    def change(d) -> None:
        columns(d)["status"].pop("enum", None)
        columns(d)["status"].update(physicalType="JSON", logicalType="object", **more)

    shop.edit(ORDERS, lambda d: columns(d)["status"].pop("enum")).edit(INT, change)
    with pytest.raises(ContractError, match=f"{asked} of a JSON would hold"):
        _ = shop.tables


@pytest.mark.parametrize(
    ("words", "said"),
    [
        ({"physicalType": "INTEGER", "logicalType": "integer"}, "is no type inside a JSON"),
        ({"enum": [{"value": 1}]}, "need its logicalType"),
        ({"logicalType": "integer", "enum": [{"value": "1"}]}, "are not of the column's type"),
    ],
)
def test_a_part_of_a_json_says_its_type_in_words_that_are_asked(shop, words, said) -> None:
    field = {"name": "n"} | words
    of_status(shop, physicalType="JSON", logicalType="object", properties=[field])
    with pytest.raises(ContractError, match=said):
        _ = shop.tables


def test_a_bound_of_days_on_a_moment_is_refused(shop) -> None:
    """`maximum: 2026-01-31` was its midnight, and refused what came later that day."""
    limit = {"logicalType": "date", "logicalTypeOptions": {"maximum": "2026-01-31"}}
    shop.edit(ORDERS, lambda d: columns(d)["updated_at"].update(limit))
    with pytest.raises(ContractError, match="Give logicalType: timestamp"):
        _ = shop.tables


@pytest.mark.parametrize("given", ["placed", [], None])
def test_the_values_of_a_rule_are_a_list(shop, given) -> None:
    """`validValues: placed` was read letter by letter."""
    asked = {"name": "known", "type": "library", "metric": "invalidValues", "mustBe": 0,
             "arguments": {"validValues": given}}  # fmt: skip
    of_status(shop, quality=[asked])
    with pytest.raises(ContractError, match="is a list of one value or more|is not valid|conform"):
        checks(shop.tables["int_orders"], shop.tables)


def test_two_lists_in_a_list_have_two_checks(shop) -> None:
    inner = {"logicalType": "string", "physicalType": "VARCHAR",
             "logicalTypeOptions": {"maxLength": 1}}  # fmt: skip
    outer = {"logicalType": "array", "physicalType": "VARCHAR[]", "items": inner,
             "logicalTypeOptions": {"maxItems": 2}}  # fmt: skip
    asked = with_x(shop, physicalType="VARCHAR[][]", logicalType="array", items=outer)
    assert {"inside_x", "inside_x__inside"} <= set(asked)


def test_what_duckdb_cannot_ask_is_refused_by_its_name(shop) -> None:
    """It stopped every build, and said nothing of which rule it was."""
    of_status(shop, physicalType="BLOB", logicalType="string", enum=[{"value": "\\x"}])
    with pytest.raises(ContractError, match="enum_status: DuckDB can't ask that of status"):
        checks(shop.tables["int_orders"], shop.tables)


def test_a_code_that_a_type_cannot_hold_is_in_none_of_its_rows(shop) -> None:
    """DuckDB reads 'no' as false, so every false was a missing value."""
    asked = {"name": "there", "type": "library", "metric": "missingValues", "mustBe": 0,
             "arguments": {"missingValues": ["no", "", None]}}  # fmt: skip
    check = with_x(shop, physicalType="BOOLEAN", logicalType="boolean", quality=[asked])["there"]
    held = "(select * from (values (true), (false), (null)) t(x))"
    assert duckdb.sql(check.sql({"{object}": held})).fetchall() == [(1,)]


def test_no_table_takes_the_name_that_stands_for_the_one_a_rule_is_on(shop) -> None:
    given = {"object": {"model": "calendar", "schema": "marts", "columns": {"day": "DATE"}}}
    with pytest.raises(ValueError, match="is the table itself; rename yours"):
        shop.edit("covenant.yaml", lambda d: d.update(references=given)).generate()


# ----------------------------------------------- a promise, in every place where it may stand

INSIDE = {"physicalType": "JSON", "logicalType": "map"}


@pytest.mark.parametrize("spelled", ["string", "varchar", "TEXT", "VARCHAR", None])
def test_the_key_of_a_map_is_a_text_however_it_is_spelled(shop, spelled) -> None:
    key = {"logicalType": "string"} | ({"physicalType": spelled} if spelled else {})
    with_x(shop, **INSIDE, map={"key": key, "value": {"logicalType": "number"}})


@pytest.mark.parametrize("key", [{"logicalType": "integer"}, {"physicalType": "INTEGER"}])
def test_the_key_of_a_map_inside_a_json_is_a_text(shop, key) -> None:
    """It was said to be a whole number, and no check asked for one."""
    sides = {"key": key, "value": {"logicalType": "number"}}
    with pytest.raises(ContractError, match="a key of a map inside a JSON is a text"):
        with_x(shop, **INSIDE, map=sides)


def test_a_count_of_broken_rows_is_no_share_of_them(shop) -> None:
    broken = "select order_id from {object} where amount < 0"
    said = rule("few", broken, unit="percent", mustBe=None, mustBeLessThan=5)
    said["customProperties"] = [{"property": "listsBroken", "value": True}]
    del said["mustBe"]
    shop.edit(INT, lambda d: d["schema"][0].update(quality=[said]))
    with pytest.raises(ContractError, match="so its unit is rows"):
        _ = shop.tables


@pytest.mark.parametrize("kind", ["JSON", "JSON[]", 'STRUCT("a" JSON)'])
@pytest.mark.parametrize(
    "of_the_column",
    [
        {"unique": True},
        {"enum": [{"value": '{"a":1}'}]},
        {"relationships": [{"to": "int_orders.order_id"}]},
        {"quality": [{"name": "r", "type": "library", "metric": "duplicateValues", "mustBe": 0}]},
        {"quality": [{"name": "r", "type": "library", "metric": "invalidValues", "mustBe": 0,
                      "arguments": {"validValues": ['{"a":1}']}}]},
    ],
    ids=["unique", "enum", "relationships", "duplicateValues", "validValues"],
)  # fmt: skip
def test_no_two_values_with_a_json_in_them_are_compared(shop, kind, of_the_column) -> None:
    for one in of_the_column.get("quality", ()):
        one |= {"description": "d", "dimension": "accuracy", "severity": "error"}
    with pytest.raises(ContractError, match="for two values"):
        with_x(shop, physicalType=kind, logicalType="object", **of_the_column)


def test_nor_are_they_by_what_a_table_says(shop) -> None:
    twice = {"name": "r", "type": "library", "metric": "duplicateValues", "mustBe": 0,
             "arguments": {"properties": ["order_id", "x"]}, "description": "d",
             "dimension": "accuracy", "severity": "error"}  # fmt: skip
    fields = {"order_id": "VARCHAR!", "x": ("JSON", {"expression": "null"})}
    table(shop, "int_x", fields, source="int_orders")
    path = "contracts/models/int_x.odcs.yaml"
    shop.edit(path, lambda d: columns(d)["x"].update(logicalType="object"))
    shop.edit(path, lambda d: d["schema"][0].update(quality=[twice]))
    with pytest.raises(ContractError, match="x: r: duplicateValues of a JSON would hold"):
        _ = shop.tables
    away = [{"type": "foreignKey", "from": ["int_x.order_id", "int_x.x"],
             "to": ["int_orders.order_id", "int_orders.status"]}]  # fmt: skip
    shop.edit(path, lambda d: d["schema"][0].update(quality=[], relationships=away))
    with pytest.raises(ContractError, match="x: a foreign key of a JSON would hold"):
        _ = shop.tables


@pytest.mark.parametrize(
    ("customs", "said"),
    [
        ({"grain": ["x"]}, "x: grain of a JSON would hold"),
        (
            {"grain": ["order_id"], "n": {"count_distinct": "x"}},
            "x: measure: count_distinct of a JSON would hold",
        ),
    ],
)
def test_nor_are_they_put_together_or_counted_by_it(shop, customs, said) -> None:
    fields = {"order_id": "VARCHAR!", "x": ("JSON", {"expression": "null"})}
    table(shop, "int_x", fields, source="int_orders")
    of_x = "contracts/models/int_x.odcs.yaml"
    shop.edit(of_x, lambda d: columns(d)["x"].update(logicalType="object"))
    (by,) = customs["grain"]
    own = {by: "JSON" if by == "x" else "VARCHAR*"}
    own |= {"n": ("BIGINT", {"measure": customs.get("n", {"count": "rows"})})}
    table(shop, "int_y", own, source="int_x", grain=[by])
    if by == "x":
        of_y = "contracts/models/int_y.odcs.yaml"
        shop.edit(of_y, lambda d: columns(d)["x"].update(logicalType="object"))
    with pytest.raises(ContractError, match=said):
        shop.generate()


def test_the_items_of_a_typed_list_that_are_json_are_not_told_apart(shop) -> None:
    unique = {"physicalType": "JSON[]", "logicalType": "array",
              "logicalTypeOptions": {"uniqueItems": True}}  # fmt: skip
    with pytest.raises(ContractError, match="uniqueItems in a JSON"):
        with_x(shop, **unique)


@pytest.mark.parametrize("kind", ["TIMESTAMP", "TIMESTAMP WITH TIME ZONE"])
def test_a_day_is_no_bound_of_a_moment(shop, kind) -> None:
    """After 31 January was after its midnight, so ten o'clock of that day passed."""
    said = {"physicalType": kind, "logicalType": "timestamp"}
    with pytest.raises(ContractError, match="2026-01-31 is a day, and a TIMESTAMP"):
        with_x(shop, **said, logicalTypeOptions={"exclusiveMinimum": "2026-01-31"})
    with_x(shop, **said, logicalTypeOptions={"exclusiveMinimum": "2026-01-31T00:00:00"})


def test_a_null_that_a_json_holds_breaks_no_promise_of_a_value(shop) -> None:
    asked = with_x(shop, physicalType="JSON", logicalType="object",
                   logicalTypeOptions={"minProperties": 1, "required": ["a"]},
                   properties=[{"name": "a", "logicalType": "string", "required": True}],
                   )  # fmt: skip
    con = duckdb.connect()
    for value, broken in (("null", False), (" null\n", False), ("{}", True), ('{"a": "b"}', False)):
        con.execute("create or replace table t as select '1' as order_id, ?::json as x", [value])
        off = {
            n
            for n, one in asked.items()
            if con.execute(one.sql({"{object}": "t"})).fetchall() != [(0,)]
        }
        assert bool(off) is broken, (value, off)


@pytest.mark.parametrize(
    ("metric", "missing"),
    [
        ({"metric": "nullValues"}, 3),
        ({"metric": "missingValues", "arguments": {"missingValues": [None]}}, 3),
        ({"metric": "missingValues", "arguments": {"missingValues": [None, "{}"]}}, 5),
    ],
)
def test_a_null_that_a_json_holds_is_a_missing_value(shop, metric, missing) -> None:
    lacks = {"name": "none", "type": "library", **metric, "mustBe": 0,
             "description": "d", "dimension": "accuracy", "severity": "error"}  # fmt: skip
    asked = with_x(shop, physicalType="JSON", logicalType="object", quality=[lacks])["none"]
    con = duckdb.connect()
    held = """unnest(['null', ' null ', chr(10) || 'null' || chr(9), '{}', ' { }', '"null"',
              '{"a": null}'])::json"""
    con.execute(f"create table t as select {held} as x")
    assert con.execute(asked.sql({"{object}": "t"})).fetchone() == (missing,)
    # And no value of the column for the comparison with the build in use.
    assert manifest._rows_hash(con, "t", [["x", "JSON"]])[2] == [4]


@pytest.mark.parametrize(
    ("kind", "logical", "listed"),
    [("INTEGER", "integer", [True]), ("BOOLEAN", "boolean", [1])],
)
def test_a_flag_is_no_number_among_the_values_that_are_allowed(shop, kind, logical, listed) -> None:
    said = {"name": "r", "type": "library", "metric": "invalidValues", "mustBe": 0,
            "arguments": {"validValues": listed}, "description": "d", "dimension": "accuracy",
            "severity": "error"}  # fmt: skip
    with pytest.raises(ContractError, match=f"x is {kind}, and validValues lists"):
        with_x(shop, physicalType=kind, logicalType=logical, quality=[said])


def test_a_value_that_reads_as_another_table_is_refused_whichever_check_reads_it(shop) -> None:
    """With `tests_per: table` one test asks them all, and fills in what any of them reads."""
    with pytest.raises(ContractError, match="'{int_orders}' holds {int_orders}"):
        table(shop, "int_x", {"order_id": "VARCHAR!", "x": ("VARCHAR", {"expression": "null"})},
              source="int_orders")  # fmt: skip
        shop.edit("contracts/models/int_x.odcs.yaml", lambda d: [
            columns(d)["x"].update(enum=[{"value": "{int_orders}"}]),
            columns(d)["order_id"].update(relationships=[{"to": "int_orders.order_id"}]),
        ])  # fmt: skip
        checks(shop.tables["int_x"], shop.tables, promises=True)


def test_a_column_with_the_name_of_a_table_is_a_column(shop) -> None:
    asked = [
        "select count(*) from {object} where status is distinct from int_orders",
        "select count(*) from {object} where extract(year from int_orders) < 2000",
        "select count(*) from {object} where trim(both from int_orders) = ''",
    ]
    one = shop.tables["fct_daily_sales"]
    for query in asked:
        assert _other_tables(query, one, shop.tables) == (query, {})
    query = "select count(*) from int_orders where extract(day from day) = 1"
    assert _other_tables(query, one, shop.tables)[1] == {"{int_orders}": "int_orders"}
