"""Contract changes carry the version bump they need, products name versions that exist, and the
packaged skills are the ones a project holds. Cases from QuantFlux's tests."""

import subprocess
import sys

import pytest
from conftest import columns, git

from covenant import changes, contracts, skills_sync
from covenant.changes import ChangeConfigError, classify, load_config
from covenant.products import load_products
from covenant.versions import _glob, check

RAW, MART = "contracts/orders.odcs.yaml", "contracts/models/fct_daily_sales.odcs.yaml"


@pytest.fixture
def tracked(shop):
    git(shop.root, "init", "-b", "main")
    git(shop.root, "add", ".")
    git(shop.root, "commit", "-m", "base")
    return shop


def bump(version):
    return lambda d: d.update(version=version)


def test_an_unchanged_project_passes(tracked) -> None:
    assert check(tracked.project, "main") == []


@pytest.mark.parametrize(
    ("change", "enough", "too_small"),
    [
        (lambda d: d["description"].update(usage="Other words."), "1.0.1", None),
        (lambda d: columns(d)["sales"].update(logicalTypeOptions={"minimum": 0}), "1.1.0", "1.0.1"),
        (lambda d: columns(d)["sales"].update(physicalType="DECIMAL(20, 2)"), "1.1.0", "1.0.1"),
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


def test_a_product_that_names_an_old_version_is_found(tracked) -> None:
    tracked.edit(MART, lambda d: d.update(version="2.0.0"))
    assert any("do not load" in line for line in check(tracked.project, "main"))


def test_a_deleted_or_renamed_contract_is_found(tracked) -> None:
    path = tracked.root / MART
    path.rename(path.with_name("other.odcs.yaml"))
    assert any("was renamed from" in line for line in check(tracked.project, "main"))
    path.with_name("other.odcs.yaml").unlink()
    assert any("was deleted" in line for line in check(tracked.project, "main"))


def test_a_contract_new_since_the_base_needs_no_bump(tracked) -> None:
    text = (tracked.root / "contracts/orders.odcs.yaml").read_text()
    (tracked.root / "contracts/returns.odcs.yaml").write_text(
        text.replace("id: orders", "id: returns")
        .replace("name: orders\n", "name: returns\n")
        .replace("physicalName: orders", "physicalName: returns")
    )
    assert "returns" in tracked.tables
    assert check(tracked.project, "main") == []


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


def test_skills_are_the_packaged_ones_and_a_projects_own_are_left_alone(shop) -> None:
    project = shop.project
    assert skills_sync.sync(project, write=False) == []
    shop.write(".claude/skills/mine/SKILL.md", "my own")
    skill = shop.root / ".claude/skills/odcs-context/SKILL.md"
    skill.write_text("edited here")
    assert skills_sync.sync(project, write=False) == [".claude/skills/odcs-context/SKILL.md"]
    skills_sync.sync(project, write=True)
    assert skills_sync.sync(project, write=False) == []
    assert (shop.root / ".claude/skills/mine/SKILL.md").read_text() == "my own"


def test_the_packaged_validator_accepts_the_scaffolds_contracts(shop) -> None:
    script = shop.root / ".claude/skills/odcs-data-contracts/scripts/validate_contract.py"
    for path in (shop.root / "contracts").rglob("*.odcs.yaml"):
        done = subprocess.run(
            [sys.executable, str(script), str(path)], capture_output=True, text=True, check=False
        )
        assert done.returncode == 0, done.stdout + done.stderr
