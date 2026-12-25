"""Publishers' file formats, read as text.

A source's `source:` block says its files' format; a raw contract's `member` says which table of
the file it reads:

    csv, tsv         member `file` (or, with zip: true, the archive's file name)
    parquet          the same
    jsonl            the same; each line is a record
    json             the key of the list of records (`results`, `data.items`), or `.` when the
                     page is itself the list. A sourceField is a key of the record (`id`,
                     `address.city`), or `page:<key>` for a field of the page around it

Every value stays the text the publisher sent. Numbers in JSON keep their exact digits, lists and
objects stay JSON. Parquet has types, so its values are written as DuckDB writes them.

The archive and page readers are ported from QuantFlux's dbt_raw.py and sec_datasets.py.
"""

import io
import json
import shutil
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import duckdb
from pydantic import Field, model_validator

from covenant.project import Strict
from covenant.sqltext import literal, quote

Columns = dict[str, list[str | None]]
WHOLE_FILE = "file"


class Unreadable(ValueError):
    """A file is not what its source's format says, or lacks a contracted field."""


class Format(Strict):
    """How a source's files are read."""

    format: Literal["csv", "tsv", "json", "jsonl", "parquet"]
    zip: bool = False
    # csv and tsv only.
    delimiter: str | None = Field(default=None, min_length=1, max_length=1)
    # Whether a double quote opens a quoted value. Off, a quote is a character like any other.
    quoted: bool | None = None
    encoding: str = "utf-8"
    # Lines before the header row.
    skip_lines: int = Field(default=0, ge=0, le=100)

    @model_validator(mode="after")
    def text_settings(self) -> "Format":
        given = {"delimiter", "quoted", "encoding", "skip_lines"} & self.model_fields_set
        if given and self.format not in ("csv", "tsv"):
            raise ValueError(f"{', '.join(sorted(given))}: only for csv and tsv")
        if self.zip and self.format == "json":
            raise ValueError("json pages are not read from an archive; use jsonl")
        return self

    @property
    def separator(self) -> str:
        return self.delimiter or ("\t" if self.format == "tsv" else ",")

    @property
    def quoting(self) -> bool:
        return self.format == "csv" if self.quoted is None else self.quoted


@dataclass(frozen=True)
class Wanted:
    """What a contract reads of one table: its columns, each with the publisher's field."""

    member: str
    fields: Mapping[str, str]
    may_be_absent: frozenset[str] = frozenset()


def member_name(names: Iterable[str], member: str) -> str:
    """The archive entry for a contracted member: at the top, or the one with that file name in
    a folder, as publishers now and then ship it."""
    listed = list(names)
    if member in listed:
        return member
    found = [name for name in listed if name.rsplit("/", 1)[-1] == member]
    if len(found) != 1:
        raise Unreadable(f"the archive has no {member}")
    return found[0]


def member_sizes(raw: bytes) -> dict[str, int]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            return {i.filename: i.file_size for i in archive.infolist() if not i.is_dir()}
    except zipfile.BadZipFile:
        raise Unreadable("the file is not a zip archive") from None


# ------------------------------------------------------------------------- json


def _text(value: Any) -> str | None:
    """A JSON value as the publisher wrote it (numbers were parsed as their text)."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def parse_json(raw: bytes | str) -> Any:
    try:
        return json.loads(raw, parse_float=str, parse_int=str)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise Unreadable("the page is not JSON") from None


_ABSENT = object()


def dig(body: Any, path: str) -> Any:
    """The value at a dotted path, or _ABSENT. A key that itself holds dots is found first."""
    if isinstance(body, dict) and path in body:
        return body[path]
    for part in path.split("."):
        if not isinstance(body, dict) or part not in body:
            return _ABSENT
        body = body[part]
    return body


def found(value: Any) -> bool:
    return value is not _ABSENT


def records(body: Any, member: str) -> list[Any]:
    """The page's list of records. A page without the key holds none (a last, empty page)."""
    listed = body if member == "." else dig(body, member)
    if listed is _ABSENT or listed is None:
        return []
    if not isinstance(listed, list) or not all(isinstance(r, dict) for r in listed):
        raise Unreadable(f"{member} is not a list of objects")
    return listed


def _json_columns(body: Any, listed: list[Any], wanted: Wanted) -> tuple[Columns, set[str]]:
    """Each column's values as text, and the columns some record had."""
    columns: Columns = {name: [] for name in wanted.fields}
    seen: set[str] = set()
    for record in listed:
        for name, field in wanted.fields.items():
            on_page = field.startswith("page:")
            value = dig(body, field[5:]) if on_page else dig(record, field)
            if value is _ABSENT:
                value = None
            else:
                seen.add(name)
            columns[name].append(_text(value))
    return columns, seen


# ------------------------------------------------------------- files, with DuckDB


def extract(raw: bytes, fmt: Format, member: str, target: Path) -> Path:
    """The member's bytes as a file: DuckDB reads the very bytes that were hash-checked."""
    if not fmt.zip:
        if member != WHOLE_FILE:
            raise Unreadable(f"the source is one table: its member is {WHOLE_FILE}, not {member}")
        target.write_bytes(raw)
        return target
    name = member_name(member_sizes(raw), member)
    with (
        zipfile.ZipFile(io.BytesIO(raw)) as archive,
        archive.open(name) as src,
        target.open("wb") as out,
    ):
        shutil.copyfileobj(src, out)
    return target


def _scan(path: Path, fmt: Format) -> str:
    where = literal(str(path))
    if fmt.format == "parquet":
        return f"read_parquet({where})"
    mark = literal('"' if fmt.quoting else "")
    return (
        f"read_csv({where}, delim={literal(fmt.separator)}, header=true, all_varchar=true, "
        f"quote={mark}, escape={mark}, skip={fmt.skip_lines}, "
        f"encoding={literal(fmt.encoding)}, null_padding=false, strict_mode=true)"
    )


def file_sql(con: duckdb.DuckDBPyConnection, path: Path, fmt: Format, wanted: Wanted) -> str:
    """A SELECT of each contracted column as text, over one extracted file."""
    scan = _scan(path, fmt)
    try:
        header = {row[0]: str(row[1]) for row in con.execute(f"DESCRIBE FROM {scan}").fetchall()}
    except duckdb.Error as exc:
        raise Unreadable(f"it does not read as {fmt.format}: {_first_line(exc)}") from None
    columns = []
    for name, field in wanted.fields.items():
        if field not in header:
            if name not in wanted.may_be_absent:
                raise Unreadable(f"{wanted.member} lacks the field {field}")
            columns.append(f"CAST(NULL AS VARCHAR) AS {quote(name)}")
            continue
        value = quote(field)
        if header[field].endswith("]") or header[field].startswith(("STRUCT", "MAP")):
            value = f"to_json({value})"
        columns.append(f"CAST({value} AS VARCHAR) AS {quote(name)}")
    return f"SELECT {', '.join(columns)} FROM {scan}"


def _first_line(exc: Exception) -> str:
    return str(exc).splitlines()[0][:200]


def _json_pages(raw: bytes, fmt: Format, wanted: Wanted, target: Path) -> tuple[Any, list[Any]]:
    if fmt.format == "json":
        body = parse_json(raw)
        return body, records(body, wanted.member)
    text = extract(raw, fmt, wanted.member, target).read_text(encoding="utf-8")
    listed = [parse_json(line) for line in text.split("\n") if line.strip()]
    return {}, records(listed, ".")


def read(
    con: duckdb.DuckDBPyConnection, raw: bytes, fmt: Format, wanted: Wanted, target: Path
) -> Columns | str:
    """One response's rows of one table: columns of text, or a SELECT over the file `target`."""
    if fmt.format in ("json", "jsonl"):
        body, listed = _json_pages(raw, fmt, wanted, target)
        return _json_columns(body, listed, wanted)[0]
    return file_sql(con, extract(raw, fmt, wanted.member, target), fmt, wanted)


def count(
    con: duckdb.DuckDBPyConnection, raw: bytes, fmt: Format, wanted: Wanted, target: Path
) -> tuple[int, set[str]]:
    """The rows of one table in one response, and the columns whose field some row had.

    A file's header names every field, so one it lacks is refused here. A JSON record may leave
    out an empty field, so what no record of a whole load has is the caller's to judge."""
    if fmt.format in ("json", "jsonl"):
        body, listed = _json_pages(raw, fmt, wanted, target)
        return len(listed), _json_columns(body, listed, wanted)[1]
    sql = file_sql(con, extract(raw, fmt, wanted.member, target), fmt, wanted)
    try:
        # Every column is read, not only counted, so a row that does not parse is found now.
        columns = ", ".join(f"count({quote(name)})" for name in wanted.fields)
        row = con.execute(f"SELECT count(*), {columns} FROM ({sql})").fetchone()
    except duckdb.Error as exc:
        raise Unreadable(f"it does not read as {fmt.format}: {_first_line(exc)}") from None
    return int(row[0]) if row else 0, set(wanted.fields)
