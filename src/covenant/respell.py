"""Contracts that an earlier version of covenant wrote otherwise, and what puts them right.

`covenant lint --fix contracts` does this first, on the files themselves: covenant refuses them as
they are. Only what says the same as before is put; the rest is for a person.

An asof join says what becomes of a row that finds none, and a column that is handed on leaves out
what it would take over (handed_on.py).
"""

import re
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from typing import Any

import yaml

from covenant import handed_on
from covenant.project import Project, parse_yaml, read_yaml


def fix(project: Project) -> list[Path]:
    """The files that were changed."""
    return list(dict.fromkeys([*_say_unmatched(project), *_shorten(project)]))


def _say_unmatched(project: Project) -> list[Path]:
    changed = []
    for path in project.contract_paths():
        text = path.read_text(encoding="utf-8")
        put = sorted(_spans(text), reverse=True)
        for at, more in put:
            text = text[:at] + more + text[at:]
        if put:
            path.write_text(text, encoding="utf-8")
            print(f"{project.relative(path)}: {len(put)} asofJoin say unmatched: drop now")
            changed.append(path)
    return changed


def _shorten(project: Project) -> list[Path]:
    """Take out what a column says again. A file whose contracts would then say anything else than
    before is left as it is."""
    paths = {project.relative(path): path for path in project.contract_paths()}
    read = {name: read_yaml(path) for name, path in paths.items()}
    prefix = project.config.raw.prefix
    before = handed_on.full(read, prefix).documents
    by_file: dict[str, dict[tuple[str, str], list[str]]] = {}
    for (name, table, column), words in handed_on.repeated(read, prefix).items():
        by_file.setdefault(name, {})[table, column] = words
    changed = []
    for name, said in by_file.items():
        old = paths[name].read_text(encoding="utf-8")
        text = _without(old, said)
        now = handed_on.full(read | {name: parse_yaml(text, name)}, prefix).documents
        if text != old and now == before:
            paths[name].write_text(text, encoding="utf-8")
            read[name] = parse_yaml(text, name)
            print(f"{name}: {len(said)} columns take what they said again from the table below")
            changed.append(paths[name])
    return changed


def _without(text: str, said: Mapping[tuple[str, str], Collection[str]]) -> str:
    """The file without those properties of those columns, and all else as it was."""
    document = _entries(yaml.compose(text, Loader=yaml.SafeLoader))
    spans: list[Put] = []
    for table in document["schema"].value:
        entries = _entries(table)
        for column in entries["properties"].value:
            words = said.get((entries["name"].value, _entries(column)["name"].value), ())
            spans += _cut(text, column, words)
    for start, stop, put in sorted(spans, reverse=True):
        text = text[:start] + put + text[stop:]
    return text


def _entries(node: Any) -> dict[str, Any]:
    return {key.value: value for key, value in node.value}


Put = tuple[int, int, str]  # from where to where in the file, and what goes there


def _cut(text: str, column: Any, said: Collection[str]) -> Iterator[Put]:
    """What to put so that a column no longer has those properties: nothing for the lines of each,
    or a column in braces once more. One with a comment is left to a person."""
    comment = re.compile(r"(^|\s)#")
    if column.flow_style:
        start, stop = column.start_mark.index, column.end_mark.index
        kept = [(key, value) for key, value in column.value if key.value not in said]
        parts = [text[key.start_mark.index : end(text, value)] for key, value in kept]
        if len(kept) < len(column.value) and not comment.search(text[start:stop]):
            yield start, stop, "{" + ", ".join(parts) + "}"
        return
    lines: dict[str, tuple[int, int]] = {}
    for key, value in column.value:
        start = text.rfind("\n", 0, key.start_mark.index) + 1
        stop = (text.find("\n", end(text, value)) + 1) or len(text)
        alone = not text[start : key.start_mark.index].strip()
        if key.value in said and alone and not comment.search(text[start:stop]):
            lines[key.value] = start, stop
    for group in handed_on.GROUPS.values():  # a type goes whole, or stays
        if all(word in lines for word in {*group} & {*said}):
            yield from ((*lines[word], "") for word in group if word in lines)


def _spans(text: str) -> Iterator[tuple[int, str]]:
    """Where `on_or_after` leaves rows out without saying so."""
    for asof in _values(yaml.compose(text, Loader=yaml.SafeLoader), "asofJoin"):
        given = {key.value: value for key, value in getattr(asof, "value", ()) if key.value}
        if "on_or_after" in given and "unmatched" not in given:
            last_key, last = asof.value[-1]
            between = ", " if asof.flow_style else "\n" + " " * last_key.start_mark.column
            yield end(text, last), f"{between}unmatched: drop"


def _values(node: Any, name: str) -> Iterator[Any]:
    """The value of each custom property of that name."""
    if isinstance(node, yaml.SequenceNode):
        for one in node.value:
            yield from _values(one, name)
    elif isinstance(node, yaml.MappingNode):
        said = {key.value: value for key, value in node.value}
        if getattr(said.get("property"), "value", None) == name and "value" in said:
            yield said["value"]
        for value in said.values():
            yield from _values(value, name)


def end(text: str, node: Any) -> int:
    """A block ends for YAML where the next thing begins; here, with its last word."""
    at = int(node.end_mark.index)
    return at - len(text[:at]) + len(re.sub(r"(\s|#[^\n]*\n)*\Z", "", text[:at]))
