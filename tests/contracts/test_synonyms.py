"""Names of tables and columns: which lack a synonyms field, which are given twice, and how loud
each is. The other contract tests only ask whether `synonyms` is valid ODCS, which it is when it
is missing, doubled or a copy of the name."""

import datetime as dt
import shutil

import pytest
from conftest import columns, git

from covenant import synonyms
from covenant.cli import main

RAW, INT = "contracts/orders.odcs.yaml", "contracts/models/int_orders.odcs.yaml"
MART = "contracts/models/fct_daily_sales.odcs.yaml"


def levelled(shop, level):
    return shop.edit(
        "covenant.yaml", lambda d: d.setdefault("sql", {}).update(levels={"synonyms": level})
    )


def measure(shop, **said):
    return shop.edit(MART, lambda d: columns(d)["sales"].update(semanticType="measure", **said))


def names(*given):
    return [{"synonym": one} for one in given]


def column(shop, path, name, *given):
    return shop.edit(path, lambda d: columns(d)[name].update(synonyms=names(*given)))


def table(shop, path, *given):
    return shop.edit(path, lambda d: d["schema"][0].update(synonyms=names(*given)))


def unasked(shop) -> str | None:
    shop.sync()
    return synonyms.not_looked_at(shop.tables)


def found(shop) -> list[str]:
    return [one.line for one in synonyms.found(shop.tables)]


def check(shop) -> int:
    shop.sync()
    return main(["--root", str(shop.root), "check"])


@pytest.mark.parametrize("semantic", ["measure", "dimension"])
def test_a_measure_or_dimension_without_the_field_fails_and_passes_with_an_empty_list(
    shop, capsys, semantic
) -> None:
    """No other test reads semanticType, so none would see a measure that nobody named."""
    levelled(shop, "error").edit(MART, lambda d: columns(d)["sales"].update(semanticType=semantic))
    assert check(shop) == 1
    said = capsys.readouterr().err
    assert f"FAIL {MART}, fct_daily_sales.sales: a {semantic} without a synonyms field" in said
    assert "synonyms: []" in said
    shop.edit(MART, lambda d: columns(d)["sales"].update(synonyms=[]))
    assert check(shop) == 0


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(context="Ask for one day."),
        lambda d: d["schema"][0].update(context={"instructions": "Ask for one day."}),
    ],
    ids=["the contract's", "its own"],
)
def test_a_table_with_a_context_needs_the_field(shop, change) -> None:
    """A context is optional ODCS too: nothing else ties the one to the other."""
    assert found(shop) == []
    shop.edit(INT, change)
    (said,) = found(shop)
    assert said.startswith(f"{INT}, int_orders: a table with a context and no synonyms")
    table(shop, INT)
    assert found(shop) == []


def test_a_served_table_needs_the_field_without_a_context(shop) -> None:
    """The tests of a context would pass a served table that has none, as most have."""
    shop.edit(MART, lambda d: d["schema"][0].pop("synonyms"))
    (said,) = found(shop)
    assert said.startswith(f"{MART}, fct_daily_sales: a served table and no synonyms")


def test_check_says_how_many_served_columns_nobody_was_asked_about(shop, capsys) -> None:
    """A pass says nothing of a column without semanticType, and no test reads the output for it."""
    assert check(shop) == 0
    assert (
        "Synonyms: 3 of 3 served columns of contracts from ODCS v3.2.0 have no"
        in capsys.readouterr().out
    )
    measure(shop, synonyms=[])
    assert "Synonyms: 2 of 3 served columns" in unasked(shop)
    older = (shop.root / MART).read_text().replace("fct_daily_sales", "fct_before")
    older = older.replace("apiVersion: v3.2.0", "apiVersion: v3.1.0")
    (shop.root / "contracts/models/fct_before.odcs.yaml").write_text(older)
    said = unasked(shop)
    assert "2 of 3 served columns of contracts from ODCS v3.2.0" in said, "its 3 are apart"
    assert "1 of 2 served tables are of a contract older" in said
    (shop.root / "contracts/models/fct_before.odcs.yaml").unlink()
    shop.edit(MART, lambda d: d.update(apiVersion="v3.1.0"))
    assert unasked(shop) == (
        "Synonyms: 1 of 1 served tables are of a contract older than ODCS v3.2.0, which has no "
        "synonyms"
    )


@pytest.mark.parametrize("version", ["v3.1.0", "v3.0.2", "v2.2.2"])
def test_a_contract_older_than_the_field_is_left_alone(shop, version) -> None:
    """The schema of v3.2.0 reads every contract, so validity can't tell an older one apart."""
    measure(shop)
    shop.edit(MART, lambda d: d.update(apiVersion=version, context="Ask for one day."))
    assert found(shop) == []


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Turnover", "turnover"),
        ("net_sales", "Net Sales"),
        ("net-sales", "netsales"),
        ("sales", None),  # the other column's own name
    ],
)
def test_one_name_for_two_columns_is_reported_with_both(shop, first, second) -> None:
    """The schema takes any list of words, and no check compares one column's with another's."""
    column(shop, MART, "orders", first)
    if second:
        column(shop, MART, "sales", second)
    (said,) = found(shop)
    assert f"{MART}, fct_daily_sales.orders" in said
    assert f"{MART}, fct_daily_sales.sales" in said
    assert "one name for two columns" in said


@pytest.mark.parametrize("given", ["bookings", "orders"], ids=["a synonym", "an own name"])
def test_one_name_for_two_tables_is_reported_with_both(shop, given) -> None:
    """Two tables of one name are refused on loading, but not two that a synonym joins."""
    table(shop, INT, given)
    if given == "bookings":
        table(shop, MART, "Bookings")
    (said,) = found(shop)
    other = f"{MART}, fct_daily_sales" if given == "bookings" else f"{RAW}, orders"
    assert f"{INT}, int_orders" in said and other in said
    assert "one name for two tables" in said


def test_columns_of_two_tables_may_share_a_name(shop) -> None:
    """A guard against the check reading every column of the project as one list."""
    column(shop, MART, "sales", "turnover")
    column(shop, INT, "amount", "turnover")
    assert found(shop) == []


@pytest.mark.parametrize(
    ("given", "said"),
    [
        (["Sales"], "is its own name"),
        (["SA_LES"], "is its own name"),
        (["sa les"], "is its own name"),
        (["takings", "Takings"], "twice"),
    ],
)
def test_a_name_that_adds_nothing_is_reported(shop, given, said) -> None:
    """A synonym that repeats is valid ODCS, and says nothing a reader did not have."""
    column(shop, MART, "sales", *given)
    (line,) = found(shop)
    assert line.startswith(f"{MART}, fct_daily_sales.sales: ") and said in line


def test_one_word_in_two_languages_is_not_given_twice(shop) -> None:
    """The same word may stand once for each locale, which comparing words alone would refuse."""
    given = [{"synonym": "total", "locale": "en-GB"}, {"synonym": "Total", "locale": "fr-FR"}]
    shop.edit(MART, lambda d: columns(d)["sales"].update(synonyms=given))
    assert found(shop) == []


def test_fields_inside_a_column_are_read_too(shop) -> None:
    """Nothing else walks inner fields for what they are called."""
    inner = [
        {"name": "city", "physicalType": "VARCHAR", "semanticType": "dimension"},
        {"name": "town", "physicalType": "VARCHAR", "synonyms": names("city")},
    ]
    parts = {"logicalType": "object", "physicalType": "STRUCT(city VARCHAR, town VARCHAR)"}
    shop.edit(RAW, lambda d: columns(d)["status"].update(properties=inner, **parts))
    said = found(shop)
    assert len(said) == 2
    assert all("orders.status.city" in line for line in said)


def test_a_field_in_a_list_of_lists_is_read(shop) -> None:
    """A list of structs has one `items`, and a list of lists has two."""
    city = {"name": "city", "physicalType": "VARCHAR", "semanticType": "dimension"}
    struct = {"logicalType": "object", "properties": [city]}
    rows = {"logicalType": "array", "items": struct}
    parts = {"logicalType": "array", "physicalType": "STRUCT(city VARCHAR)[][]", "items": rows}
    shop.edit(RAW, lambda d: columns(d)["status"].update(parts))
    (said,) = found(shop)
    assert "orders.status.city: a dimension" in said


@pytest.mark.parametrize(
    ("level", "code"),
    [("warn", 0), ("error", 1), ({"warn_until": "today"}, 0), ({"warn_until": "2020-01-01"}, 1)],
)
def test_the_level_says_how_loud(shop, capsys, level, code) -> None:
    """The levels are shared with expression and untested, whose warnings end on a day."""
    if isinstance(level, dict) and level["warn_until"] == "today":
        level = {"warn_until": str(dt.date.today())}
    measure(levelled(shop, level))
    assert check(shop) == code
    assert f"{'FAIL' if code else 'WARN'} {MART}" in capsys.readouterr().err


def test_error_if_changed_is_for_synonyms_alone(shop) -> None:
    """No other kind is held to the base branch, so another one saying so would do nothing."""
    shop.edit(
        "covenant.yaml",
        lambda d: d.setdefault("sql", {}).update(levels={"untested": "error_if_changed"}),
    )
    with pytest.raises(ValueError, match="untested may not be error_if_changed"):
        _ = shop.project


@pytest.fixture
def branched(shop, monkeypatch):
    """A shop whose main has a measure that nobody named, on a branch from it. covenant.yaml says
    nothing of synonyms, so this is what every repository gets."""
    for name in ("COVENANT_BASE", "GITHUB_BASE_REF"):
        monkeypatch.delenv(name, raising=False)
    shop.edit(INT, lambda d: columns(d)["amount"].update(semanticType="measure")).sync()
    git(shop.root, "init", "-b", "main")
    git(shop.root, "add", ".")
    git(shop.root, "commit", "-m", "base")
    git(shop.root, "switch", "-c", "work")
    return shop


def test_an_old_contract_warns_and_fails_once_changed(branched, capsys) -> None:
    """Only `covenant versions` compares with the base, and it never looks at names."""
    assert check(branched) == 0
    assert f"WARN {INT}" in capsys.readouterr().err
    path = branched.root / INT
    path.write_text("# a note\n" + path.read_text())
    assert check(branched) == 0, "what a contract says is the same"
    branched.edit(INT, lambda d: d.update(version="1.0.1"))
    assert check(branched) == 1
    assert f"FAIL {INT}" in capsys.readouterr().err
    git(branched.root, "commit", "-am", "changed")
    assert check(branched) == 1, "committed on the branch, it is still changed"


def test_a_new_contract_fails_beside_an_old_one_that_warns(branched, capsys) -> None:
    """A file git does not track yet is in no diff."""
    again = "contracts/models/int_again.odcs.yaml"
    text = (branched.root / INT).read_text().replace("int_orders", "int_again")
    (branched.root / again).write_text(text)
    assert check(branched) == 1
    said = capsys.readouterr().err
    assert f"FAIL {again}" in said and f"WARN {INT}" in said


def test_a_clash_fails_where_either_side_is_changed(branched, capsys) -> None:
    """The finding is in two files, and the changed one need not be the first."""
    git(branched.root, "switch", "main")
    table(branched, INT, "bookings").sync()
    git(branched.root, "commit", "-am", "int")
    git(branched.root, "switch", "-C", "work")
    table(branched, MART, "bookings", "Daily Takings")
    assert check(branched) == 1
    told = capsys.readouterr().err
    (clash,) = [line for line in told.splitlines() if "one name for two tables" in line]
    assert clash.startswith("FAIL ") and INT in clash and MART in clash


def _shallow(root) -> None:
    """As CI checks out unless told otherwise: the last commit of main and nothing before it."""
    git(root, "switch", "main")
    git(root, "commit", "--allow-empty", "-m", "later")
    full = root.with_name("full")
    root.rename(full)
    git(full.parent, "clone", "--depth=1", full.as_uri(), str(root))


@pytest.mark.parametrize(
    ("spoil", "said"),
    [
        (lambda root: git(root, "branch", "-m", "main", "trunk"), "no commit to compare with"),
        (_shallow, "one commit deep"),
        (lambda root: shutil.rmtree(root / ".git"), "there is no commit to compare with"),
    ],
    ids=["no main", "shallow", "no git"],
)
def test_without_the_base_it_says_so_and_does_not_pass(branched, capsys, spoil, said) -> None:
    """A check that can't tell old from new must not take all for old."""
    spoil(branched.root)
    assert check(branched) == 1
    told = capsys.readouterr().err
    assert "FAIL synonyms: can't tell which contracts are new or changed" in told and said in told


def test_a_base_that_is_named_and_absent_is_said(branched, capsys, monkeypatch) -> None:
    """COVENANT_BASE is what CI sets, and a typo there must not turn errors into warnings."""
    monkeypatch.setenv("COVENANT_BASE", "nowhere")
    assert check(branched) == 1
    assert "no merge base with nowhere" in capsys.readouterr().err


def test_the_same_files_and_base_give_the_same_words_in_the_same_order(branched, capsys) -> None:
    """The findings are gathered by name and by changed file, and neither may order what is said."""
    column(branched, INT, "amount", "takings", "amount")
    column(branched, INT, "status", "takings", "status")
    said = []
    for _ in range(2):
        assert check(branched) == 1
        said.append(capsys.readouterr().err)
    assert said[0] == said[1] and said[0].count("FAIL") == 3
