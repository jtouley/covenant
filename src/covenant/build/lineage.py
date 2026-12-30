"""Which contracts changed how a served table is made, from dbt's own record of two builds.

A table holds other values than before because its contracts now say so, or because a publisher
restated a file. The first is what the owner asked for and the second is what the gate is there to
stop, so an edited contract explains the values of a table only when

    the table is built from the contract's own, itself included, and
    the edit changed how that one is made: its SQL as dbt ran it, macros and settings filled in,
    or the fields it reads of its source.

Other words, another version, another rule or another comment in the SQL change neither. Nor does
what dbt fills in anew each time, such as the folder of a build, a time or a variable that was
given to one build, or the build's own id: the SQL then runs otherwise though nobody wrote it
otherwise. An environment
variable is such a one too, since a job may set another date in it each day.
Hand-written SQL is read as generated SQL is. A model that no contract names counts as part of the
ones that read it.
"""

import json
import re
from collections.abc import Collection, Mapping
from functools import cache
from pathlib import Path
from typing import Any

import duckdb

from covenant.sqltext import uncommented

# Of what a generated source says of itself, all but this decides what is read.
VERSION = "contract_version"

# A build's own folder in a text of its SQL: another one in each build and on each machine.
BUILD_FOLDER = re.compile(r"""^(['"]).*/builds/build-[0-9a-f]{64}(\.rebuild)?(?=/)""", re.DOTALL)
# A build's id in such a text, as a model that writes it into its rows has it.
BUILD_ID = re.compile("build-[0-9a-f]{64}")
# How one model is made, piece by piece, each as dbt ran it and as it was written, and the
# contracts' models it is built from.
Made = tuple[dict[str, tuple[Any, Any]], frozenset[str]]


def tokens(sql: str) -> list[tuple[duckdb.token_type, str]]:
    """Each word, text and comment of a query, as DuckDB takes it apart."""
    text, found = sql.encode(), duckdb.tokenize(sql)  # which counts in bytes
    ends = [start for start, _ in found[1:]] + [len(text)]
    # An empty text has no words.
    return [
        (kind, text[start:end].decode().strip())
        for (start, kind), end in zip(found, ends, strict=False)
    ]


def _said(sql: str) -> list[str]:
    """What a query says, word by word, without its comments and its layout."""
    words = []
    for kind, word in tokens(sql):
        if kind != duckdb.token_type.comment:
            word = BUILD_ID.sub("", BUILD_FOLDER.sub(r"\1", word))
            words.append(word if kind == duckdb.token_type.string_const else word.lower())
    return words


def called(node: Mapping[str, Any], macros: Mapping[str, Any]) -> set[str]:
    """The macros that a node calls, itself or in another macro, as dbt's manifest has them."""
    found: set[str] = set()
    todo = [node]
    while todo:
        for uid in (todo.pop().get("depends_on") or {}).get("macros") or []:
            if uid in macros and uid not in found:
                found.add(uid)
                todo.append(macros[uid])
    return found


def _written(node: Mapping[str, Any], macros: Mapping[str, Any]) -> dict[str, list[str]]:
    """What people or covenant wrote of a model: its file, and each macro that it calls."""
    texts = {uid: macros[uid].get("macro_sql") for uid in called(node, macros)}
    texts[""] = node.get("raw_code")
    return {uid: uncommented(str(text or "")).split() for uid, text in texts.items()}


def _own(node: Mapping[str, Any], macros: Mapping[str, Any]) -> tuple[Any, Any]:
    if node.get("resource_type") == "source":
        fields = {k: value for k, value in (node.get("meta") or {}).items() if k != VERSION}
        return fields, fields
    # A seed has no SQL: its rows are data, and other data explains nothing.
    ran = _said(node.get("compiled_code") or node.get("raw_code") or "")
    return ran, _written(node, macros)


def _made(target: Path, models: Collection[str]) -> dict[str, Made]:
    """Each of these models in the dbt run in `target`; none where its record cannot be read."""
    try:
        record = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    parts = ("nodes", "sources", "parent_map", "macros")
    models_and_seeds, sources, parents, macros = (record.get(part) or {} for part in parts)
    nodes = {**models_and_seeds, **sources}
    named = {
        uid: node["name"]
        for uid, node in nodes.items()
        if node.get("resource_type") == "model" and node["name"] in models
    }

    @cache
    def made(uid: str) -> Made:
        how = {uid: _own(nodes.get(uid) or {}, macros)}
        above = {named[uid]} if uid in named else set()
        for parent in parents.get(uid) or []:
            pieces, higher = made(parent)
            above |= higher
            how |= {} if parent in named else pieces
        return how, frozenset(above)

    return {name: made(uid) for uid, name in named.items()}


def _otherwise(before: Made, after: Made, settings_too: bool) -> bool:
    """Whether a model is made in another way: a piece came or went, or one ran otherwise and was
    written otherwise, or its project's settings were."""
    (old, _), (new, _) = before, after
    return old.keys() != new.keys() or any(
        old[uid][0] != new[uid][0] and (settings_too or old[uid][1] != new[uid][1]) for uid in old
    )


def explained(
    old: Path,
    new: Path,
    models: Collection[str],
    edited: Mapping[str, str],
    *,
    refilled: Collection[str] = (),
    settings_too: bool = False,
) -> dict[str, list[str]]:
    """The contracts that changed how each model is made, between the dbt runs in `old` and `new`.
    `models` are those a contract names, `edited` the model of each contract that is new or was
    edited, with the contract's name. `refilled` are those of them that read another file of the
    project's own (seeds.py), which their SQL only names. `settings_too` says that the project's
    settings changed as well, which the SQL may be filled in with. Without both records nothing is
    explained."""
    before, after = _made(old, models), _made(new, models)
    if not before or not after:
        return {}
    nothing: Made = ({}, frozenset())
    otherwise = {
        name
        for name in edited
        if name in refilled
        or _otherwise(before.get(name, nothing), after.get(name, nothing), settings_too)
    }
    found = {name: otherwise & (after[name][1] | before.get(name, nothing)[1]) for name in after}
    return {name: sorted(edited[one] for one in by) for name, by in found.items() if by}
