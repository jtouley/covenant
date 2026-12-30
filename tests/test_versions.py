"""Contract changes carry the version bump they need, products name versions that exist, and the
packaged skills are the ones a project holds. Cases from QuantFlux's tests."""

import re
import shutil
import subprocess
import sys

import pytest
from conftest import columns, custom, git
from models import CUPS, table

from covenant import changes, contracts, skills_sync
from covenant.changes import ChangeConfigError, classify, load_config
from covenant.cli import main
from covenant.products import load_products
from covenant.versions import GitError, _glob, check

RAW, MART = "contracts/orders.odcs.yaml", "contracts/models/fct_daily_sales.odcs.yaml"


def _on_main(shop):
    git(shop.root, "init", "-b", "main")
    git(shop.root, "add", ".")
    git(shop.root, "commit", "-m", "base")
    return shop


@pytest.fixture
def tracked(shop):
    return _on_main(shop)


def bump(version):
    return lambda d: d.update(version=version)


def test_an_unchanged_project_passes(tracked) -> None:
    assert check(tracked.project, "main") == []


@pytest.mark.parametrize(
    ("change", "enough", "too_small"),
    [
        (lambda d: d["description"].update(usage="Other words."), "1.0.1", None),
        (lambda d: columns(d)["sales"].update(logicalTypeOptions={"minimum": 0}), "1.1.0", "1.0.1"),
        (lambda d: columns(d)["sales"].update(physicalType="DECIMAL(20, 2)"), "2.0.0", "1.1.0"),
    ],
    ids=["words", "a rule", "a type"],
)
def test_each_change_needs_its_own_bump(tracked, change, enough, too_small) -> None:
    tracked.edit(MART, change)
    port = "products/sales.odps.yaml"
    assert any("fct_daily_sales" in line for line in check(tracked.project, "main"))
    if too_small:
        tracked.edit(MART, bump(too_small))
        tracked.edit(port, lambda d: d["outputPorts"][0].update(version=too_small))
        assert check(tracked.project, "main")
    tracked.edit(MART, bump(enough))
    tracked.edit(port, lambda d: d["outputPorts"][0].update(version=enough))
    assert check(tracked.project, "main") == []


def _hand_on(document) -> None:
    """The column price with its name alone, so that the table below says the rest."""
    column = columns(document)["price"]
    for word in ("physicalType", "logicalType", "description"):
        del column[word]


def test_a_type_that_changes_below_is_a_change_of_each_table_that_hands_it_on(shop) -> None:
    table(shop, "int_cups", CUPS)
    table(shop, "int_next", {"cup": "INTEGER!", "price": "DECIMAL(9, 2)"}, source="int_cups")
    path = "contracts/models/int_next.odcs.yaml"

    _on_main(shop)
    shop.edit(path, _hand_on)
    assert not [line for line in check(shop.project, "main") if "int_next" in line]
    git(shop.root, "commit", "-am", "shorter")
    below = "contracts/models/int_cups.odcs.yaml"
    shop.edit(below, lambda d: columns(d)["price"].update(description="Other words."))
    assert not [line for line in check(shop.project, "main") if "int_next" in line]
    shop.edit(below, lambda d: columns(d)["price"].update(physicalType="DECIMAL(9, 3)"))
    (said,) = [line for line in check(shop.project, "main") if line.startswith("int_next")]
    assert "2.0.0" in said


def test_a_product_that_names_an_old_version_is_found(tracked) -> None:
    tracked.edit(MART, lambda d: d.update(version="2.0.0"))
    assert any("do not load" in line for line in check(tracked.project, "main"))


def test_a_deleted_or_renamed_contract_is_found(tracked) -> None:
    path = tracked.root / MART
    path.rename(path.with_name("other.odcs.yaml"))
    assert any("was renamed from" in line for line in check(tracked.project, "main"))
    path.with_name("other.odcs.yaml").unlink()
    assert any("was deleted" in line for line in check(tracked.project, "main"))


def _another(shop, name: str) -> None:
    """A second raw contract, called returns, in a file of the given name."""
    text = (shop.root / RAW).read_text().replace("physicalName: orders", "physicalName: returns")
    text = text.replace("id: orders", "id: returns").replace("name: orders\n", "name: returns\n")
    shop.write(name, text)


def _retype(contract) -> None:
    columns(contract)["amount"].update(physicalType="DECIMAL(9, 1)")


def test_a_contract_is_found_whatever_letters_its_file_name_has(shop) -> None:
    name = "contracts/bestellungen_köln.odcs.yaml"
    _another(shop, name)
    _on_main(shop)
    shop.edit(name, _retype)
    assert any("returns: the contract changed" in line for line in check(shop.project, "main"))


def test_a_contract_that_became_a_link_is_found(tracked) -> None:
    path = tracked.root / RAW
    path.rename(tracked.root / "orders.yaml")
    path.symlink_to("../orders.yaml")
    assert f"{RAW} is a link; make it a file, or its changes go unseen" in check(
        tracked.project, "main"
    )
    tracked.edit("orders.yaml", _retype)
    assert any("orders: the contract changed" in line for line in check(tracked.project, "main"))


def test_contracts_are_the_ones_named_at_the_base_too(tracked) -> None:
    named = lambda *patterns: lambda d: d.update(contracts=list(patterns))  # noqa: E731
    models = tracked.root / "contracts/models"
    # A move with its pattern, and a column retyped on the way.
    models.rename(models.with_name("tables"))
    tracked.edit("covenant.yaml", named("contracts/*.odcs.yaml", "contracts/tables/*.odcs.yaml"))
    assert any(
        "fct_daily_sales: the contract was renamed" in line
        for line in check(tracked.project, "main")
    )
    models.with_name("tables").rename(models)
    # Left out of the pattern, though the file stays.
    tracked.edit("covenant.yaml", named("contracts/*.odcs.yaml"))
    assert any(
        f"{MART}: covenant.yaml no longer names" in x for x in check(tracked.project, "main")
    )


def test_a_contract_new_since_the_base_needs_no_bump(tracked) -> None:
    _another(tracked, "contracts/returns.odcs.yaml")
    assert "returns" in tracked.tables
    assert check(tracked.project, "main") == []


@pytest.mark.parametrize("file_is_new", [True, False], ids=["a new file", "a file named now"])
def test_a_new_contract_that_hands_on_what_changed_needs_no_bump(shop, file_is_new) -> None:
    table(shop, "int_cups", CUPS)
    table(shop, "int_next", {"cup": "INTEGER!", "price": "DECIMAL(9, 2)"}, source="int_cups")
    shop.edit("contracts/models/int_next.odcs.yaml", _hand_on)
    later, aside = shop.root / "contracts/later.yaml", shop.root.parent / "later.yaml"
    (shop.root / "contracts/models/int_next.odcs.yaml").rename(aside if file_is_new else later)
    _on_main(shop)
    if file_is_new:
        aside.rename(later)
    shop.edit("covenant.yaml", lambda d: d["contracts"].append("contracts/later.yaml"))

    def finer(document):
        columns(document)["price"].update(physicalType="DECIMAL(9, 3)")
        document["version"] = "2.0.0"

    shop.edit("contracts/models/int_cups.odcs.yaml", finer)
    assert "int_next" in shop.tables
    assert check(shop.project, "main") == []


@pytest.mark.parametrize(
    ("broken", "said"),
    [
        (b"<<<<<<< ours\nversion: 1.0.0\n=======\n", r"orders\.odcs\.yaml is not valid YAML, line"),
        (b"name: \x01\n", r"orders\.odcs\.yaml is not valid YAML"),
        (b"name: K\xf6ln\n", r"orders\.odcs\.yaml is not UTF-8 text: .* at byte 7"),
    ],
    ids=["a merge conflict", "a control character", "not UTF-8"],
)
def test_a_contract_that_cannot_be_read_is_named(tracked, broken, said) -> None:
    (tracked.root / RAW).write_bytes(broken)
    with pytest.raises(ValueError, match=said):
        check(tracked.project, "main")


def test_a_contract_broken_at_the_base_does_not_stop_what_mends_it(shop) -> None:
    good = (shop.root / RAW).read_text()
    shop.write(RAW, "<<<<<<< ours\n" + good)
    _on_main(shop)
    shop.write(RAW, good)
    assert check(shop.project, "main") == []


def test_a_base_that_is_not_there_is_named(tracked) -> None:
    with pytest.raises(GitError, match="no commit here is named nope"):
        check(tracked.project, "nope")
    git(tracked.root, "checkout", "--orphan", "apart")
    git(tracked.root, "commit", "-m", "no parent")
    with pytest.raises(GitError, match="main have no commit in common"):
        check(tracked.project, "main")


def test_the_change_classes_fail_safe(shop) -> None:
    config = load_config(shop.root)
    assert not config.get(config.default).compatible
    old, new = {"schema": [{"name": "t"}]}, {"schema": [{"name": "t", "neverHeardOf": 1}]}
    assert classify(old, new, config).classes == {config.default}
    with pytest.raises(ChangeConfigError):
        changes.parse_config({"version": 2})


def test_every_custom_property_covenant_reads_has_a_class_of_its_own(shop) -> None:
    config = load_config(shop.root)
    named = [r for r in config.rules if "customProperties[" in r.pattern]
    paths = [f"customProperties[{n}].value" for n in contracts.TABLE_PROPERTIES]
    column = "schema[t].properties[c].customProperties[{}].value"
    for path in paths + [column.format(n) for n in contracts.COLUMN_PROPERTIES]:
        assert any(r.regex.fullmatch(path) for r in named), path


@pytest.mark.parametrize(
    ("pattern", "path", "hit"),
    [
        ("contracts/*.odcs.yaml", "contracts/a.odcs.yaml", True),
        ("contracts/*.odcs.yaml", "contracts/models/a.odcs.yaml", False),
        ("contracts/**/*.odcs.yaml", "contracts/a.odcs.yaml", True),
        ("contracts/**/*.odcs.yaml", "contracts/x/y/a.odcs.yaml", True),
        ("contracts/*.odcs.yaml", "contracts/aXodcs.yaml", False),
        ("contracts/[fi]*.odcs.yaml", "contracts/fct.odcs.yaml", True),
        ("contracts/[fi]*.odcs.yaml", "contracts/orders.odcs.yaml", False),
    ],
)
def test_contract_patterns_match_as_the_loader_does(pattern, path, hit) -> None:
    assert bool(_glob(pattern).fullmatch(path)) is hit


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda d: d["outputPorts"][0].update(version="9.0.0"), "9.0.0"),
        (lambda d: d["outputPorts"][0].update(contractId="nope"), "nope"),
        (lambda d: d.update(inputPorts=[]), "orders"),
        (lambda d: d.pop("status"), "status"),
    ],
)
def test_a_product_names_contracts_that_exist_and_feed_it(shop, change, said) -> None:
    shop.edit("products/sales.odps.yaml", change)
    with pytest.raises(ValueError, match=said):
        load_products(shop.project, shop.tables)


def test_a_product_is_told_every_input_that_it_misses_and_the_way_there(shop) -> None:
    """Also what a hand-written model reads, which its file says."""
    shop.edit("products/sales.odps.yaml", lambda d: d.update(inputPorts=[]))
    with pytest.raises(ValueError, match=r"no input: orders \(orders < \w+.* < fct_daily_sales\)"):
        load_products(shop.project, shop.tables)


def test_skills_are_the_packaged_ones_and_a_projects_own_are_left_alone(shop) -> None:
    assert skills_sync.sync(shop.root, write=False) == []
    shop.write(".claude/skills/mine/SKILL.md", "my own")
    skill = shop.root / ".claude/skills/odcs-context/SKILL.md"
    skill.write_text("edited here")
    assert skills_sync.sync(shop.root, write=False) == [".claude/skills/odcs-context/SKILL.md"]
    skills_sync.sync(shop.root, write=True)
    assert skills_sync.sync(shop.root, write=False) == []
    assert (shop.root / ".claude/skills/mine/SKILL.md").read_text() == "my own"


def test_changed_skills_are_found_without_their_source_file_too(shop, capsys) -> None:
    skills = shop.root / ".claude/skills"
    (skills / "SOURCE.md").unlink()
    (skills / "odcs-context/SKILL.md").write_text("edited here")
    assert main(["--root", str(shop.root), "check"]) == 1
    assert "odcs-context/SKILL.md is out of date" in capsys.readouterr().err
    shutil.rmtree(skills)
    assert main(["--root", str(shop.root), "check"]) == 0  # it goes without them


def test_nothing_is_written_through_a_link(shop, tmp_path) -> None:
    skill, checkout = shop.root / ".claude/skills/odcs-context", tmp_path / "checkout"
    skill.rename(checkout)
    skill.symlink_to(checkout)
    (checkout / "SKILL.md").write_text("not committed yet")
    (checkout / "draft.md").write_text("mine")
    with pytest.raises(ValueError, match="odcs-context is a link to .*checkout"):
        skills_sync.sync(shop.root, write=True)
    assert (checkout / "SKILL.md").read_text() == "not committed yet"
    assert (checkout / "draft.md").exists()


def test_the_packaged_validator_accepts_the_scaffolds_contracts(shop) -> None:
    script = shop.root / ".claude/skills/odcs-data-contracts/scripts/validate_contract.py"
    for path in (shop.root / "contracts").rglob("*.odcs.yaml"):
        done = subprocess.run(
            [sys.executable, str(script), str(path)], capture_output=True, text=True, check=False
        )
        assert done.returncode == 0, done.stdout + done.stderr


def _product_1_1(d):
    d.update(apiVersion="v1.1.0")
    d["inputPorts"].append({"name": "publisher-site"})


def test_a_product_of_odps_1_1_may_have_an_input_no_contract_describes(shop) -> None:
    file = "products/sales.odps.yaml"
    shop.edit(file, _product_1_1)
    assert load_products(shop.project, shop.tables)["sales"].inputs == {"orders": "1.0.0"}
    shop.edit(file, lambda d: d.update(apiVersion="v1.0.0"))
    with pytest.raises(ValueError, match=r"does not conform to odps-json-schema-v1\.0\.0"):
        load_products(shop.project, shop.tables)
    shop.edit(file, _product_1_1).edit(file, lambda d: d["outputPorts"][0].pop("contractId"))
    with pytest.raises(ValueError, match="output port daily-sales names no contractId"):
        load_products(shop.project, shop.tables)


def test_a_link_and_a_property_the_project_calls_metadata_are_words(shop) -> None:
    def own(d):
        d.update(custom_properties=["askedBy", "unit"], metadata_properties=["askedBy"])

    shop.edit("covenant.yaml", own)
    _on_main(shop)
    link = [{"url": "https://example.com/orders", "type": "canonical"}]
    shop.edit(RAW, lambda d: d.update(authoritativeDefinitions=link, version="1.0.1"))
    shop.edit(RAW, lambda d: custom(columns(d)["amount"], "askedBy", "the shop"))
    shop.edit("products/sales.odps.yaml", lambda d: d["inputPorts"][0].update(version="1.0.1"))
    assert check(shop.project, "main") == []
    shop.edit(RAW, lambda d: custom(columns(d)["amount"], "unit", "dollars"))
    assert any("unit" in line for line in check(shop.project, "main"))


@pytest.mark.parametrize("word", ["filter", "*"])
def test_a_word_that_covenant_reads_is_no_metadata(shop, word) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(custom_properties=[word]))
    shop.edit("covenant.yaml", lambda d: d.update(metadata_properties=[word]))
    _on_main(shop)
    with pytest.raises(ValueError, match=f"metadata_properties .* names {re.escape(word)}"):
        check(shop.project, "main")
    # Taken out again, what main said of it counts for nothing.
    shop.edit("covenant.yaml", lambda d: d.update(metadata_properties=[]))
    model = "contracts/models/int_orders.odcs.yaml"
    shop.edit(model, lambda d: custom(d["schema"][0], "filter", "status = 'x'"))
    shop.edit(model, lambda d: d.update(version="1.0.1"))
    assert any("minor" in line for line in check(shop.project, "main"))


def test_metadata_properties_count_from_the_change_after(shop) -> None:
    shop.edit("covenant.yaml", lambda d: d.update(custom_properties=["askedBy"]))
    _on_main(shop)
    shop.edit("covenant.yaml", lambda d: d.update(metadata_properties=["askedBy"]))
    shop.edit(RAW, lambda d: d.update(version="1.0.1"))
    shop.edit(RAW, lambda d: custom(columns(d)["amount"], "askedBy", "the shop"))
    assert any("askedBy" in line for line in check(shop.project, "main"))
    shop.edit("covenant.yaml", lambda d: d.update(metadata_properties=["askdBy"]))
    with pytest.raises(ValueError, match="metadata_properties names askdBy"):
        _ = shop.project
