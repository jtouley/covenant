"""Whether each name that a reader may use is declared, and stands for one thing.

For contracts of ODCS v3.2.0 or newer, where `synonyms` is a field:

- a table that is served or has a `context`, its own or its contract's, and a column with
  semanticType `measure` or `dimension` need the field. `synonyms: []` says that someone asked and
  there are none;
- one name is not given to two tables, or to two columns of one table;
- a synonym says something that the thing's own name does not.

Nothing here judges whether a synonym is a good one. Without a setting, a finding is an error in a
contract that is new or says something else than where the branch started, and a warning in the
rest. covenant.yaml may say otherwise, as of the other kinds under `levels`:

    sql: {levels: {synonyms: error}}

`warn`, `error` and `{warn_until: <date>}` mean what they mean there; `error_if_changed` is what
holds without a setting. The findings follow from the files and the base commit alone.
"""

import datetime as dt
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

from covenant.contracts import Tables
from covenant.names import Thing, key, things
from covenant.project import IF_CHANGED, Project
from covenant.versions import GitError, git, new_or_changed

_FIELD_SINCE = (3, 2, 0)
_GIVE = "Give synonyms: the other names people use for it, or synonyms: [] if there are none"


@dataclass(frozen=True)
class Found:
    line: str
    files: frozenset[Path]  # the contracts it is about


def _has_the_field(thing: Thing) -> bool:
    version = str(thing.table.contract["apiVersion"]).removeprefix("v")
    return tuple(map(int, version.split("."))) >= _FIELD_SINCE


def _without_the_field(thing: Thing) -> str | None:
    """What lacks the field and needs it, as a message says it."""
    if "synonyms" in thing.doc:
        return None
    if thing.column:
        semantic = thing.doc.get("semanticType")
        return f"a {semantic} without a" if semantic in ("measure", "dimension") else None
    if thing.table.is_served:
        return "a served table and no"
    asked = "context" in thing.doc or "context" in thing.table.contract
    return "a table with a context and no" if asked else None


def _said(thing: Thing, line: str) -> Found:
    return Found(f"{thing.place}: {line}", frozenset([thing.table.path]))


def _missing(thing: Thing) -> Iterator[Found]:
    if what := _without_the_field(thing):
        yield _said(thing, f"{what} synonyms field. {_GIVE}")


def _repeating(thing: Thing) -> Iterator[Found]:
    seen: set[tuple[str, str]] = set()
    for name, locale in thing.synonyms:
        if key(name) == key(thing.name):
            yield _said(
                thing, f"the synonym {name!r} is its own name and adds nothing; take it out"
            )
        elif (key(name), locale) in seen:
            yield _said(thing, f"synonyms lists {name!r} twice; leave one")
        seen.add((key(name), locale))


def _claims(thing: Thing) -> dict[str, str]:
    """Each name of a thing, by what it is compared by, with how the contract gives it."""
    given = {key(name): f"its synonym {name!r}" for name, _ in thing.synonyms}
    return given | {key(thing.name): f"its own name {thing.name!r}"}


def _clashing(listed: Iterable[Thing]) -> Iterator[Found]:
    held: dict[tuple[tuple[str, ...], str], list[tuple[Thing, str]]] = {}
    for thing in listed:
        for name, how in _claims(thing).items():
            if name:
                held.setdefault((thing.among, name), []).append((thing, how))
    for (among, _), claims in held.items():
        # Two own names alone are two names that the contracts give, not one given twice.
        if len(claims) > 1 and any(how.startswith("its synonym") for _, how in claims):
            where = " and ".join(f"{thing.place} ({how})" for thing, how in claims)
            yield Found(
                f"{where}: one name for two {'columns' if among else 'tables'}. Keep it on one",
                frozenset(thing.table.path for thing, _ in claims),
            )


def not_looked_at(tables: Tables) -> str | None:
    """What of the served tables this check asks nothing of, so that a pass is not taken for
    more than it is."""
    served = [t for t in tables.values() if t.is_served and not t.is_earlier]
    older = [t for t in served if not _has_the_field(Thing(t, t.doc))]
    columns = [
        thing
        for thing in things(tables)
        if thing.table.is_served
        and thing.column == str(thing.doc.get("name"))
        and _has_the_field(thing)
    ]
    unmarked = [c for c in columns if "semanticType" not in c.doc]
    said = []
    if unmarked:
        said.append(
            f"{len(unmarked)} of {len(columns)} served columns of contracts from ODCS v3.2.0 have "
            "no semanticType, so they are not asked for synonyms"
        )
    if older:
        said.append(
            f"{len(older)} of {len(served)} served tables are of a contract older than ODCS "
            "v3.2.0, which has no synonyms"
        )
    return f"Synonyms: {'; '.join(said)}" if said else None


def found(tables: Tables) -> list[Found]:
    listed = [thing for thing in things(tables) if _has_the_field(thing)]
    each = [one for thing in listed for check in (_missing, _repeating) for one in check(thing)]
    return each + list(_clashing(listed))


def _one_commit_deep(root: Path, base: str) -> bool:
    """Whether the base is this commit only because the checkout holds no other, as CI's does
    unless told otherwise: every contract would then look as old as main."""
    shallow = git(root, "rev-parse", "--is-shallow-repository").strip()
    if shallow != b"true" or git(root, "rev-parse", "HEAD").decode().strip() != base:
        return False
    return len(git(root, "rev-list", "--max-count=2", "HEAD").split()) == 1


def _new_or_changed(project: Project) -> set[Path]:
    """The contracts that count as new or changed; a ValueError where that can't be told."""
    from covenant.lint.base import merge_base_or_none

    base = merge_base_or_none(project.root)
    if base is None:
        raise ValueError("there is no commit to compare with (no Git checkout, or no commit yet)")
    if _one_commit_deep(project.root, base):
        raise ValueError(
            "this checkout is one commit deep. Fetch the history (git fetch --unshallow), or set "
            "COVENANT_BASE to the commit this change started from"
        )
    return new_or_changed(project, base)


def _by_change(project: Project, listed: list[Found]) -> tuple[list[str], list[str]]:
    # The base is read only where there is something to weigh.
    if not listed:
        return [], []
    try:
        changed = _new_or_changed(project)
    except (GitError, OSError, ValueError) as exc:
        why = (
            f"synonyms: can't tell which contracts are new or changed, so the findings below are "
            f"not weighed and the check fails: {exc}"
        )
        return [why], [one.line for one in listed]
    refused = [one.line for one in listed if one.files & changed]
    return refused, [one.line for one in listed if not one.files & changed]


def told(project: Project, tables: Tables) -> tuple[list[str], list[str]]:
    """What is refused, and what is only a warning."""
    rules = project.config.sql
    if rules.levels.get("synonyms", IF_CHANGED) == IF_CHANGED:
        return _by_change(project, found(tables))
    listed = [one.line for one in found(tables)]
    return ([], listed) if rules.warns("synonyms", dt.date.today()) else (listed, [])
