"""What looks like a key, a token or a password in files that are about to leave this machine.

`covenant push` asks this of every file before its first commit. A repository that sends files with
code of its own asks the same:

    from covenant.lake import secrets

    remote = project.config.remote
    secrets.refuse({"marts/orders.parquet": path}, remote.not_secret, remote.secret_shapes)

Parquet is read column by column: its name, text, bytes, and each list, struct, map or JSON as text,
and so are the notes in its metadata. Any other file is read as text, in UTF-16 too, and inside
gzip, bzip2, xz, zip and tar. What a file is called is looked at as well. DuckDB does the looking,
all kinds in one pass, and only what has a hit is asked which. A refusal names the place and the
kind. The value is in no message, since a refusal often ends in a log that others read.

Keys are found by their shape, so a password that stands by itself is not. A project adds the shapes
that only it knows, under remote: secret_shapes in covenant.yaml. No guess is made from how
random a text looks: a lake is full of hashes and ids that look the same.

From the scan of a repository's own release code, which looked at each value in Python.
"""

import base64
import binascii
import bz2
import gzip
import hashlib
import io
import lzma
import re
import sys
import tarfile
import zipfile
import zlib
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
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
# What packs its text in a way that is not undone here: also a table inside an archive, and lz4 in
# its two forms.
CLOSED = (
    *(b"%PDF", b"7z\xbc\xaf\x27\x1c", b"\x28\xb5\x2f\xfd", b"Rar!", PARQUET),
    *(b"\x04\x22\x4d\x18", b"\x02\x21\x4c\x18"),
)
# A few letters in UTF-16 or UTF-32, with or without its mark, once each letter is an `a`: empty
# bytes stand between them.
LETTERS = bytes(ord("a") if 9 <= byte < 127 else byte for byte in range(256))
WIDE = (b"a\0" * 8, b"a\0\0\0" * 8)
DUCKDB_AT, DUCKDB = 8, b"DUCK"
# What reading a damaged or a locked one ends in.
BROKEN = (
    *(OSError, EOFError, RuntimeError, zlib.error, lzma.LZMAError),
    *(zipfile.BadZipFile, tarfile.TarError),
)
SHOWN = 10
# What a refusal puts for a name that looks like a key itself. A mark after it tells two such names
# apart, so that an excuse for one is none for the next. Only a long random key gets one: whoever
# guesses at a password could try each guess against its mark.
HIDDEN = "<hidden"
MARKED = frozenset(KINDS) - {
    "a private key",
    "an address with a password",
    "a password by its name",
}
# Where Arrow keeps its own schema in a Parquet file, with the notes of each field.
ARROW = "ARROW:schema"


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
    # What each file is called in a message.
    called: dict[str, str] = field(default_factory=dict)
    places: set[str] = field(default_factory=set)
    # The file, the place in it, the kind, and what is said of it.
    hits: list[tuple[str, str, str, str]] = field(default_factory=list)
    closed: set[str] = field(default_factory=set)

    def hit(self, file: str, place: str, kind: str, how: str = "holds", rows: int = 0) -> None:
        counted = f" in {rows:,} row{'' if rows == 1 else 's'}" if rows else ""
        one = (file, place, kind, f"{place} {how} what looks like {kind}{counted}")
        if one not in self.hits:
            self.hits.append(one)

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
        _look_at_files(con, files, tables, found)
        for name, path in tables.items():
            _look_in_table(con, name, path, found)
        _look_in_texts(con, {n: p for n, p in files.items() if n not in tables}, found)
    _tell(found, excused)
    hits = [hit for hit in found.hits if not any(_covers(one, hit) for one in excused)]
    if not hits:
        return
    said = [told for *_, told in hits]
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


def _covers(excuse: NotSecret, hit: tuple[str, str, str, str]) -> bool:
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
        few = ", ".join(sorted(found.called[name] for name in found.closed)[:SHOWN])
        _warn(f"{len(found.closed)} file(s) could not be looked into for secrets: {few}")


def _warn(said: str) -> None:
    print(said, file=sys.stderr)


def _begins(path: Path, mark: bytes) -> bool:
    with path.open("rb") as handle:
        return handle.read(len(mark)) == mark


def _place(name: str, path: Path, tables: Collection[str]) -> str:
    """A table by its name, which its file bears here, whatever it is called there. Any other file
    by its whole path: an excuse for one is none for its namesake in another folder. So is a
    Parquet file of the project's own, which keeps its folder and its name on the way."""
    kept = "/" in name and path.as_posix().endswith(f"/{name}")
    return path.stem if name in tables and not kept and TABLE.fullmatch(path.stem) else name


def _look_at_files(
    con: Any, files: Mapping[str, Path], tables: Collection[str], found: _Found
) -> None:
    """Look at what the files are called, and give each its place. A hit is in no message."""
    found.called = {name: _place(name, path, tables) for name, path in files.items()}
    if not _fit(con, "\n".join([*found.called, *found.called.values()]), [found.any])[0]:
        return
    for name, place in [*found.called.items()]:
        if kinds := _kinds(con, f"{name}\n{place}", found):
            parts = [_hide(part, _kinds(con, part, found)) for part in place.split("/")]
            shown = "/".join(parts)
            found.called[name] = shown = _hide(shown, _kinds(con, shown, found))
            for kind in kinds:
                found.hit(name, shown, kind, "has a name that holds")


def _hide(name: str, kinds: Collection[str]) -> str:
    """A name as a message may say it, where it holds what looks like these kinds."""
    if not kinds:
        return name
    mark = f" {hashlib.sha256(name.encode()).hexdigest()[:4]}" if MARKED.issuperset(kinds) else ""
    return f"{HIDDEN}{mark}>"


def _look_in_table(con: Any, name: str, path: Path, found: _Found) -> None:
    import duckdb

    rows = f"read_parquet({file_literal(path)}, hive_partitioning = false)"
    table = found.called[name]
    try:
        _look_at_notes(con, name, path, found)
        held = con.execute(f"DESCRIBE FROM {rows}").fetchall()
        # What a place is called: a column's name that looks like a key is in no message either.
        called = _look_at_names(con, name, table, [(c, kind) for c, kind, *_ in held], found)
        texts = {column: _as_text(column, kind) for column, kind, *_ in held if TEXT.search(kind)}
        found.places |= {called[column] for column in texts}
        for column in _with_a_hit(con, rows, texts, found.any):
            counts = _count(con, rows, [(texts[column], shape) for shape in found.kinds.values()])
            for kind, rows_ in zip(found.kinds, counts, strict=True):
                if rows_:
                    found.hit(name, called[column], kind, rows=rows_)
    except duckdb.Error as exc:
        # Not in DuckDB's words, which may hold a value.
        raise ValueError(
            f"{table} can't be read ({type(exc).__name__}), so whether it holds a secret can't be "
            f"told and nothing was sent. Look at {path if HIDDEN not in table else 'its file'}"
        ) from None


def _look_at_notes(con: Any, name: str, path: Path, found: _Found) -> None:
    """Look at the metadata of a table's file, where a writer puts what it likes."""
    noted = con.execute(
        f"SELECT decode(key), value FROM parquet_kv_metadata({file_literal(path)})"
    ).fetchall()
    if not noted:
        return
    held = [part.decode("latin-1") for key, value in noted for part in (key.encode(), value)]
    try:
        held += [base64.b64decode(value).decode("latin-1") for key, value in noted if key == ARROW]
    except binascii.Error:
        found.closed.add(name)
    for kind in _kinds(con, "\n".join(held), found):
        found.hit(name, found.called[name], kind, "holds in its metadata")


def _look_at_names(
    con: Any, name: str, table: str, held: list[tuple[str, str]], found: _Found
) -> dict[str, str]:
    """Look at the columns' names, and at those inside a struct, which its type holds. A hit is
    the table's own. Gives what to call each column's place."""
    found.places.add(table)
    called = {column: f"{table}.{column}" for column, _ in held}
    texts = [f"{column} {kind}" for column, kind in held]
    if not _fit(con, "\n".join(texts), [found.any])[0]:
        return called
    for n, (text, column) in enumerate(zip(texts, called, strict=True), 1):
        for kind in _kinds(con, text, found):
            found.hit(name, table, kind, "has a column whose name holds")
            called[column] = f"{table}.column {n}"
    return called


def _kinds(con: Any, text: str, found: _Found) -> list[str]:
    """The kinds that a short text holds."""
    if not _fit(con, text, [found.any])[0]:
        return []
    fits = _fit(con, text, found.kinds.values())
    return [kind for kind, yes in zip(found.kinds, fits, strict=True) if yes]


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

    found.places |= {found.called[name] for name in files}
    shape = pa.schema([("place", pa.string()), ("text", pa.string())])
    reader = pa.RecordBatchReader.from_batches(shape, _batches(files, found.closed, shape))
    con.register("pieces", reader)
    held = ", ".join(f"bool_or(regexp_matches(text, {literal(s)}))" for s in found.kinds.values())
    rows = con.execute(
        f"SELECT place, {held} FROM pieces WHERE regexp_matches(text, {literal(found.any)}) "
        "GROUP BY place ORDER BY place"
    ).fetchall()
    con.unregister("pieces")
    for name, *has in rows:
        for kind, yes in zip(found.kinds, has, strict=True):
            if yes:
                found.hit(name, found.called[name], kind)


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
    """The text of a file, a byte to a letter: a key has no letters of any other kind. Text of two
    bytes to a letter is read as that too, from an even and from an odd byte."""
    with path.open("rb") as handle:
        try:
            for piece in _unpacked(handle, DEEP):
                yield piece.decode("latin-1")
                if b"\0" in piece and any(run in piece.translate(LETTERS) for run in WIDE):
                    yield piece.replace(b"\0", b"").decode("latin-1")
                    for order in ("utf-16-le", "utf-16-be"):
                        yield from (piece[at:].decode(order, "replace") for at in (0, 1))
        except BROKEN:
            closed.add(name)


def _read(stream: BinaryIO) -> Iterator[bytes]:
    last = b""
    while read := stream.read(PIECE):
        yield last + read
        last = read[-OVERLAP:]


def _unpacked(handle: BinaryIO, deep: int) -> Iterator[bytes]:
    """The file itself in pieces, or each file that is packed in it. A tar is both: what stands
    beside its files is in no other place, and a file has to be read from its own first letter."""
    stream: Any = io.BufferedReader(handle)
    head = stream.read(tarfile.BLOCKSIZE)
    stream.seek(0)
    if head.startswith(CLOSED) or head[DUCKDB_AT:].startswith(DUCKDB):
        raise EOFError("its text is packed in a way that is not undone here")
    unpack = next((opened for mark, opened in PACKED if head.startswith(mark)), None)
    zipped, tarred = head.startswith(ZIP), _is_tar(head)
    if not (unpack or zipped):
        yield from _read(stream)
    if not deep and (unpack or zipped or tarred):
        raise EOFError("it is packed deeper than is undone here")
    if unpack:
        yield head  # where gzip writes what the file was called
        yield from _unpacked(unpack(stream), deep - 1)
    elif zipped:
        with zipfile.ZipFile(stream) as archive:
            files = archive.infolist()
            names = (part for f in files for part in (f.filename.encode(), f.comment))
            yield b"\n".join([archive.comment, *names])
            yield from _members(files, archive.open, deep - 1)
    elif tarred:
        stream.seek(0)
        # Past what is no header too, where tar itself would stop without a word.
        with tarfile.open(fileobj=stream, mode="r:", ignore_zeros=True) as tar:
            yield from _members((f for f in tar if f.isfile()), tar.extractfile, deep - 1)


def _is_tar(head: bytes) -> bool:
    """By its sum, which each header in a tar has: the oldest kind has no mark."""
    try:
        return bool(tarfile.TarInfo.frombuf(head, "utf-8", "surrogateescape"))
    except tarfile.HeaderError:
        return False


def _members(files: Iterable[Any], opened: Callable[[Any], Any], deep: int) -> Iterator[bytes]:
    """Each file of an archive that can be looked into, also after one that can't."""
    closed = None
    for file in files:
        try:
            with opened(file) as inside:
                yield from _unpacked(inside, deep)
        except BROKEN as exc:
            closed = exc
    if closed:
        raise closed
