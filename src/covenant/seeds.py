"""`seed`: a small list that a project keeps in Git, as a table that any contract may read.

    id: flavor_lexicon
    customProperties:
    - {property: seed, value: flavor_lexicon.csv}

The file lies in seeds/, or in the folder that covenant.yaml names under `seeds`. It is read as text
and typed like a publisher's file, so 001 stays 001 in a VARCHAR. dbt's own seeds guess types, and a
CSV in their folder is one of those, so this folder is another.

A mistake in the file is refused before a build starts, with the row it stands in. A build reads a
copy of exactly the bytes that its id holds the hash of (run.py). `rows` gives the same typed rows
to code that needs the list where there is no build.
"""

import csv
import hashlib
import io
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import duckdb

from covenant.contracts import ContractError, Table, Tables, load_tables
from covenant.project import Project, read_yaml
from covenant.sqltext import IN_UTC, file_literal, literal, quote
from covenant.staging import typed, unreadable

# How the file is written: one way, so nothing about it is guessed.
_FORMAT = (
    "auto_detect = false",
    "header = true",
    "delim = ','",
    "quote = '\"'",
    "escape = '\"'",
    "strict_mode = true",
)
SHOWN = 5


def path_of(table: Table) -> Path:
    """The file of a seed."""
    return table.project.root / table.project.config.seeds.files / str(table.custom("seed"))


def every(tables: Tables) -> list[Table]:
    return [table for table in tables.values() if table.is_seed]


def select(table: Table, file: str) -> str:
    """The typed rows of the file that `file` names in SQL."""
    listed = [f"  {typed(column)} as {quote(column.name)}" for column in table.columns]
    return "select\n" + ",\n".join(listed) + f"\nfrom{_text(table, file)}\n"


def _text(table: Table, file: str) -> str:
    named = ",\n      ".join(f"{literal(column.name)}: 'VARCHAR'" for column in table.columns)
    options = ",\n    ".join([file, f"columns = {{\n      {named}\n    }}", *_FORMAT])
    return f"\n  read_csv(\n    {options}\n  )"


def check(table: Table, path: Path | None = None) -> None:
    """Refuse a file that does not hold what the contract says: the seed's own, or a copy of it."""
    path = path or path_of(table)
    where = table.project.relative(path_of(table))
    if not path.is_file():
        raise ContractError(f"seed: there is no file {where}")
    content = path.read_bytes()
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        line = content[: exc.start].count(b"\n") + 1
        raise ContractError(f"{where}, line {line}: this is not UTF-8. Save it as UTF-8") from None
    _check_header(table, where, next(csv.reader(io.StringIO(text)), []))
    if wrong := _unread(table, where, path):
        said = [f"row {row}, {name}: {why} ({sent!r})" for row, name, why, sent in wrong[:SHOWN]]
        more = [f"and {len(wrong) - SHOWN} more"] if len(wrong) > SHOWN else []
        raise ContractError(f"{where}: {'; '.join([*said, *more])}")


def check_folder(project: Project) -> None:
    """dbt would load a file of its own seeds folder as a table too, with types it guesses."""
    said = read_yaml(project.dbt_dir / "dbt_project.yml") or {}
    ours = (project.root / project.config.seeds.files).resolve()
    for folder in said.get("seed-paths") or ["seeds"]:
        its = (project.dbt_dir / folder).resolve()
        if ours.is_relative_to(its) or its.is_relative_to(ours):
            raise ContractError(
                f"{project.relative(its)} is where dbt looks for seeds of its own, and it would "
                "load each file a second time, with types it guesses. Move them to another folder "
                "and name it in covenant.yaml, as in seeds: {files: seeds}"
            )


def _check_header(table: Table, where: str, header: list[str]) -> None:
    asked = [column.name for column in table.columns]
    if header == asked:
        return
    found = [f"has {name} twice" for name in dict.fromkeys(header) if header.count(name) > 1]
    found += [f"lacks {name}" for name in asked if name not in header]
    found += [f"has {name!r}, which the contract lacks" for name in header if name not in asked]
    raise ContractError(
        f"{where} {', '.join(dict.fromkeys(found)) or 'has its columns in another order'}. By the "
        f"contract its first line is {','.join(asked)}"
    )


def _unread(table: Table, where: str, path: Path) -> list[tuple[int, str, str, str]]:
    """Each value that is not what its column says: the row, the column, why, and what stands
    there."""
    cases = [
        f"case when {broken} then {{'name': {literal(column.name)}, 'why': {literal(why)}, "
        f"'sent': {quote(column.name)}}} end"
        for column in table.columns
        for why, broken in [said for said in [unreadable(column)] if said]
    ]
    listed = ", ".join(cases) or "null::struct(name varchar, why varchar, sent varchar)"
    try:
        with duckdb.connect() as con:
            con.execute(IN_UTC)
            return con.execute(
                "select row, wrong.name, wrong.why, wrong.sent from ("
                f"select row, unnest([{listed}]) as wrong from ("
                f"select *, row_number() over () as row from{_text(table, file_literal(path))})"
                ") where wrong is not null order by row, wrong.name"
            ).fetchall()
    except duckdb.Error as exc:
        line = str(exc).partition("Possible")[0].strip().splitlines()
        raise ContractError(f"{where} is no table in CSV: {'; '.join(line[:3])}") from None


def lay_out(tables: Tables, folder: Path, files: Mapping[str, str]) -> None:
    """Copy each file into the folder of a build, if it still is what `files` says by its hash."""
    for table in every(tables):
        path = path_of(table)
        name = table.project.relative(path)
        content = path.read_bytes() if path.is_file() else b""
        if hashlib.sha256(content).hexdigest() != files.get(name):
            raise ContractError(f"{name} changed while the build began; build again")
        copy = folder / name
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(content)
        check(table, copy)


def edited(tables: Tables, old: Mapping[str, str], new: Mapping[str, str]) -> set[str]:
    """The seeds whose file is another one in the second of two builds, by the files each pinned."""
    named = {table.id: table.project.relative(path_of(table)) for table in every(tables)}
    return {name for name, file in named.items() if old.get(file) != new.get(file)}


def rows(project: Project, name: str) -> list[dict[str, Any]]:
    """The rows of a seed, typed as a build types them, for code that runs without one."""
    table = load_tables(project).get(name)
    if table is None or not table.is_seed:
        raise ContractError(f"no contract has a seed named {name}")
    check(table)
    with duckdb.connect() as con:
        con.execute(IN_UTC)
        found = con.execute(select(table, file_literal(path_of(table))))
        names = [column.name for column in table.columns]
        return [dict(zip(names, row, strict=True)) for row in found.fetchall()]
