"""A small list kept in Git: its file is read as text, typed by its contract, and refused with the
row where it is wrong."""

from datetime import date
from decimal import Decimal

import pytest
from builds import ask, land, served
from conftest import columns, custom
from models import table

from covenant import seeds
from covenant.build import run
from covenant.build.manifest import project_files
from covenant.contracts import ContractError
from covenant.layers import Medallion
from covenant.lint import sql as gate

FIELDS = {
    "word": "VARCHAR!",
    "code": "VARCHAR",
    "weight": "DECIMAL(9, 2)",
    "since": "DATE",
    "is_plain": "BOOLEAN",
}
TEXT = """word,code,weight,since,is_plain
peach,001,1.50,2024-01-31,true
"plum, dried",,2,,
"""
CONTRACT = "contracts/models/flavor_lexicon.odcs.yaml"
FILE = "seeds/flavor_lexicon.csv"


def seed(shop, text: str | bytes = TEXT, fields=FIELDS, **customs):
    table(shop, "flavor_lexicon", fields, layer=None, seed="flavor_lexicon.csv", **customs)
    path = shop.root / FILE
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    return shop


@pytest.fixture
def lexicon(shop):
    return seed(shop)


def test_the_rows_have_the_types_of_the_contract(lexicon) -> None:
    assert seeds.rows(lexicon.project, "flavor_lexicon") == [
        {
            "word": "peach",
            "code": "001",
            "weight": Decimal("1.50"),
            "since": date(2024, 1, 31),
            "is_plain": True,
        },
        {
            "word": "plum, dried",
            "code": None,
            "weight": Decimal(2),
            "since": None,
            "is_plain": None,
        },
    ]


def test_code_can_ask_only_for_a_seed(lexicon) -> None:
    with pytest.raises(ContractError, match="no contract has a seed named orders"):
        seeds.rows(lexicon.project, "orders")


def test_it_is_a_table_that_any_layer_reads(lexicon) -> None:
    table(lexicon, "int_words", {"word": "VARCHAR!"}, source="flavor_lexicon")
    table(lexicon, "mart_words", {"word": "VARCHAR!"}, source="flavor_lexicon", layer="marts")
    lexicon.sync()
    assert Medallion(lexicon.project, lexicon.tables).problems() == []
    files = lexicon.generate()
    assert (
        "covenant_seed_file('seeds/flavor_lexicon.csv')" in files["models/seeds/flavor_lexicon.sql"]
    )
    assert "macros/covenant/seed_file.sql" in files


def test_a_project_without_seeds_gets_no_macro_for_them(shop) -> None:
    assert not [name for name in shop.generate() if "seed" in name]


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("word,code,weight,since\n", "lacks is_plain"),
        ("word,code,weight,since,is_plain,note\n", "has 'note', which the contract lacks"),
        ("word,code,weight,since,is_plain,word\n", "has word twice"),
        ("code,word,weight,since,is_plain\n", "has its columns in another order"),
        ("", "lacks word"),
        (TEXT.replace("1.50", "1,5"), "is no table in CSV.*Line: 2"),
        (TEXT.replace("1.50", "much"), r"row 1, weight: .*'much'"),
        (TEXT + "fig,2,3,31/01/2024,true\n", r"row 3, since: .*'31/01/2024'"),
        (TEXT.encode() + b"p\xeache,1,1,,\n", "line 4: this is not UTF-8"),
    ],
)
def test_a_file_that_does_not_hold_what_the_contract_says_is_refused(shop, text, said) -> None:
    seed(shop, text)
    with pytest.raises(ContractError, match=said):
        shop.generate()


def test_a_file_that_is_not_there_is_named(lexicon) -> None:
    (lexicon.root / FILE).unlink()
    with pytest.raises(ContractError, match=f"there is no file {FILE}"):
        lexicon.generate()


@pytest.mark.parametrize(
    ("customs", "said"),
    [
        ({"source": "stg_orders"}, "source: a seed is a file of the project's own"),
        ({"catalogSource": "shop-orders"}, "catalogSource: a seed is"),
    ],
)
def test_a_seed_has_no_publisher_and_no_source(shop, customs, said) -> None:
    seed(shop, **customs)
    with pytest.raises(ContractError, match=said):
        shop.generate()


def test_a_seed_has_no_layer_and_no_column_that_is_worked_out(lexicon) -> None:
    lexicon.edit(CONTRACT, lambda d: custom(d, "layer", "marts"))
    with pytest.raises(ContractError, match="layer: a seed is"):
        lexicon.generate()


def test_a_column_that_is_worked_out_is_refused(lexicon) -> None:
    lexicon.edit(CONTRACT, lambda d: custom(columns(d)["code"], "expression", "upper(word)"))
    with pytest.raises(ContractError, match="code.expression: a seed is"):
        lexicon.generate()


@pytest.mark.parametrize("name", ["../words.csv", "words.txt", "more/words.csv"])
def test_a_seed_names_a_file_of_the_folder(shop, name) -> None:
    table(shop, "flavor_lexicon", FIELDS, layer=None, seed=name)
    with pytest.raises(ContractError, match="seed names a CSV in the folder seeds"):
        shop.generate()


def test_a_name_that_is_taken_is_refused(lexicon) -> None:
    table(lexicon, "words", FIELDS, seed="flavor_lexicon.csv", layer=None, dbtModel="stg_orders")
    with pytest.raises(ContractError, match="stg_orders"):
        lexicon.generate()


def test_the_folder_where_dbt_looks_for_its_own_is_refused(lexicon) -> None:
    lexicon.edit("covenant.yaml", lambda d: d.update(seeds={"files": "transform/seeds"}))
    (lexicon.root / "seeds").rename(lexicon.root / "transform/seeds")
    with pytest.raises(ContractError, match="transform/seeds is where dbt looks for seeds"):
        lexicon.generate()


def test_a_sound_file_is_laid_out_as_the_pin_names_it(lexicon, tmp_path) -> None:
    files = project_files(lexicon.project)
    seeds.lay_out(lexicon.tables, tmp_path / "a", files)
    assert (tmp_path / "a" / FILE).read_text() == TEXT
    (lexicon.root / FILE).write_text(TEXT + "fig,,,,\n")
    with pytest.raises(ContractError, match=f"{FILE} changed while the build began"):
        seeds.lay_out(lexicon.tables, tmp_path / "b", files)
    assert seeds.edited(lexicon.tables, files, project_files(lexicon.project)) == {"flavor_lexicon"}


def test_its_sql_passes_the_sql_gate(lexicon, capsys) -> None:
    lexicon.sync()
    code = gate.run(lexicon.root)
    assert (capsys.readouterr().out, code) == ("", 0)


def grades(shop, *lines: str) -> None:
    (shop.root / "seeds/grades.csv").write_text("\n".join(["status,grade", *lines]) + "\n")


@pytest.fixture
def graded(shop):
    """A served table with a value for each order that a seed gives it."""
    (shop.root / "seeds").mkdir()
    shop.edit("covenant.yaml", lambda d: d.pop("products"))
    fields = {"status": "VARCHAR!", "grade": "INTEGER*"}
    table(shop, "status_grades", fields, layer=None, seed="grades.csv")
    grades(shop, "placed,1", "shipped,2", "cancelled,3")
    looked_up = ("INTEGER", {"from": "status_grades.grade"})
    fields = {"order_id": "VARCHAR!", "status": "VARCHAR*", "grade": looked_up}
    table(shop, "mart_orders", fields, source="int_orders", layer="marts")
    shop.edit(
        "contracts/models/mart_orders.odcs.yaml",
        lambda d: columns(d)["status"].update(relationships=[{"to": "status_grades.status"}]),
    )
    land(shop, shop.sample)
    shop.sync()
    run.build(shop.project)
    return shop


def test_an_edited_seed_explains_other_values_and_no_lost_row(graded) -> None:
    first = served(graded)
    asked = "select distinct status, grade from marts.mart_orders order by all"
    assert all(ask(graded, asked)[n][1] for n in range(2))
    grades(graded, "placed,4", "shipped,5", "cancelled,6")
    made = run.build(graded.project)
    assert served(graded) == made.build_id != first
    assert min(grade for _, grade in ask(graded, asked)) >= 4
    assert not (graded.project.lake() / "builds" / made.build_id / run.LISTS).exists()
    changes = run.build_diff(graded.project, graded.tables, graded.project.lake())
    assert changes["tables"]["marts.mart_orders"]["by"] == ["status_grades"]


def test_a_seed_that_changes_while_dbt_runs_holds_the_build(graded, monkeypatch) -> None:
    first, dbt = served(graded), run._run_dbt
    grades(graded, "placed,4", "shipped,5", "cancelled,6")

    def meanwhile(*args):
        status = dbt(*args)
        grades(graded, "placed,7", "shipped,8", "cancelled,9")
        return status

    monkeypatch.setattr(run, "_run_dbt", meanwhile)
    with pytest.raises(run.BuildFailed, match="seeds/grades.csv changed while the build ran"):
        run.build(graded.project)
    assert served(graded) == first


def test_rows_that_an_edited_seed_takes_away_still_hold_the_build(graded) -> None:
    fields = {"status": "VARCHAR!", "grade": "INTEGER*"}
    table(graded, "mart_grades", fields, source="status_grades", layer="marts")
    (graded.root / "contracts/models/mart_orders.odcs.yaml").unlink()
    graded.sync()
    first = run.build(graded.project).build_id
    grades(graded, "placed,1", "shipped,2")
    with pytest.raises(run.BuildHeld, match="mart_grades lost 1 of 3 rows"):
        run.build(graded.project)
    assert served(graded) == first
