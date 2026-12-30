"""Classify a contract change by change_classes.yaml.

The classes and the ODCS
paths that belong to each are config (the file's header explains the format);
this module only applies it and reads no git:

    flatten    an ODCS document as {path: leaf value}; list items are named by
               their name, id or property key, so reordering a list is no change
    classify   the changed paths between two versions of a contract, each with
               the class its first matching rule gives, or the config's default.
               A rule may be for one kind of change: a value taken away, or one
               that is another
    problems   what is wrong with one contract's change and its version bump

versions.py runs it on every contract changed since a base commit.

From QuantFlux's contract_changes.py, itself ported from health-data-registry's.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from covenant.project import parse_yaml

CONFIG = Path("contracts/_change_classes.yaml")
LEVELS = ("patch", "minor", "major")
KINDS = ("added", "removed", "changed")
# The version itself is the bump, never a change to classify.
IGNORED = frozenset({"version"})
_KEYS = ("name", "id", "property", "value")
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class ChangeConfigError(ValueError):
    """The config is missing or malformed; nothing is classified."""


@dataclass(frozen=True)
class ChangeClass:
    name: str
    bumps: tuple[str, ...]
    compatible: bool
    description: str


@dataclass(frozen=True)
class Rule:
    change_class: str
    pattern: str
    regex: re.Pattern[str]
    change: str | None = None  # one of KINDS; None is any


@dataclass(frozen=True)
class ChangeConfig:
    classes: tuple[ChangeClass, ...]  # least severe first
    rules: tuple[Rule, ...]
    default: str

    def get(self, name: str) -> ChangeClass:
        for c in self.classes:
            if c.name == name:
                return c
        known = ", ".join(c.name for c in self.classes)
        raise ChangeConfigError(f"unknown change class {name!r}; {CONFIG} declares {known}")

    def severity(self, name: str) -> int:
        return [c.name for c in self.classes].index(self.get(name).name)

    def classify_path(self, path: str, kind: str) -> str:
        for rule in self.rules:
            if rule.change in (None, kind) and rule.regex.fullmatch(path):
                return rule.change_class
        return self.default


def pattern_regex(pattern: str) -> re.Pattern[str]:
    """`**.` matches any prefix (or none), `**` anything, `*` within one step,
    `[*]` any one list item; everything else is literal."""
    tokens = (
        ("**.", r"(?:.*\.)?"),
        ("**", ".*"),
        ("[*]", r"\[[^\]]*\]"),
        ("*", r"[^.\[\]]*"),
    )
    out: list[str] = []
    i = 0
    while i < len(pattern):
        for token, regex in tokens:
            if pattern.startswith(token, i):
                out.append(regex)
                i += len(token)
                break
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def _parse_class(c: Any) -> ChangeClass:
    if not isinstance(c, Mapping):
        raise ChangeConfigError(f"{CONFIG}: class {c!r} needs a name, bumps and a description")
    name = str(c.get("name") or "")
    bumps = tuple(str(b) for b in c.get("bumps") or [])
    if not name or not bumps or not set(bumps) <= set(LEVELS):
        raise ChangeConfigError(
            f"{CONFIG}: class {name!r} needs a name and bumps from {', '.join(LEVELS)}"
        )
    description = str(c.get("description") or "").strip()
    if not isinstance(c.get("compatible"), bool) or not description:
        raise ChangeConfigError(
            f"{CONFIG}: class {name!r} needs compatible: true|false and a description"
        )
    return ChangeClass(name, bumps, bool(c["compatible"]), description)


def _parse_rules(doc: Mapping[str, Any], names: set[str]) -> list[Rule]:
    rules: list[Rule] = []
    for r in doc.get("rules") or []:
        if not isinstance(r, Mapping):
            raise ChangeConfigError(f"{CONFIG}: rule {r!r} needs a class and paths")
        cls = str(r.get("class") or "")
        if cls not in names:
            raise ChangeConfigError(f"{CONFIG}: a rule names unknown class {cls!r}")
        paths = r.get("paths") or []
        if not paths:
            raise ChangeConfigError(f"{CONFIG}: the {cls} rule lists no paths")
        change = r.get("change")
        if change not in (None, *KINDS):
            raise ChangeConfigError(
                f"{CONFIG}: a {cls} rule is for change {change!r}; it is one of {', '.join(KINDS)}"
            )
        rules.extend(Rule(cls, str(p), pattern_regex(str(p)), change) for p in paths)
    return rules


def parse_config(doc: Any) -> ChangeConfig:
    """The config, checked strictly: a malformed file refuses everything."""
    if not isinstance(doc, Mapping) or doc.get("version") != 1:
        raise ChangeConfigError(f"{CONFIG}: expected a mapping with version: 1")
    classes = [_parse_class(c) for c in doc.get("classes") or []]
    names = {c.name for c in classes}
    if len(names) != len(classes) or not classes:
        raise ChangeConfigError(f"{CONFIG}: classes must be listed once each")
    default = str(doc.get("default") or "")
    if default not in names or any(c.compatible for c in classes if c.name == default):
        raise ChangeConfigError(
            f"{CONFIG}: default must name a class that is not compatible (fail safe)"
        )
    return ChangeConfig(tuple(classes), tuple(_parse_rules(doc, names)), default)


PACKAGED = Path(__file__).parent / "change_classes.yaml"


def load_config(root: Path) -> ChangeConfig:
    """The project's own classes, else the packaged ones."""
    path = root / CONFIG if (root / CONFIG).is_file() else PACKAGED
    try:
        doc = parse_yaml(path.read_text(encoding="utf-8"), path)
    except (OSError, ValueError) as e:
        raise ChangeConfigError(f"{CONFIG} can't be read ({e}); nothing is classified") from e
    return parse_config(doc)


def with_metadata(config: ChangeConfig, properties: Iterable[str]) -> ChangeConfig:
    """The classes, where a change to one of these customProperties of the project's own asks for no
    more than its metadata does."""
    name = next((c.name for c in config.classes if c.compatible), config.default)
    paths = [f"**customProperties[{p}].**" for p in properties]
    own = tuple(Rule(name, path, pattern_regex(path)) for path in paths)
    return replace(config, rules=(*own, *config.rules))


def _item_names(node: list[Any]) -> list[str] | None:
    """The key that names each item of a list of mappings, when all differ."""
    for key in _KEYS:
        names = [i.get(key) for i in node]
        if all(isinstance(n, str) and n for n in names) and len(set(names)) == len(names):
            return names
    return None


def flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    """{ODCS path: leaf}. Lists of mappings are keyed by name, id, property
    or value when each item has a distinct one. In a custom property an empty list or mapping says
    something, as `grain: []` does, and is a leaf; elsewhere it is as good as not there, for its
    first item changes only that item."""
    if isinstance(node, Mapping):
        parts = [(f"{prefix}.{name}" if prefix else str(name), v) for name, v in node.items()]
    elif isinstance(node, list) and all(isinstance(item, Mapping) for item in node):
        names = _item_names(node) or range(len(node))
        parts = [(f"{prefix}[{name}]", item) for item, name in zip(node, names, strict=True)]
    else:
        return {prefix: node}
    if not parts and "customProperties[" in prefix:
        return {prefix: node}
    return {path: leaf for name, part in parts for path, leaf in flatten(part, name).items()}


@dataclass(frozen=True)
class Change:
    contract_id: str
    old_version: str
    new_version: str
    paths: Mapping[str, str]  # changed path -> class

    @property
    def classes(self) -> frozenset[str]:
        return frozenset(self.paths.values())


def _kind(old: Any, new: Any) -> str:
    """What became of a value. `false` is as good as not there: a column set to `required: false`
    is no longer required, and one that gets `primaryKey: false` loses no key."""
    was, stays = (value is not None and value is not False for value in (old, new))
    if was == stays:
        return "changed"
    return "removed" if was else "added"


def classify(old: Mapping[str, Any], new: Mapping[str, Any], config: ChangeConfig) -> Change:
    a, b = flatten(old), flatten(new)
    changed = sorted(
        p for p in a.keys() | b.keys() if p not in IGNORED and a.get(p, ...) != b.get(p, ...)
    )
    return Change(
        contract_id=str(new.get("id") or old.get("id") or ""),
        old_version=str(old.get("version") or ""),
        new_version=str(new.get("version") or ""),
        paths={p: config.classify_path(p, _kind(a.get(p), b.get(p))) for p in changed},
    )


def semver(version: str) -> tuple[int, int, int]:
    m = _SEMVER.fullmatch(version)
    if not m:
        raise ValueError(f"version {version!r} is not MAJOR.MINOR.PATCH")
    return int(m[1]), int(m[2]), int(m[3])


def bump_level(old: str, new: str) -> str | None:
    """'patch', 'minor' or 'major' for a higher version; None when it did not go up."""
    a, b = semver(old), semver(new)
    if b <= a:
        return None
    if b[0] != a[0]:
        return "major"
    return "minor" if b[1] != a[1] else "patch"


def least_level(old: str, change_class: ChangeClass) -> str:
    """The smallest bump a class allows. Before 1.0.0 a version promises less: there, as SemVer
    has it, a minor bump does for a major one."""
    level = min(change_class.bumps, key=LEVELS.index)
    return "minor" if level == "major" and semver(old)[0] == 0 else level


def smallest_bump(old: str, level: str) -> str:
    """The smallest version above `old` with a bump of `level`."""
    major, minor, patch = semver(old)
    return {
        "patch": f"{major}.{minor}.{patch + 1}",
        "minor": f"{major}.{minor + 1}.0",
        "major": f"{major + 1}.0.0",
    }[level]


def most_severe(change: Change, config: ChangeConfig) -> ChangeClass | None:
    if not change.classes:
        return None
    return config.get(max(change.classes, key=config.severity))


def problems(change: Change, config: ChangeConfig) -> list[str]:
    """What is wrong with one contract's change, in plain words; [] when it may
    merge. A larger bump than the change needs is the owner's to choose."""
    worst = most_severe(change, config)
    cid, old, new = change.contract_id, change.old_version, change.new_version
    if worst is None and old == new:
        return []
    try:
        level = bump_level(old, new)
        needed = least_level(old, worst) if worst else "patch"
    except ValueError as e:
        return [f"{cid}: {e}"]
    suggested = smallest_bump(old, needed)
    if level is None and old != new:
        return [
            f"{cid}: its version went down from {old} to {new}, and a version is used once; "
            f"set it to {suggested} or higher"
        ]
    if worst is None:
        return []
    # The paths that ask for the bump come first.
    paths = sorted(change.paths.items(), key=lambda path: -config.severity(path[1]))
    shown = ", ".join(f"{p} ({c})" for p, c in paths[:8])
    more = f" and {len(change.paths) - 8} more" if len(change.paths) > 8 else ""
    if level is None:
        return [
            f"{cid}: the contract changed ({shown}{more}) but its version is still {old}; "
            f"bump it to {suggested} or higher (a {worst.name} change needs a {needed} bump)"
        ]
    if LEVELS.index(level) < LEVELS.index(needed):
        return [
            f"{cid}: a {worst.name} change ({shown}{more}) needs a {needed} bump, "
            f"but {old} -> {new} is a {level} bump; set version to {suggested} or higher"
        ]
    return []
