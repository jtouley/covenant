"""Which contracts changed how a served table is made, from dbt's own record of two builds.

A table holds other values than before because its contracts now say so, or because a publisher
restated a file. The first is what the owner asked for and the second is what the gate is there to
stop, so an edited contract explains the values of a table only when

    the table is built from the contract's own, itself included, and
    the edit changed how that one is made: its SQL as dbt ran it, macros and variables filled in,
    or the fields it reads of its source.

Other words, another version, another rule or another comment in the SQL change neither.
Hand-written SQL is read as generated SQL is. A model that no contract names counts as part of the
ones that read it.
"""

import json
from collections.abc import Collection, Mapping
from functools import cache
from pathlib import Path
from typing import Any

import duckdb

# Of what a generated source says of itself, all but this decides what is read.
VERSION = "contract_version"

# How one model is made, piece by piece, and the contracts' models it is built from.
Made = tuple[dict[str, Any], frozenset[str]]


def _said(sql: str) -> list[str]:
    """What a query says, word by word, without its comments and its layout."""
    text, found = sql.encode(), duckdb.tokenize(sql)  # which counts in bytes
    ends = [start for start, _ in found[1:]] + [len(text)]
    words = []
    for (start, kind), end in zip(found, ends, strict=False):  # an empty text has no words
        word = text[start:end].decode().strip()
        if kind != duckdb.token_type.comment:
            words.append(word if kind == duckdb.token_type.string_const else word.lower())
    return words


def _own(node: Mapping[str, Any]) -> Any:
    if node.get("resource_type") == "source":
        return {key: value for key, value in (node.get("meta") or {}).items() if key != VERSION}
    # A seed has no SQL: its rows are data, and other data explains nothing.
    return _said(node.get("compiled_code") or node.get("raw_code") or "")


def _made(target: Path, models: Collection[str]) -> dict[str, Made]:
    """Each of these models in the dbt run in `target`; none where its record cannot be read."""
    try:
        record = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    nodes = {**(record.get("nodes") or {}), **(record.get("sources") or {})}
    parents = record.get("parent_map") or {}
    named = {
        uid: node["name"]
        for uid, node in nodes.items()
        if node.get("resource_type") == "model" and node["name"] in models
    }

    @cache
    def made(uid: str) -> Made:
        how = {uid: _own(nodes.get(uid) or {})}
        above = {named[uid]} if uid in named else set()
        for parent in parents.get(uid) or []:
            pieces, higher = made(parent)
            above |= higher
            how |= {} if parent in named else pieces
        return how, frozenset(above)

    return {name: made(uid) for uid, name in named.items()}


def explained(
    old: Path, new: Path, models: Collection[str], edited: Mapping[str, str]
) -> dict[str, list[str]]:
    """The contracts that changed how each model is made, between the dbt runs in `old` and `new`.
    `models` are those a contract names, `edited` the model of each contract that is new or was
    edited, with the contract's name. Without both records nothing is explained."""
    before, after = _made(old, models), _made(new, models)
    if not before or not after:
        return {}
    nothing: Made = ({}, frozenset())
    otherwise = {
        name for name in edited if before.get(name, nothing)[0] != after.get(name, nothing)[0]
    }
    found = {name: otherwise & (after[name][1] | before.get(name, nothing)[1]) for name in after}
    return {name: sorted(edited[one] for one in by) for name, by in found.items() if by}
