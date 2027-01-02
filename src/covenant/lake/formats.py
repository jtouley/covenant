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
objects stay JSON, out of which from_json with a DECIMAL reads a number exactly and ->> does not.
Parquet has types, so its values are written as DuckDB writes them.

The archive and page readers are ported from QuantFlux's dbt_raw.py and sec_datasets.py.
"""

import codecs
import csv
import io
import json
import re
import shutil
import zipfile
import zlib
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Any, Literal

import duckdb
from pydantic import Field, model_validator

from covenant import parquet
from covenant.project import Strict
from covenant.sqltext import IN_UTC, file_literal, literal, quote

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
    # The archive holds one file, which is the contracted member whatever its name.
    one_table: bool = False
    # csv and tsv without quoting. A pattern for the line under the rows that says how many there
    # are, its first group the number: what follows it is no row, and another count is refused.
    row_count_line: str | None = None
    # The one field of free text. A row with more delimiters than the header has the surplus ones
    # in it, and they are read as spaces.
    text_field: str | None = None

    @model_validator(mode="after")
    def text_settings(self) -> "Format":
        try:
            codecs.lookup(self.encoding)
        except LookupError:
            raise ValueError(f"no encoding is named {self.encoding}") from None
        plain = {k for k in ("row_count_line", "text_field") if getattr(self, k) is not None}
        given = plain | {"delimiter", "quoted", "encoding", "skip_lines"} & self.model_fields_set
        if given and self.format not in ("csv", "tsv"):
            raise ValueError(f"{', '.join(sorted(given))}: only for csv and tsv")
        if self.zip and self.format == "json":
            raise ValueError("json pages are not read from an archive; use jsonl")
        if self.one_table and not self.zip:
            raise ValueError("one_table: only for an archive (zip: true)")
        if plain and self.quoting:
            raise ValueError(f"{', '.join(sorted(plain))}: only with quoted: false")
        if self.row_count_line and re.compile(self.row_count_line).groups < 1:
            raise ValueError("row_count_line has no group for the number")
        return self

    @property
    def rewritten(self) -> bool:
        """Whether the text is put in order before DuckDB reads it (tidy)."""
        return bool(self.row_count_line or self.text_field)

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
    # What a column with the sourceField `file:<fact>` reads: a fact about the response, not a
    # field of its rows.
    facts: Mapping[str, str | None] = field(default_factory=dict)

    texts: frozenset[str] = frozenset()  # the columns that are no bytes, where that is known

    def about(self, retrieved_at: datetime, last_modified: datetime | None) -> "Wanted":
        """The same, with the facts of one response."""
        said = {"retrieved_at": retrieved_at, "last_modified": last_modified}
        facts = {f"file:{k}": None if v is None else v.isoformat() for k, v in said.items()}
        return replace(self, facts=facts)


def member_name(names: Iterable[str], member: str, one_table: bool = False) -> str:
    """The archive entry for a contracted member: at the top, or the one with that file name in
    a folder, as publishers now and then ship it. With one_table, the archive's only file."""
    listed = list(names)
    if one_table:
        if len(listed) != 1:
            raise Unreadable(f"the archive holds {len(listed)} files, not one")
        return listed[0]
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


class _Number(str):
    """A number of a JSON page, with the digits that the publisher wrote. They are in the JSON that
    is kept; what `->>` takes out of it is a DOUBLE."""


def _json(value: Any) -> str:
    """A list or an object as JSON again, its keys in order and each number as it was sent."""
    if isinstance(value, _Number):
        return str(value)
    if isinstance(value, dict):
        kept = (f"{_json(key)}: {_json(value[key])}" for key in sorted(value))
        return f"{{{', '.join(kept)}}}"
    if isinstance(value, list):
        return f"[{', '.join(map(_json, value))}]"
    return json.dumps(value, ensure_ascii=False)


def _text(value: Any) -> str | None:
    """A JSON value as the publisher wrote it (numbers were parsed as their text)."""
    if value is None or isinstance(value, str):
        return value
    try:
        return _json(value)
    except RecursionError:
        raise Unreadable("the page is nested too deep to be read") from None


def parse_json(raw: bytes | str) -> Any:
    try:
        return json.loads(raw, parse_float=_Number, parse_int=_Number)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise Unreadable("the page is not JSON") from None
    except RecursionError:
        raise Unreadable("the page is nested too deep to be read") from None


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
    """The page's list of records. An object without it, or with null there, holds none: whether a
    page may be so is for the adapter type to judge, when the load is accepted."""
    if member == ".":
        listed = body
    elif not isinstance(body, dict):
        raise Unreadable(f"the page is not an object, so it has no {member}")
    elif not found(listed := dig(body, member)) or listed is None:
        return []
    if not isinstance(listed, list) or not all(isinstance(r, dict) for r in listed):
        raise Unreadable(f"{member} is not a list of objects")
    return listed


def _json_columns(body: Any, listed: list[Any], wanted: Wanted) -> tuple[Columns, set[str]]:
    """Each column's values as text, and the columns some record had."""
    columns: Columns = {name: [] for name in wanted.fields}
    seen: set[str] = set()
    for record in listed:
        for name, key in wanted.fields.items():
            if key in wanted.facts:
                value = wanted.facts[key]
            elif key.startswith("page:"):
                value = dig(body, key[5:])
            else:
                value = dig(record, key)
            if value is _ABSENT:
                value = None
            else:
                seen.add(name)
            columns[name].append(_text(value))
    return columns, seen


# ------------------------------------------------------------- files, with DuckDB


def tidy(raw: bytes, fmt: Format) -> bytes:
    """A table's header and rows, one record a line, for a publisher whose files are not quite
    a table. Refuses one whose row count is not the one the publisher wrote under it: it was cut
    short, or a line was broken in two. The raw file stays as sent."""
    try:
        text = raw.decode(fmt.encoding).replace("\0", "")  # some publishers pad with NUL
    except UnicodeDecodeError:
        raise Unreadable(f"it is not {fmt.encoding} text") from None
    text = text.split("\n", fmt.skip_lines)[-1]
    if fmt.row_count_line is not None:
        text = _counted(text, fmt.row_count_line)
    if fmt.text_field is not None:
        text = _one_field(text, fmt.separator, fmt.text_field)
    return text.encode()


def _counted(text: str, pattern: str) -> str:
    """The text above the line that counts its rows, when it counts them right."""
    said = list(re.finditer(rf"(?m)^{pattern}\r?$", text))
    if len(said) != 1:
        raise Unreadable("it does not say how many rows it has")
    told = (said[0][1] or "").strip()
    if not told.isdecimal():
        raise Unreadable("the line under its rows gives no number")
    kept = text[: said[0].start()]
    rows = sum(bool(line.strip()) for line in kept.split("\n")) - 1
    if rows != int(told):
        raise Unreadable(f"it has {rows} rows and says it has {told}")
    return kept


def _one_field(text: str, mark: str, name: str) -> str:
    """The text with the surplus delimiters of each row, which are inside `name`, as spaces."""
    header, *rows = text.split("\n")
    fields = header.rstrip("\r").split(mark)
    if name not in fields:
        raise Unreadable(f"it lacks the field {name}")
    before = fields.index(name)
    after = len(fields) - before - 1
    for number, row in enumerate(rows):
        if row.count(mark) >= len(fields):
            parts = row.split(mark)
            inside = " ".join(parts[before : len(parts) - after])
            rows[number] = mark.join([*parts[:before], inside, *parts[len(parts) - after :]])
    return "\n".join([header, *rows])


def wrong_member(fmt: Format, member: str) -> str | None:
    """Why no file of this format holds the member, where the format alone says so."""
    if fmt.zip or fmt.format == "json" or member == WHOLE_FILE:
        return None
    return f"the source is one table: its member is {WHOLE_FILE}, not {member}"


def extract(raw: bytes, fmt: Format, member: str, target: Path) -> Path:
    """The member's bytes as a file: DuckDB reads the very bytes that were hash-checked, or for
    a source that needs it, those bytes put in order."""
    _unpack(raw, fmt, member, target)
    if fmt.rewritten:
        target.write_bytes(tidy(target.read_bytes(), fmt))
    return target


def _unpack(raw: bytes, fmt: Format, member: str, target: Path) -> None:
    if wrong := wrong_member(fmt, member):
        raise Unreadable(wrong)
    if not fmt.zip:
        target.write_bytes(raw)
        return
    name = member_name(member_sizes(raw), member, fmt.one_table)
    try:
        with (
            zipfile.ZipFile(io.BytesIO(raw)) as archive,
            archive.open(name) as src,
            target.open("wb") as out,
        ):
            shutil.copyfileobj(src, out)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError) as exc:
        # RuntimeError: a password, or a way of packing that Python does not know.
        raise Unreadable(f"{name} does not unpack: {exc}") from None


def _scan(path: Path, fmt: Format) -> str:
    where = file_literal(path)
    if fmt.format == "parquet":
        return f"read_parquet({where})"
    mark = literal('"' if fmt.quoting else "")
    skip, encoding = (0, "utf-8") if fmt.rewritten else (fmt.skip_lines, fmt.encoding)
    return (
        f"read_csv({where}, delim={literal(fmt.separator)}, header=true, all_varchar=true, "
        # Said, or DuckDB may take # for a remark once one line does not fit, and drop its rows.
        f"quote={mark}, escape={mark}, comment='', skip={skip}, "
        f"encoding={literal(encoding)}, null_padding=false, strict_mode=true)"
    )


def file_sql(con: duckdb.DuckDBPyConnection, path: Path, fmt: Format, wanted: Wanted) -> str:
    """A SELECT of each contracted column as text, over one extracted file."""
    _one_column_each(path, fmt, wanted)
    # A moment in a Parquet file becomes text in the connection's time zone, by default the
    # machine's.
    con.execute(IN_UTC)
    scan = _scan(path, fmt)
    try:
        header = {row[0]: str(row[1]) for row in con.execute(f"DESCRIBE FROM {scan}").fetchall()}
    except duckdb.Error as exc:
        raise Unreadable(f"it does not read as {fmt.format}: {_first_line(exc)}") from None
    _check_not_rounded(con, path, fmt, wanted)
    _check_no_bytes(con, scan, header, wanted)
    columns = []
    for name, key in wanted.fields.items():
        if key in wanted.facts:
            fact = wanted.facts[key]
            value = "NULL" if fact is None else literal(fact)
            columns.append(f"CAST({value} AS VARCHAR) AS {quote(name)}")
            continue
        if key not in header:
            if name not in wanted.may_be_absent:
                raise Unreadable(f"{wanted.member} lacks the field {key}")
            columns.append(f"CAST(NULL AS VARCHAR) AS {quote(name)}")
            continue
        value = quote(key)
        if header[key].endswith("]") or header[key].startswith(("STRUCT", "MAP")):
            value = f"to_json({value})"
        columns.append(f"CAST({value} AS VARCHAR) AS {quote(name)}")
    return f"SELECT {', '.join(columns)} FROM {scan}"


def _check_no_bytes(
    con: duckdb.DuckDBPyConnection, scan: str, header: Mapping[str, str], wanted: Wanted
) -> None:
    for name in wanted.texts:
        key = wanted.fields.get(name)
        if key is None or key in wanted.facts or "BLOB" not in header.get(key, ""):
            continue
        # DuckDB writes each byte that is no plain letter as \x and its number.
        other = f"SELECT 1 FROM {scan} WHERE contains(CAST({quote(key)} AS VARCHAR), '\\x') LIMIT 1"
        if con.execute(other).fetchone():
            raise Unreadable(
                f"{wanted.member}: {key} holds bytes that the file does not call text. Read as "
                "they are, café is caf\\xC3\\xA9. Give the column the type BLOB, or have it "
                "written as a string"
            )


def _check_not_rounded(
    con: duckdb.DuckDBPyConnection, path: Path, fmt: Format, wanted: Wanted
) -> None:
    rounded = parquet.rounded(con, [path]) if fmt.format == "parquet" else {}
    if lost := [said for key in wanted.fields.values() if (said := rounded.get((path, key)))]:
        raise Unreadable(f"{wanted.member}: {'; '.join(lost)}")


def _header(path: Path, fmt: Format) -> list[str]:
    """The names a delimited file gives its columns, as sent; none where they do not parse, which
    DuckDB then refuses in its own words."""
    skip, encoding = (0, "utf-8") if fmt.rewritten else (fmt.skip_lines, fmt.encoding)
    with path.open(encoding=encoding, errors="replace", newline="") as lines:
        rows = csv.reader(
            islice(lines, skip, None),
            delimiter=fmt.separator,
            quoting=csv.QUOTE_MINIMAL if fmt.quoting else csv.QUOTE_NONE,
        )
        try:
            return next(rows, [])
        except csv.Error:
            return []


def _one_column_each(path: Path, fmt: Format, wanted: Wanted) -> None:
    """Refuse a header that gives a contracted field to two columns, in any case: DuckDB would
    rename the second, and nothing says which one is meant. Parquet has one name a column."""
    if fmt.format == "parquet":
        return
    named = Counter(name.strip("\ufeff ").casefold() for name in _header(path, fmt))
    if twice := sorted(k for k in wanted.fields.values() if named[k.strip().casefold()] > 1):
        raise Unreadable(f"{wanted.member} names a column twice: {', '.join(twice)}")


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


def present(
    con: duckdb.DuckDBPyConnection, raw: bytes, fmt: Format, wanted: Wanted, target: Path
) -> set[str]:
    """The columns whose field one response has: in its header, or in some record of its JSON."""
    if fmt.format in ("json", "jsonl"):
        body, listed = _json_pages(raw, fmt, wanted, target)
        return _json_columns(body, listed, wanted)[1]
    scan = _scan(extract(raw, fmt, wanted.member, target), fmt)
    header = {row[0] for row in con.execute(f"DESCRIBE FROM {scan}").fetchall()}
    return {name for name, key in wanted.fields.items() if key in wanted.facts or key in header}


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
