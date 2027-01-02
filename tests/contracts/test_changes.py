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
RULES = [(r.change_class, r.pattern, r.change or "changed") for r in CONFIG.rules]
# A value before and after each kind of change; None is not there.
VALUES = {"added": (None, "x"), "removed": ("x", None), "changed": ("old", "new")}


def _concrete(pattern: str) -> str:
    """One path a pattern matches: [*] -> [x], ** -> nothing (or one step after
    a dot), * -> x."""
    p = pattern.replace("**.", "").replace("[*]", "[x]")
    return p.replace(".**", ".leaf").replace("**", "").replace("*", "x")


def _skeleton(path: str, leaf: object) -> dict[str, Any]:
    """The smallest ODCS-shaped document whose only leaf is at `path`; none without a leaf."""
    if leaf is None:
        return {}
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
        {**good, "classes": ["metadata", *rest]},
        {**good, "rules": ["metadata"]},
        {**good, "rules": [{"class": "metadata", "change": "moved", "paths": ["x"]}]},
    ):
        with pytest.raises(ChangeConfigError):
            changes.parse_config(broken)


@pytest.mark.parametrize(("change_class", "pattern", "kind"), RULES)
def test_every_rule_classifies_a_synthetic_change_as_declared(
    change_class: str, pattern: str, kind: str
) -> None:
    """No rule is dead (shadowed by an earlier rule of another class) and
    flatten reads the path the config means."""
    path = _concrete(pattern)
    old, new = VALUES[kind]
    change = classify(_skeleton(path, old), _skeleton(path, new), CONFIG)
    assert path in change.paths, change.paths
    assert change.paths[path] == change_class


@pytest.mark.parametrize("change_class", [c.name for c in CONFIG.classes])
def test_every_class_has_a_synthetic_change(change_class: str) -> None:
    paths = [(_concrete(p), kind) for c, p, kind in RULES if c == change_class]
    if change_class == CONFIG.default:
        paths.append(("schema[x].properties[y].notListedAnywhere", "changed"))
    assert paths and all(CONFIG.classify_path(p, kind) == change_class for p, kind in paths)


def test_only_metadata_needs_no_new_build() -> None:
    assert [c.name for c in CONFIG.classes if c.compatible] == ["metadata"]
    assert [c.bumps for c in CONFIG.classes if c.compatible] == [("patch",)]
    assert all("patch" not in c.bumps for c in CONFIG.classes if not c.compatible)


COLUMN = {"name": "amount", "required": True, "physicalType": "INTEGER", "unique": True}


@pytest.mark.parametrize(
    ("column", "breaks"),
    [
        (None, True),
        ({**COLUMN, "name": "total"}, True),
        ({**COLUMN, "physicalType": "BIGINT"}, True),
        ({**COLUMN, "required": False}, True),
        ({k: v for k, v in COLUMN.items() if k != "unique"}, True),
        ({k: v for k, v in COLUMN.items() if k != "required"}, True),
        ({**COLUMN, "primaryKey": False}, False),
        ({**COLUMN, "primaryKey": True}, False),
    ],
    ids=[
        "gone",
        "renamed",
        "type",
        "not required",
        "not unique",
        "requires nothing",
        "no key",
        "a key",
    ],
)
def test_what_a_reader_relied_on_and_loses_is_breaking(column, breaks) -> None:
    held = {"name": "day", "physicalType": "DATE"}
    old = {"schema": [{"name": "t", "properties": [held, COLUMN]}]}
    new = {"schema": [{"name": "t", "properties": [held, *([column] if column else [])]}]}
    assert ("breaking" in classify(old, new, CONFIG).classes) is breaks


@pytest.mark.parametrize("empty", [[], {}])
def test_a_word_that_is_given_empty_is_a_change(empty) -> None:
    """`grain: []` is one row of all; no grain is a row for each of the source's."""

    def held(*customs: dict) -> dict:
        return {"schema": [{"name": "t", "customProperties": [*customs], "properties": [COLUMN]}]}

    grain = {"property": "grain", "value": empty}
    for old, new in ((held(), held(grain)), (held(grain), held())):
        assert "rules" in classify(old, new, CONFIG).classes
    # An empty list of tags is as good as none.
    assert not classify(held(), {**held(), "tags": []}, CONFIG).classes


@pytest.mark.parametrize("promise", ["required", "unique", "primaryKey"])
def test_a_promise_that_only_warns_from_now_on_is_breaking(promise) -> None:
    def held(severity: str | None) -> dict:
        customs = [{"property": "businessName", "value": "a"}]
        if severity:
            said = {promise: {"severity": severity, "reason": "r"}}
            customs.append({"property": "promises", "value": said})
        where = {} if promise == "primaryKey" else {"customProperties": customs}
        table = {"name": "t", "properties": [COLUMN | where]}
        return {"schema": [table | ({} if where else {"customProperties": customs})]}

    assert "breaking" in classify(held(None), held("warning"), CONFIG).classes
    assert "breaking" not in classify(held("warning"), held(None), CONFIG).classes


@pytest.mark.parametrize(
    ("change_class", "old", "new", "said"),
    [
        ("metadata", "1.2.3", "1.2.3", "bump it to 1.2.4 or higher"),
        ("metadata", "1.2.3", "2.0.0", None),
        ("rules", "1.2.3", "1.2.4", "set version to 1.3.0 or higher"),
        ("rules", "1.2.3", "2.0.0", None),
        ("breaking", "1.2.3", "1.3.0", "set version to 2.0.0 or higher"),
        ("breaking", "1.2.3", "2.0.0", None),
        ("breaking", "0.2.3", "0.2.4", "set version to 0.3.0 or higher"),
        ("breaking", "0.2.3", "0.3.0", None),
        ("rules", "1.2.3", "0.9.0", "went down from 1.2.3 to 0.9.0"),
        (None, "1.2.3", "1.2.2", "went down from 1.2.3 to 1.2.2"),
        (None, "1.2.3", "2.0.0", None),
    ],
)
def test_a_bump_is_as_large_as_the_change_or_larger_and_never_down(
    change_class, old, new, said
) -> None:
    paths = {"a.path": change_class} if change_class else {}
    found = changes.problems(changes.Change("orders", old, new, paths), CONFIG)
    assert [said in line for line in found] == ([True] if said else [])


def test_the_paths_that_ask_for_the_bump_are_shown_first() -> None:
    paths = {f"words[{n}]": "metadata" for n in range(9)} | {"z.type": "breaking"}
    (said,) = changes.problems(changes.Change("orders", "1.0.0", "1.0.0", paths), CONFIG)
    assert "changed (z.type (breaking), " in said and "and 2 more" in said


def test_an_empty_list_is_no_list() -> None:
    """The first quality rule of a table changes only that rule's paths."""
    old = {"schema": [{"name": "t", "quality": []}]}
    new = {"schema": [{"name": "t", "quality": [{"name": "q", "mustBe": 0}]}]}
    assert classify(old, new, CONFIG).classes == {"rules"}


def test_the_words_of_an_enum_value_are_metadata_and_the_value_is_not() -> None:
    def table(*enum):
        return {"schema": [{"name": "t", "properties": [{"name": "c", "enum": list(enum)}]}]}

    old = table({"value": "a", "label": "A"}, {"value": "b", "description": "B"})
    worded = table({"value": "b", "description": "second"}, {"value": "a", "label": "first"})
    assert classify(old, worded, CONFIG).classes == {"metadata"}
    assert "schema" in classify(old, table({"value": "a", "label": "A"}), CONFIG).classes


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


def _own_classes(shop) -> None:
    """The project's own change classes, by which every change is one of words."""
    held = yaml.safe_load(changes.PACKAGED.read_text())
    held["rules"] = [{"class": "metadata", "paths": ["**"]}]
    shop.write(changes.CONFIG, yaml.safe_dump(held, sort_keys=False))


@pytest.mark.parametrize("there_before", [False, True])
def test_a_change_is_judged_by_the_classes_it_found_too(committed, there_before) -> None:
    shop = committed
    if there_before:
        shop.write(changes.CONFIG, changes.PACKAGED.read_text())
        git(shop.root, "add", ".")
        git(shop.root, "commit", "-q", "-m", "a copy of the classes")
    _own_classes(shop)
    shop.edit(RAW, lambda d: d["schema"][0]["properties"][0].update(physicalType="BLOB"))
    shop.edit(RAW, lambda d: d.update(version="1.0.1"))
    assert any("set version to 2.0.0" in line for line in check(shop.project, "HEAD"))


def test_a_contract_new_since_the_base_needs_no_bump(shop) -> None:
    git(shop.root, "init", "-q", "-b", "main")
    git(shop.root, "add", "covenant.yaml")
    git(shop.root, "commit", "-q", "-m", "before there were contracts")
    assert check(shop.project, "HEAD") == []


@pytest.mark.parametrize("at", ["table", "column", "inner"])
def test_other_names_alone_are_words_for_people(at) -> None:
    """The synthetic changes build a path from a pattern; this reads the paths of a real one,
    where a synonym is an item without a name."""

    def contract(*names: str) -> dict:
        inner = {"name": "city", "physicalType": "VARCHAR"}
        column = {"name": "place", "items": {"properties": [inner]}}
        table = {"name": "t", "properties": [column]}
        given = {"table": table, "column": column, "inner": inner}[at]
        given["synonyms"] = [{"synonym": name} for name in names]
        return {"schema": [table]}

    for old, new in ((contract(), contract("town")), (contract("town"), contract("city", "town"))):
        assert classify(old, new, CONFIG).classes == {"metadata"}
