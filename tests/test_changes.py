"""How a change to a contract is classified. Nothing lists a class or a rule by hand: the tests
run over every one in change_classes.yaml.

From QuantFlux's test_contract_changes.py, ported from health-data-registry's.
"""

import json
import re
from typing import Any

import pytest
import yaml
from conftest import git

from covenant import changes
from covenant.changes import ChangeConfigError, classify, load_config
from covenant.versions import check

RAW = "contracts/orders.odcs.yaml"
CONFIG = load_config(changes.PACKAGED.parent)  # no copy of its own there: the packaged classes
RULES = [(r.change_class, r.pattern) for r in CONFIG.rules]


def _concrete(pattern: str) -> str:
    """One path a pattern matches: [*] -> [x], ** -> nothing (or one step after
    a dot), * -> x."""
    p = pattern.replace("**.", "").replace("[*]", "[x]")
    return p.replace(".**", ".leaf").replace("**", "").replace("*", "x")


def _skeleton(path: str, leaf: object) -> dict[str, Any]:
    """The smallest ODCS-shaped document whose only leaf is at `path`."""
    steps = re.findall(r"([^.\[\]]+)|\[([^\]]*)\]", path)
    root: dict[str, Any] = {}
    node: Any = root
    for i, (key, item) in enumerate(steps):
        last = i == len(steps) - 1
        if not key:
            entry: dict[str, Any] = {"name": item}
            node.append(entry)
            node = entry
            if last:
                entry["value"] = leaf
        elif last:
            node[key] = leaf
        else:
            node[key] = [] if steps[i + 1][1] else {}
            node = node[key]
    return root


def test_the_config_is_strict_and_fails_safe() -> None:
    assert not CONFIG.get(CONFIG.default).compatible
    good = yaml.safe_load(changes.PACKAGED.read_text())
    first, rest = good["classes"][0], good["classes"][1:]
    for broken in (
        {**good, "version": 2},
        # a default that is compatible would let an unknown path through
        {**good, "default": "metadata"},
        {**good, "rules": [{"class": "nonsense", "paths": ["x"]}]},
        {**good, "rules": [{"class": "metadata", "paths": []}]},
        {**good, "classes": [{**first, "bumps": ["tiny"]}, *rest]},
        {**good, "classes": [{**first, "description": ""}, *rest]},
    ):
        with pytest.raises(ChangeConfigError):
            changes.parse_config(broken)


@pytest.mark.parametrize(("change_class", "pattern"), RULES)
def test_every_rule_classifies_a_synthetic_change_as_declared(
    change_class: str, pattern: str
) -> None:
    """No rule is dead (shadowed by an earlier rule of another class) and
    flatten reads the path the config means."""
    path = _concrete(pattern)
    change = classify(_skeleton(path, "old"), _skeleton(path, "new"), CONFIG)
    assert list(change.paths) == [path], change.paths
    assert change.paths[path] == change_class


@pytest.mark.parametrize("change_class", [c.name for c in CONFIG.classes])
def test_every_class_has_a_synthetic_change(change_class: str) -> None:
    paths = [_concrete(p) for c, p in RULES if c == change_class]
    if change_class == CONFIG.default:
        paths.append("schema[x].properties[y].notListedAnywhere")
    assert paths and all(CONFIG.classify_path(p) == change_class for p in paths)


def test_only_metadata_needs_no_new_build() -> None:
    assert [c.name for c in CONFIG.classes if c.compatible] == ["metadata"]
    assert [c.bumps for c in CONFIG.classes if c.compatible] == [("patch",)]
    assert all("patch" not in c.bumps for c in CONFIG.classes if not c.compatible)


def test_an_empty_list_is_no_list() -> None:
    """The first quality rule of a table changes only that rule's paths."""
    old = {"schema": [{"name": "t", "quality": []}]}
    new = {"schema": [{"name": "t", "quality": [{"name": "q", "mustBe": 0}]}]}
    assert classify(old, new, CONFIG).classes == {"rules"}


def test_flatten_names_list_items_so_reordering_is_no_change(shop) -> None:
    doc = yaml.safe_load((shop.root / RAW).read_text())
    turned = json.loads(json.dumps(doc))
    turned["schema"][0]["properties"].reverse()
    assert not classify(doc, turned, CONFIG).paths
    column = "schema[orders].properties[ordered_on]"
    assert changes.flatten(doc)[f"{column}.customProperties[sourceField].value"] == "order_date"


@pytest.fixture
def committed(shop):
    """The shop as the first commit of a branch called main."""
    git(shop.root, "init", "-q", "-b", "main")
    git(shop.root, "add", ".")
    git(shop.root, "commit", "-q", "-m", "base")
    return shop


def test_the_check_compares_with_the_merge_base_not_the_tip(committed) -> None:
    shop = committed
    git(shop.root, "checkout", "-q", "-b", "side")
    shop.edit(RAW, lambda d: d["description"].update(purpose="Reworded."))
    git(shop.root, "commit", "-q", "-am", "reworded on the side branch")
    git(shop.root, "checkout", "-q", "main")
    (shop.root / "note.txt").write_text("unrelated\n")
    git(shop.root, "add", "-A")
    git(shop.root, "commit", "-q", "-m", "main moved on")
    # the side branch's change is not this tree's, whatever the other tip holds
    assert check(shop.project, "side") == []


def test_taking_in_main_is_not_blamed_for_what_main_changed(committed) -> None:
    shop = committed
    git(shop.root, "branch", "side")
    shop.edit(RAW, lambda d: d["description"].update(purpose="Reworded."))
    git(shop.root, "commit", "-q", "-am", "reworded on main, as nothing stopped it")
    git(shop.root, "checkout", "-q", "side")
    (shop.root / "note.txt").write_text("unrelated\n")
    git(shop.root, "add", "-A")
    git(shop.root, "commit", "-q", "-m", "a change of its own")
    git(shop.root, "merge", "-q", "--no-commit", "--no-ff", "main")
    assert check(shop.project, "main") == []
    shop.edit("contracts/models/int_orders.odcs.yaml", lambda d: d.update(name="Renamed"))
    (told,) = check(shop.project, "main")  # what the merge itself changes still counts
    assert told.startswith("int_orders")


def test_a_contract_new_since_the_base_needs_no_bump(shop) -> None:
    git(shop.root, "init", "-q", "-b", "main")
    git(shop.root, "add", "covenant.yaml")
    git(shop.root, "commit", "-q", "-m", "before there were contracts")
    assert check(shop.project, "HEAD") == []
