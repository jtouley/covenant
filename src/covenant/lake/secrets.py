"""What looks like a key, a token or a password in files that are about to leave this machine.

`covenant push` asks this of every file before its first commit. A repository that sends files with
code of its own asks the same:

    from covenant.lake import secrets

    remote = project.config.remote
    secrets.refuse({"marts/orders.parquet": path}, remote.not_secret, remote.secret_shapes)

Parquet is read column by column: text, and each list, struct, map or JSON as text. Any other file
is read as text, inside gzip, bzip2, xz and zip too. DuckDB does the looking, all kinds in one pass,
and only what has a hit is asked which. A refusal names the place and the kind. The value is in no
message, since a refusal often ends in a log that others read.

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
from covenant.sqltext import literal, quote

# What a kind is called, and its shape as DuckDB's regular expressions have it.
KINDS: Mapping[str, str] = {
    "a private key": r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY",
    "an AWS key": r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b",
    "a GitHub token": r"\b(?:gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{50})",
    "a GitLab token": r"\bglpat-[A-Za-z0-9_-]{20}",
    "a Google key": r"\bAIza[A-Za-z0-9_-]{35}",
    "a Hugging Face token": r"\bhf_[A-Za-z0-9]{30}",
    "a model provider's key": (
        r"\bsk-(?:(?:ant|proj|svcacct|admin|or)-[A-Za-z0-9_-]{20}|[A-Za-z0-9]{32})"
    ),
    "a Slack token": r"\bxox[a-z]-[A-Za-z0-9-]{10}",
    "a Stripe key": r"\b[rs]k_(?:live|test)_[A-Za-z0-9]{16}",
    "an npm token": r"\bnpm_[A-Za-z0-9]{36}",
    "a PyPI token": r"\bpypi-AgE[A-Za-z0-9_-]{50}",
    "a signed web token": (r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10}"),
    "an address with a password": r"[a-z]://[^\s/:@]{1,200}:[^\s/:@]{3,200}@",
    # Six characters or more, of which one is a digit: "Password: Forgot it?" is on many a page.
    "a password by its name": (
        r"(?i:(?:(?:\b|_)(?:password|passwd|pwd|(?:api|secret|access)(?:[ _-]?access)?[ _-]?key"
        r"|(?:access|auth)[ _-]?token|secret)|\btoken)"
        r"\\*[\"']?\s{0,3}(?:[:=]|\bis\b)\s{0,3}\\*[\"']?"
        r"(?:[^\s\"'\\]{0,200}[0-9][^\s\"'\\]{5}|[^\s\"'\\]{5,200}[0-9]))"
    ),
}
# A type with one of these in it holds text, or may.
TEXT = re.compile("VARCHAR|JSON|BLOB|ENUM|VARIANT|UNION")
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
# What packs its text in a way that is not undone here.
CLOSED = (b"%PDF", b"7z\xbc\xaf\x27\x1c", b"\x28\xb5\x2f\xfd", b"Rar!")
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
    # The file, the place in it, the kind, and in how many rows; None where a file has no rows.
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

    found, excused = _Found({**KINDS, **{own.kind: own.shape for own in shapes}}), [*excused]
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


def _said(place: str, kind: str, rows: int | None) -> str:
    if rows is None:
        return f"{place} holds what looks like {kind}"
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

    rows, place = f"read_parquet({literal(str(path))}, hive_partitioning = false)", ""
    try:
        held = con.execute(f"DESCRIBE FROM {rows}").fetchall()
        columns = [column for column, kind, *_ in held if TEXT.search(kind)]
        found.places |= {f"{_place(name, path)}.{column}" for column in columns}
        for column in _with_a_hit(con, rows, columns, found.any):
            place = f"{_place(name, path)}.{column}"
            counts = _count(con, rows, [(column, shape) for shape in found.kinds.values()])
            found.hits += [
                (name, place, k, n) for k, n in zip(found.kinds, counts, strict=True) if n
            ]
    except duckdb.Error as exc:
        # Not in DuckDB's words, which may hold a value.
        raise ValueError(
            f"{name} can't be read ({type(exc).__name__}), so whether it holds a secret can't be "
            f"told and nothing was sent. Look at {path}"
        ) from None


def _with_a_hit(con: Any, rows: str, columns: list[str], shape: str) -> list[str]:
    counts = _count(con, rows, [(column, shape) for column in columns])
    return [column for column, n in zip(columns, counts, strict=True) if n]


def _count(con: Any, rows: str, asked: list[tuple[str, str]]) -> tuple[int, ...]:
    """How many rows have each shape in its column, all in one pass."""
    if not asked:
        return ()
    counts = ", ".join(
        f"count(*) FILTER (WHERE regexp_matches({quote(column)}::VARCHAR, {literal(shape)}))"
        for column, shape in asked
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
    if unpack and deep:
        yield from _unpacked(unpack(stream), deep - 1)
    elif head.startswith(ZIP) and deep:
        with zipfile.ZipFile(stream) as archive:
            for member in archive.infolist():
                with archive.open(member) as inside:
                    yield from _unpacked(inside, deep - 1)  # type: ignore[arg-type]
    else:
        yield stream
