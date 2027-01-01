"""Append-only local storage: raw responses under their SHA-256, and manifests.

    raw/<sha256>                          each response's bytes, exactly as sent
    landing/<source>/<load>.json          every load, accepted or not (landing.py)
    manifests/<source>/<version>.json     accepted loads, the only ones a build reads
    rejected/<source>.jsonl               the owner's decisions to set a load aside

From QuantFlux's store.py, in part after health-data-registry's store.py and access.py.
"""

import hashlib
import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl

from covenant.files import append_record, read_records, who

VERSION_PATTERN = r"^[0-9]{20}-[0-9a-f]{32}$"


class RawPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_url: HttpUrl
    retrieved_at: AwareDatetime
    raw_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    # When the publisher's server says it last changed the file, where it says so. Evidence, not
    # a fact: a file moved to another server carries the day of the move.
    last_modified: AwareDatetime | None = None


class Accepted(RawPayload):
    """What any accepted load's manifest names. A project whose own code reads a source, and no
    contract does, may add fields of its own here and name the class as its adapter type's
    `manifest`; only a Load is read by a build."""

    dataset_version: str = Field(pattern=VERSION_PATTERN)
    # The name of a file somebody loaded by hand. `source_url` is then the address the file stands
    # for and `retrieved_at` the moment it was loaded: the publisher sent nothing.
    by_hand: str | None = Field(default=None, exclude_if=lambda name: name is None)
    # When it was accepted, where that was not when it was fetched (ingest.reparse).
    accepted_at: AwareDatetime | None = Field(default=None, exclude_if=lambda at: at is None)


class Load(Accepted):
    """An accepted load: one period of one source, as one or more raw responses.

    The payload fields are the first response's. `pages` lists every response in order; an
    archive, which is one response, lists its `members` instead.
    """

    period: str = Field(pattern=r"^[0-9A-Za-z._-]{1,64}$")
    pages: tuple[RawPayload, ...] = ()
    # Rows over the source's tables, and of each by its contract's id; bytes of each file of an
    # archive. An older manifest may lack the first two.
    records: int | None = Field(default=None, ge=0)
    rows: dict[str, int] = Field(default={}, exclude_if=lambda rows: not rows)
    members: dict[str, int] = Field(default={}, exclude_if=lambda members: not members)
    # The limits it was taken by, and whose they are, where the project publishes one (limits.py).
    limits: dict[str, Any] | None = Field(default=None, exclude_if=lambda limits: limits is None)

    @property
    def payloads(self) -> tuple[RawPayload, ...]:
        return self.pages or (self,)


@dataclass(frozen=True)
class RawFetch:
    """One response, as fetched. `url` never holds a credential (fetch.redact_url)."""

    url: str
    content: bytes
    sha256: str
    retrieved_at: datetime
    last_modified: datetime | None = None

    def record(self) -> dict[str, str]:
        """What is written down about it, beside its bytes."""
        said = {"url": self.url, "sha256": self.sha256}
        said["retrieved_at"] = self.retrieved_at.astimezone(UTC).isoformat()
        if self.last_modified is not None:
            said["last_modified"] = self.last_modified.astimezone(UTC).isoformat()
        return said

    @classmethod
    def recorded(cls, said: Mapping[str, Any], content: bytes) -> "RawFetch":
        """The response a record tells of, with its bytes."""
        changed = said.get("last_modified")
        return cls(
            url=said["url"],
            content=content,
            sha256=said["sha256"],
            retrieved_at=datetime.fromisoformat(said["retrieved_at"]),
            last_modified=None if changed is None else datetime.fromisoformat(changed),
        )


class RawObjectCorrupt(ValueError):
    """A stored raw object is missing or does not hash to its name."""


def publish(path: Path, data: bytes) -> None:
    """Make a complete file visible without overwriting an existing entry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent) as temporary:
        temporary.write(data)
        temporary.flush()
        os.fsync(temporary.fileno())
        try:
            os.link(temporary.name, path)
        except FileExistsError:
            if path.read_bytes() != data:
                raise ValueError("Existing lake entry differs from incoming content") from None


def atomic_write(path: Path, text: str) -> None:
    """Write `text` whole or not at all: temporary file, fsync, rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def raw_problem(lake: Path, sha256: str) -> str | None:
    """Why raw/<sha256> cannot be trusted, or None when its bytes hash to its name.

    The file is hashed every time: a name is never taken on trust.
    """
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        return f"{sha256[:80]!r} is not a sha256"
    path = lake / "raw" / sha256
    if not path.is_file():
        return f"raw/{sha256} is missing from the lake"
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        return f"raw/{sha256} cannot be read ({exc.strerror or 'a read error'})"
    if digest != sha256:
        return f"raw/{sha256} holds other bytes than its name says"
    return None


def verify_raw(lake: Path, sha256s: list[str]) -> None:
    problems = [why for sha in dict.fromkeys(sha256s) if (why := raw_problem(lake, sha))]
    if problems:
        raise RawObjectCorrupt("; ".join(problems))


def write_raw(lake: Path, fetch: RawFetch) -> None:
    """Keep one response's bytes at raw/<sha256>; a stored one must still match."""
    if hashlib.sha256(fetch.content).hexdigest() != fetch.sha256:
        raise ValueError(f"sha256 mismatch for {fetch.url}")
    if (lake / "raw" / fetch.sha256).exists():
        verify_raw(lake, [fetch.sha256])
        return
    publish(lake / "raw" / fetch.sha256, fetch.content)


def new_version(retrieved_at: datetime) -> str:
    return f"{retrieved_at.astimezone(UTC):%Y%m%d%H%M%S%f}-{uuid4().hex}"


_MARKS: ContextVar[dict[str, Any] | None] = ContextVar("covenant_marks", default=None)


@contextmanager
def marked(**said: Any) -> Iterator[None]:
    """Fields of Accepted that ingestion knows and an adapter type is not asked for: every
    manifest saved within says them too, whichever type writes it."""
    token = _MARKS.set(said)
    try:
        yield
    finally:
        _MARKS.reset(token)


class SetAside(ValueError):
    """A load is one the owner set aside, sent again."""


def _holds(said: Mapping[str, Any]) -> tuple[Any, list[str]]:
    """What a manifest lists, whenever that was fetched: its period and its responses' bytes."""
    return said.get("period"), [page["raw_sha256"] for page in said.get("pages") or [said]]


def _refuse_set_aside(root: Path, source_id: str, entry: Accepted) -> None:
    now = _holds(entry.model_dump(mode="json"))
    for version, why in rejected(root, source_id).items():
        path = root / "manifests" / source_id / f"{version}.json"
        if path.is_file() and _holds(json.loads(path.read_bytes())) == now:
            raise SetAside(
                f"these are the bytes set aside as {version} ({why}). If they are right, take "
                f"that back with --restore {version}"
            )


def save_manifest[M: Accepted = Load](root: Path, source_id: str, entry: M) -> M:
    """Publish an accepted load's manifest. Only this makes a load readable, so what the owner set
    aside is refused here. A field left at its default is not written, so a manifest says nothing
    its load does not."""
    entry = entry.model_copy(update=_MARKS.get())
    _refuse_set_aside(root, source_id, entry)
    version = entry.dataset_version
    path = root / "manifests" / source_id / f"{version}.json"
    publish(path, entry.model_dump_json(exclude_defaults=True).encode())
    return entry


def _read_manifest[M: Accepted](path: Path, model: type[M]) -> M:
    entry = model.model_validate_json(path.read_bytes())
    if entry.dataset_version != path.stem:
        raise ValueError("Manifest version does not match its filename")
    return entry


def decisions(root: Path, source_id: str) -> list[dict[str, str]]:
    """Every reject and restore of a source's files, oldest first."""
    return read_records(root / "rejected" / f"{source_id}.jsonl")


def rejected(root: Path, source_id: str, by: datetime | None = None) -> dict[str, str]:
    """The versions set aside and why, as decided `by` a moment. The last decision on a version
    stands."""
    last = {
        entry["version"]: entry
        for entry in decisions(root, source_id)
        if by is None or datetime.fromisoformat(entry["at"]) <= by
    }
    return {v: e["reason"] for v, e in last.items() if e["action"] == "reject"}


def decide(
    root: Path,
    source_id: str,
    version: str,
    action: str,
    reason: str,
    model: type[Accepted] = Load,
) -> dict[str, str]:
    """Record the owner's decision to set a file aside, or to take that back.
    The log is only added to, and the file and its manifest stay as they were."""
    if not reason.strip():
        raise ValueError("Say why with --reason")
    manifest_by_version(root, source_id, version, model)
    if (version in rejected(root, source_id)) == (action == "reject"):
        state = "already" if action == "reject" else "not"
        raise ValueError(f"{version} is {state} set aside")
    entry = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "who": who(),
        "action": action,
        "version": version,
        "reason": reason.strip(),
    }
    append_record(root / "rejected" / f"{source_id}.jsonl", entry)
    return entry


def manifests[M: Accepted = Load](
    root: Path,
    source_id: str,
    model: type[M] = Load,  # type: ignore[assignment]  # M's own default
    *,
    newest_first: bool = False,
    decided_by: datetime | None = None,
) -> Iterator[M]:
    """Every accepted manifest of a source that was not set aside (`decided_by` a moment, or by
    now), oldest first unless asked otherwise."""
    paths = (root / "manifests" / source_id).glob("*.json")
    aside = rejected(root, source_id, decided_by)
    for path in sorted(paths, reverse=newest_first):
        if path.stem not in aside:
            yield _read_manifest(path, model)


def held_at[M: Accepted = Load](
    root: Path,
    source_id: str,
    moment: datetime,
    model: type[M] = Load,  # type: ignore[assignment]  # M's own default
) -> M | None:
    """The newest load fetched and accepted by a moment, leaving out what had been set aside by
    then: what a reader at that moment would have been given."""
    held = manifests(root, source_id, model, newest_first=True, decided_by=moment)
    return next((e for e in held if (e.accepted_at or e.retrieved_at) <= moment), None)


def newest_per_period(root: Path, source_id: str) -> list[Load]:
    """The newest accepted manifest of each period, in period order."""
    newest = {entry.period: entry for entry in manifests(root, source_id)}
    return [newest[period] for period in sorted(newest)]


def manifest_by_version[M: Accepted = Load](
    root: Path,
    source_id: str,
    dataset_version: str,
    model: type[M] = Load,  # type: ignore[assignment]  # M's own default
) -> M:
    if not re.fullmatch(VERSION_PATTERN, dataset_version):
        raise ValueError("Not a dataset version")
    path = root / "manifests" / source_id / f"{dataset_version}.json"
    if not path.is_file():
        raise ValueError(f"{source_id} has no dataset version {dataset_version}")
    return _read_manifest(path, model)


def read_raw(root: Path, sha256: str) -> bytes:
    """The bytes stored under a hash, refused unless they still have it."""
    try:
        raw = (root / "raw" / sha256).read_bytes()
    except OSError:
        raw = b""
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise RawObjectCorrupt(f"raw/{sha256} is missing or changed")
    return raw
