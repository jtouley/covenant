"""What looks like a key, a token or a password in files that are about to leave this machine.

`covenant push` asks this of every file before its first commit. A repository that sends files with
code of its own asks the same:

    from covenant.lake import secrets

    remote = project.config.remote
    secrets.refuse({"marts/orders.parquet": path}, remote.not_secret, remote.secret_shapes)

Parquet is read column by column: its name, text, bytes, and each list, struct, map or JSON as text.
Any other file is read as text, inside gzip, bzip2, xz and zip too. DuckDB does the looking, all
kinds in one pass, and only what has a hit is asked which. A refusal names the place and the kind.
The value is in no message, since a refusal often ends in a log that others read.

Keys are found by their shape, so a password that stands by itself is not. A project adds the shapes
that only it knows, under remote: secret_shapes in covenant.yaml. No guess is made from how
random a text looks: a lake is full of hashes and ids that look the same.

From the scan of a repository's own release code, which looked at each value in Python.
"""

import bz2
import gzip
import io
import lzma
import re
import sys
import zipfile
import zlib
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, BinaryIO

from covenant.project import NotSecret, SecretShape
from covenant.sqltext import file_literal, literal, quote

# Where a word begins. Inside JSON, or a text that shows its bytes, the letters of `\n`, `\u201c` or
# `\x0A` stand right before a key that began a line, and `\b` alone sees one word there.
START = r"(?:\b|\\(?:[abfnrtv]|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}))"
# What a kind is called, and its shape as DuckDB's regular expressions have it.
KINDS: Mapping[str, str] = {
    "a private key": r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY",
    "an AWS key": START + r"(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    "a GitHub token": START + r"(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{50})",
    "a GitLab token": START + r"glpat-[A-Za-z0-9_-]{20}",
    "a Google key": START + r"AIza[A-Za-z0-9_-]{35}",
    "a Hugging Face token": START + r"hf_[A-Za-z0-9]{30}",
    "a model provider's key": (
        START + r"sk-(?:(?:ant|proj|svcacct|admin|or)-[A-Za-z0-9_-]{20}|[A-Za-z0-9]{32})"
    ),
    "a Slack token": START + r"xox[a-z]-[A-Za-z0-9-]{10}",
    "a Stripe key": START + r"[rs]k_(?:live|test)_[A-Za-z0-9]{16}",
    "an npm token": START + r"npm_[A-Za-z0-9]{36}",
    "a PyPI token": START + r"pypi-AgE[A-Za-z0-9_-]{50}",
    "a signed web token": (
        START + r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10}"
    ),
    "an address with a password": (r"[a-z]:\\{0,3}/\\{0,3}/[^\s/:@]{0,200}:[^\s/:@]{3,200}@"),
    # Six characters or more, of which one is a digit: "Password: Forgot it?" is on many a page.
    "a password by its name": (
        r"(?i:(?:(?:"
        + START
        + r"|_)(?:password|passwd|pwd|(?:api|secret|access)(?:[ _-]?access)?[ _-]?key"
        r"|(?:access|auth)[ _-]?token|secret)|" + START + r"token)"
        r"\\*[\"']?\s{0,3}(?:[:=]|\bis\b)\s{0,3}\\*[\"']?"
        r"(?:[^\s\"'\\]{0,200}[0-9][^\s\"'\\]{5}|[^\s\"'\\]{5,200}[0-9]))"
    ),
}
# A type with one of these in it holds text, or may.
TEXT = re.compile("VARCHAR|JSON|BLOB|ENUM|VARIANT|UNION")
# DuckDB shows bytes as text, with `\x22` for a quote and so for all but plain letters. A file is
# read a byte to a letter, and so are these: what stands for no letter below is none of a key's.
BYTES = re.compile("BLOB|VARIANT")
SPACES = {r"\x09": "\t", r"\x0A": "\n", r"\x0C": "\f", r"\x0D": "\r"}
OTHERS = r"\\x(?:[0189A-F][0-9A-F]|7F)"
MARKS = {r"\x22": '"', r"\x27": "'", r"\x5C": "\\"}
TABLE = re.compile(r"\w+\.\w+")
# A text file is looked at in pieces that overlap by more than the longest shape.
PIECE, OVERLAP, AT_ONCE = 1 << 18, 1 << 11, 16
# How far one file is unpacked out of another.
DEEP = 3
PACKED: tuple[tuple[bytes, Any], ...] = (
    (b"\x1f\x8b", gzip.open),
    (b"BZh", bz2.open),
    (b"\xfd7zXZ\x00", lzma.open),
)
ZIP = b"PK\x03\x04"
PARQUET = b"PAR1"
# What packs its text in a way that is not undone here: also a table inside an archive, lz4 in its
# two forms, and the two marks of UTF-16, where a letter is no byte.
CLOSED = (
    *(b"%PDF", b"7z\xbc\xaf\x27\x1c", b"\x28\xb5\x2f\xfd", b"Rar!", PARQUET),
    *(b"\x04\x22\x4d\x18", b"\x02\x21\x4c\x18", b"\xff\xfe", b"\xfe\xff"),
)
DUCKDB_AT, DUCKDB = 8, b"DUCK"
# What reading a damaged or a locked one ends in.
BROKEN = (OSError, EOFError, RuntimeError, zipfile.BadZipFile, zlib.error, lzma.LZMAError)
SHOWN = 10


class SecretFound(ValueError):
    """Something in these files looks like a secret, so none of them may be sent."""

    def __init__(self, message: str, files: Collection[str]) -> None:
        super().__init__(message)
        self.files = files


@dataclass
class _Found:
    """What a look came to: which places were read for which kinds, what was found where, and what
    was not read."""

    kinds: Mapping[str, str]
    places: set[str] = field(default_factory=set)
    # The file, the place in it, the kind, and in how many rows; None where a file has no rows, and
    # 0 where it is the name of a column.
    hits: list[tuple[str, str, str, int | None]] = field(default_factory=list)
    closed: set[str] = field(default_factory=set)

    @property
    def any(self) -> str:
        return "|".join(f"(?:{shape})" for shape in self.kinds.values())


def refuse(
    files: Mapping[str, Path],
    excused: Iterable[NotSecret] = (),
    shapes: Iterable[SecretShape] = (),
    *,
    memory_limit: str = "6GB",
) -> None:
    """Refuse to send these files, by their names there, where one holds what looks like a secret
    and is not `excused`. `shapes` are the project's own, looked for beside KINDS."""
    import duckdb

    found = _Found({**KINDS, **{own.kind: _in_json_too(own.shape) for own in shapes}})
    excused = [*excused]
    tables = {name: path for name, path in files.items() if _begins(path, PARQUET)}
    with duckdb.connect() as con:
        con.execute(f"SET memory_limit = '{memory_limit}'")
        for name, path in tables.items():
            _look_in_table(con, name, path, found)
        _look_in_texts(con, {n: p for n, p in files.items() if n not in tables}, found)
    _tell(found, excused)
    hits = [hit for hit in found.hits if not any(_covers(one, hit) for one in excused)]
    if not hits:
        return
    said = [_said(place, kind, rows) for _, place, kind, rows in hits]
    more = f"; and {len(said) - SHOWN} more" if len(said) > SHOWN else ""
    _, place, kind, _ = hits[0]
    raise SecretFound(
        f"nothing was sent, since {'; '.join(said[:SHOWN])}{more}. Take that out where it comes "
        "from, and withdraw a real key now: it has been copied once already. Where it is no "
        "secret, say so in covenant.yaml, under remote: not_secret: "
        f'- {{place: "{place}", kind: {kind}, reason: WHY}}',
        {file for file, *_ in hits},
    )


def _in_json_too(shape: str) -> str:
    """A project's own shape, found where those of KINDS are."""
    return START + shape.removeprefix(r"\b") if shape.startswith(r"\b") else shape


def _said(place: str, kind: str, rows: int | None) -> str:
    if rows is None:
        return f"{place} holds what looks like {kind}"
    if rows == 0:
        return f"{place} has a column whose name holds what looks like {kind}"
    return f"{place} holds what looks like {kind} in {rows:,} row{'' if rows == 1 else 's'}"


def _covers(excuse: NotSecret, hit: tuple[str, str, str, int | None]) -> bool:
    _, place, kind, _ = hit
    return excuse.kind == kind and fnmatchcase(place, excuse.place)


def _tell(found: _Found, excused: Iterable[NotSecret]) -> None:
    """What the owner should know and what is no reason to refuse. An excuse for a place that was
    not looked at may still be needed: what did not change is not sent."""
    for one in excused:
        looked = any(fnmatchcase(place, one.place) for place in found.places)
        if looked and not any(_covers(one, hit) for hit in found.hits):
            _warn(f"not_secret: {one.place} holds nothing that looks like {one.kind} any more")
    if found.closed:
        few = ", ".join(sorted(found.closed)[:SHOWN])
        _warn(f"{len(found.closed)} file(s) could not be looked into for secrets: {few}")


def _warn(said: str) -> None:
    print(said, file=sys.stderr)


def _begins(path: Path, mark: bytes) -> bool:
    with path.open("rb") as handle:
        return handle.read(len(mark)) == mark


def _place(name: str, path: Path) -> str:
    """A table by its name, which its file bears here, whatever it is called there."""
    return path.stem if TABLE.fullmatch(path.stem) else name


def _look_in_table(con: Any, name: str, path: Path, found: _Found) -> None:
    import duckdb

    rows = f"read_parquet({file_literal(path)}, hive_partitioning = false)"
    table = _place(name, path)
    try:
        held = con.execute(f"DESCRIBE FROM {rows}").fetchall()
        # What a place is called: a column's name that looks like a key is in no message either.
        called = _look_at_names(con, name, table, [(c, kind) for c, kind, *_ in held], found)
        texts = {column: _as_text(column, kind) for column, kind, *_ in held if TEXT.search(kind)}
        found.places |= {called[column] for column in texts}
        for column in _with_a_hit(con, rows, texts, found.any):
            counts = _count(con, rows, [(texts[column], shape) for shape in found.kinds.values()])
            found.hits += [
                (name, called[column], k, n) for k, n in zip(found.kinds, counts, strict=True) if n
            ]
    except duckdb.Error as exc:
        # Not in DuckDB's words, which may hold a value.
        raise ValueError(
            f"{name} can't be read ({type(exc).__name__}), so whether it holds a secret can't be "
            f"told and nothing was sent. Look at {path}"
        ) from None


def _look_at_names(
    con: Any, name: str, table: str, held: list[tuple[str, str]], found: _Found
) -> dict[str, str]:
    """Look at the columns' names, and at those inside a struct, which its type holds. A hit is
    the table's own. Gives what to call each column's place."""
    found.places.add(table)
    called = {column: f"{table}.{column}" for column, _ in held}
    texts = [f"{column} {kind}" for column, kind in held]
    if not any(_fit(con, "\n".join(texts), [found.any])):
        return called
    for n, (text, column) in enumerate(zip(texts, called, strict=True), 1):
        fits = zip(found.kinds, _fit(con, text, found.kinds.values()), strict=True)
        if hits := [(name, table, kind, 0) for kind, yes in fits if yes]:
            found.hits += [hit for hit in hits if hit not in found.hits]
            called[column] = f"{table}.column {n}"
    return called


def _fit(con: Any, text: str, shapes: Iterable[str]) -> tuple[bool, ...]:
    asked = ", ".join(f"regexp_matches($1, {literal(shape)})" for shape in shapes)
    return tuple(con.execute(f"SELECT {asked}", [text]).fetchall()[0])


def _as_text(column: str, kind: str) -> str:
    """A column as SQL that gives its text, bytes a letter each."""
    text = f"{quote(column)}::VARCHAR"
    if not BYTES.search(kind):
        return text
    for shown, letter in SPACES.items():
        text = f"replace({text}, {literal(shown)}, {literal(letter)})"
    text = f"regexp_replace({text}, {literal(OTHERS)}, chr(255), 'g')"
    for shown, letter in MARKS.items():
        text = f"replace({text}, {literal(shown)}, {literal(letter)})"
    return text


def _with_a_hit(con: Any, rows: str, texts: Mapping[str, str], shape: str) -> list[str]:
    counts = _count(con, rows, [(text, shape) for text in texts.values()])
    return [column for column, n in zip(texts, counts, strict=True) if n]


def _count(con: Any, rows: str, asked: list[tuple[str, str]]) -> tuple[int, ...]:
    """How many rows have each shape in its text, all in one pass."""
    if not asked:
        return ()
    counts = ", ".join(
        f"count(*) FILTER (WHERE regexp_matches({text}, {literal(shape)}))" for text, shape in asked
    )
    return tuple(con.execute(f"SELECT {counts} FROM {rows}").fetchall()[0])


# ------------------------------------------------------------------ all else


def _look_in_texts(con: Any, files: Mapping[str, Path], found: _Found) -> None:
    import pyarrow as pa

    found.places |= files.keys()
    shape = pa.schema([("place", pa.string()), ("text", pa.string())])
    reader = pa.RecordBatchReader.from_batches(shape, _batches(files, found.closed, shape))
    con.register("pieces", reader)
    held = ", ".join(f"bool_or(regexp_matches(text, {literal(s)}))" for s in found.kinds.values())
    rows = con.execute(
        f"SELECT place, {held} FROM pieces WHERE regexp_matches(text, {literal(found.any)}) "
        "GROUP BY place ORDER BY place"
    ).fetchall()
    con.unregister("pieces")
    for place, *has in rows:
        found.hits += [
            (place, place, k, None) for k, yes in zip(found.kinds, has, strict=True) if yes
        ]


def _batches(files: Mapping[str, Path], closed: set[str], shape: Any) -> Iterator[Any]:
    import pyarrow as pa

    held: list[tuple[str, str]] = []
    for name, path in files.items():
        for piece in _pieces(name, path, closed):
            held.append((name, piece))
            if len(held) == AT_ONCE:
                yield pa.record_batch([*map(list, zip(*held, strict=True))], schema=shape)
                held = []
    if held:
        yield pa.record_batch([*map(list, zip(*held, strict=True))], schema=shape)


def _pieces(name: str, path: Path, closed: set[str]) -> Iterator[str]:
    """The text of a file, a byte to a letter: a key has no letters of any other kind."""
    with path.open("rb") as handle:
        try:
            for stream in _unpacked(handle, DEEP):
                last = b""
                while read := stream.read(PIECE):
                    yield (last + read).decode("latin-1")
                    last = read[-OVERLAP:]
        except BROKEN:
            closed.add(name)


def _unpacked(handle: BinaryIO, deep: int) -> Iterator[BinaryIO]:
    """The file itself, or each file that is packed in it."""
    stream = io.BufferedReader(handle)  # type: ignore[type-var]
    head = stream.peek(16)[:16]
    if head.startswith(CLOSED) or head[DUCKDB_AT:].startswith(DUCKDB):
        raise EOFError("its text is packed in a way that is not undone here")
    unpack = next((opened for mark, opened in PACKED if head.startswith(mark)), None)
    if not deep and (unpack or head.startswith(ZIP)):
        raise EOFError("it is packed deeper than is undone here")
    if unpack:
        yield from _unpacked(unpack(stream), deep - 1)
    elif head.startswith(ZIP):
        with zipfile.ZipFile(stream) as archive:
            yield from _members(archive, deep - 1)
    else:
        yield stream


def _members(archive: zipfile.ZipFile, deep: int) -> Iterator[BinaryIO]:
    """Each file of an archive that can be looked into, also after one that can't."""
    closed = None
    for member in archive.infolist():
        try:
            with archive.open(member) as inside:
                yield from _unpacked(inside, deep)  # type: ignore[arg-type]
        except BROKEN as exc:
            closed = exc
    if closed:
        raise closed
