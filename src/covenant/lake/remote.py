"""Keep the lake somewhere off this machine (`covenant push`, `covenant pull`).

A lost disk would take what no publisher sends again: files as they were on the day, and the
record of which build was served when. `remote:` in covenant.yaml says which store, and which
dataset there holds what: some sources, or some files.

- Every read and every commit first asks the store whether the dataset is private, and a push or a
  pull asks once more when it is done. A public one is refused, and a missing one is created
  private. What a person makes public while a commit is under way is public until the next question.
- Raw bytes go first, then the logs of files set aside, then the manifests that name either. So
  whatever stops a push or a pull, no manifest is there without its bytes, or without the decision
  that sets it aside. Raw files and manifests never change, so only missing ones are sent.
- What is to be sent is looked through for keys and tokens first, and one that looks like it
  refuses the push before its first commit (secrets.py).
- A raw file is hashed before it is sent and after it is fetched: a damaged one never becomes the
  copy, nor comes back from it.
- Every commit names the state it was worked out from, so a push from another machine in between
  is found by the store and nothing of either is lost.
- A log keeps every line of both sides, by the time each was written. A pull does that to this
  lake's logs of files set aside and of runs, so a load one machine set aside is read by none.
- Files under `fixed:` are a ledger: a push is refused when one there is missing here or is another
  one, since two machines wrote two of them, and all that is new goes in one commit.
- The record of a load changes once more, when a refused load is accepted. The further one stands.
- The served tables of the build in use go in one commit, and are taken only by a lake that has no
  build: first the tables, and once they are whole here every line of the serving log and LATEST.
  A log without its build would have the next one compared with nothing. A push is refused where
  the dataset's serving log has a line that this lake lacks, or where the build in use here was
  never compared with the one in use there (build/kept.py).
- A lake that follows the dataset (follow.py) takes up a newer build in place of the one it has, as
  far as every line of its own serving log is in the dataset's: it then served nothing of its own.
- Anything else a pull finds here stays as it is.

`store` is `huggingface` (huggingface.py), or `package.module:Class` for a store of the project's
own with the methods of Store.

From QuantFlux's backup.py, ported from health-data-registry; the state of a commit is from
wine-registry's lake.py.
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from fnmatch import fnmatch
from functools import partial
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import IO, Any, Protocol

from covenant import broken_rows
from covenant.build import kept as kept_build
from covenant.build import release
from covenant.contracts import Tables, load_tables, named_sources
from covenant.files import append_record
from covenant.lake import exports, secrets
from covenant.lake.sources import load_catalog, refuse_barred
from covenant.lake.store import atomic_write, raw_problem
from covenant.project import Dataset, Export, NotSecret, Project, Remote, SecretShape, load_named

PER_COMMIT = 500
# What a run leaves in its folder: the first where it passed.
_RECORDS = ("manifest.json", "failure.json")
# The folders a source's files are in. They go to the dataset that lists the source.
OF_SOURCES = ("raw", "landing", "manifests", "rejected")
# How long a push or a pull waits before each further try, in seconds.
WAITS_S = (2, 5, 15, 30, 60)
# In builds/: what a lake that follows did (follow.py). It `bring`s a build, `use`s one in the place
# of another, and a person may `keep` one that it brought.
FOLLOWED = "followed.jsonl"
# The folder of a look, which holds the lake's lock: whoever finds one and has the lock may take it
# away. That of a pull is of one that was killed once it is this old.
FOLLOWING = ".follow-"
KILLED_AFTER_S = 24 * 3600
# How long a build stays once it is neither in use nor the one before, for who still reads it.
LEFT_FOR_S = 24 * 3600
STORES = {"huggingface": "covenant.lake.huggingface:HuggingFace"}


class RemoteError(ValueError):
    """The store could not be reached, or refused the request."""


class Unsteady(RemoteError):
    """The store was busy, or the connection dropped: the same request may go through later."""


class Missing(RemoteError):
    """The store has no such dataset, or does not show it to this key."""


class NotPrivate(ValueError):
    """The dataset could not be shown to be private, so nothing was sent or read."""


class AnotherLedger(ValueError):
    """The dataset's files that never change are not this lake's, so nothing was sent."""


class Damaged(ValueError):
    """The dataset's copy of a build is not the one that was built."""


class Store(Protocol):
    """Where datasets are kept. A state is the store's own name for one version of a dataset."""

    def owner(self) -> str:
        """The account the key in the environment belongs to."""

    def exists(self, dataset: str) -> bool: ...

    def create_private(self, dataset: str) -> None: ...

    def state(self, dataset: str) -> tuple[bool, str]:
        """Whether the store says the dataset is private, and its state."""

    def files(self, dataset: str, state: str) -> set[str]: ...

    def ids(self, dataset: str, state: str) -> Mapping[str, str]:
        """The ID Git gives each file, or the SHA-256 of one that is kept outside Git. Asked only
        of a dataset that lists files under `fixed:`."""

    def commit(self, dataset: str, files: Mapping[str, Path], message: str, after: str) -> str:
        """Add the files in one step and give the new state. Refused if the state is not `after`."""

    def fetch(self, dataset: str, name: str, state: str, folder: Path) -> Path:
        """One file of the dataset, saved somewhere under `folder`."""


def open_store(config: Remote) -> Store:
    store: Store = load_named(STORES.get(config.store, config.store), "remote")()
    return store


def private_state(store: Store, dataset: str) -> str:
    """The dataset's state, once the store says it is private."""
    private, state = store.state(dataset)
    if private is not True:
        raise NotPrivate(f"{dataset} is not private; nothing was sent or read")
    return state


def _still_private(store: Store, dataset: str, moved: int, what: str) -> None:
    """Asked again as the work goes on, since a dataset may be made public meanwhile."""
    try:
        private_state(store, dataset)
    except NotPrivate:
        raise NotPrivate(
            f"{dataset} is not private any more; {what} stopped after {moved} file(s). Make it "
            "private again, and take what it holds as seen"
        ) from None


# --------------------------------------------------------- what a dataset holds


def _raw_named(lake: Path, sources: Iterable[str]) -> set[str]:
    """The raw files these sources' manifests and landing files name. raw/ is shared by every
    source, and one source's bytes never go to another's dataset."""
    found: set[str] = set()
    for source in sources:
        for path in (lake / "manifests" / source).glob("*.json"):
            entry = json.loads(path.read_text(encoding="utf-8"))
            found |= {page["raw_sha256"] for page in entry.get("pages") or [entry]}
        for path in (lake / "landing" / source).glob("*.json"):
            landed = json.loads(path.read_text(encoding="utf-8"))
            found |= {fetch["sha256"] for fetch in landed["fetches"]}
    return {f"raw/{sha}" for sha in found}


def _under(lake: Path, patterns: Iterable[str]) -> set[str]:
    return {
        path.relative_to(lake).as_posix()
        for pattern in patterns
        for path in lake.glob(pattern)
        if path.is_file() and path.name != broken_rows.FILE  # keys of rows stay on this machine
    }


def kept(lake: Path, dataset: Dataset) -> tuple[set[str], set[str]]:
    """The files of this lake the dataset keeps, by their names there: those that never change, and
    those that grow."""
    manifests = _under(lake, (f"manifests/{s}/*.json" for s in dataset.sources))
    growing = [f"landing/{s}/*.json" for s in dataset.sources]
    growing += [f"rejected/{s}.jsonl" for s in dataset.sources]
    fixed = _raw_named(lake, dataset.sources) | manifests | _under(lake, dataset.fixed)
    if dataset.served:
        growing += [kept_build.LOG, kept_build.RUNS]
        if release.latest_id(lake / "builds"):
            growing.append(kept_build.LATEST)
        # Each build that was in use at a push or waited for the owner, with those that a pull or
        # `adopt` brought.
        for folder in sorted((lake / "builds").glob(f"*/{kept_build.TABLES}")):
            named = [
                *kept_build.names(folder.parent),
                *kept_build.incremental_names(folder.parent),
            ]
            parts = filter(kept_build.is_name, named)
            fixed |= {file for file in parts if (lake / kept_build.name_here(file)).is_file()}
            growing.append(f"builds/{folder.parent.name}/{kept_build.NOT_KEPT}")
    more = _under(lake, [*growing, *dataset.files])
    return fixed, {*kept_build.names_there(lake, more)} if dataset.served else more


def listed(name: str, patterns: Iterable[str]) -> bool:
    """Whether a file of a dataset fits one of these patterns."""
    # fnmatch's * also crosses folders, as ** does for Path.glob.
    return any(fnmatch(name, pattern.replace("**/", "")) for pattern in patterns)


def _belongs(name: str, dataset: Dataset) -> bool:
    """Whether a file there is one this dataset keeps, so nothing else lands here."""
    if Path(name).is_absolute() or ".." in Path(name).parts:
        return False
    folder, _, rest = name.partition("/")
    if dataset.served and (kept_build.is_name(name) or name in (kept_build.LOG, kept_build.RUNS)):
        return True
    if not dataset.sources:
        return listed(name, [*dataset.files, *dataset.fixed]) and folder not in OF_SOURCES
    if folder == "raw":
        return len(rest) == 64 and rest.isalnum()
    owned = rest.removesuffix(".jsonl") if folder == "rejected" else rest.split("/")[0]
    return folder in OF_SOURCES and owned in dataset.sources


# ---------------------------------------------------------------- push and pull


def _merged(own: bytes, copy: bytes) -> bytes:
    """A log with the lines of its copy that it lacks. After the lines both begin with, they stand
    by the time each was written, as the last decision on a file is the one that holds."""
    lines, others = own.splitlines(), copy.splitlines()
    lacking = Counter(others) - Counter(lines)
    if not lacking:
        return own
    shared = 0
    while lines[shared : shared + 1] == others[shared : shared + 1]:
        shared += 1
    # The later ones of a line that is there several times: the copy's first ones are shared.
    added: list[bytes] = []
    for line in reversed(others):
        if lacking[line]:
            lacking[line] -= 1
            added.insert(0, line)
    rest = sorted([*lines[shared:], *added], key=_written_at)
    return b"".join(line + b"\n" for line in [*lines[:shared], *rest])


def _written_at(line: bytes) -> str:
    try:
        return str(json.loads(line)["at"])
    except (ValueError, KeyError, TypeError):
        return ""  # no log of covenant's own; such lines keep their order


def _progress(landed: Path) -> tuple[bool, int]:
    """How far a load's record says it got: accepted or not, then the responses it holds."""
    record: dict[str, Any] = json.loads(landed.read_text(encoding="utf-8"))
    return record.get("manifest") is not None, len(record["fetches"])


def _batches(names: Iterable[str]) -> Iterator[list[str]]:
    """Raw bytes, then the logs of files set aside, then all that names either."""
    first = {"raw": 0, "rejected": 1}
    groups: dict[int, list[str]] = {0: [], 1: [], 2: []}
    for name in sorted(names):
        groups[first.get(name.partition("/")[0], 2)].append(name)
    for group in groups.values():
        for start in range(0, len(group), PER_COMMIT):
            yield group[start : start + PER_COMMIT]


def _fetched(store: Store, dataset: str, state: str, folder: Path, file: str) -> Path:
    return store.fetch(dataset, file, state, folder)


def _changed(lake: Path, file: str, there: set[str], fetch: Callable[[str], Path]) -> Path | None:
    """What to send for a file that may change and is there already; None when that one stands."""
    if file.endswith(".jsonl"):
        got = fetch(file)
        copy = got.read_bytes()
        merged = _merged(copy, (lake / file).read_bytes())
        got.write_bytes(merged)
        return got if merged != copy else None
    if file.startswith("landing/"):
        record = json.loads((lake / file).read_text(encoding="utf-8"))
        accepted = f"manifests/{file.split('/')[1]}/{record.get('manifest')}.json"
        # A load's record goes before its manifest, so with that one there, so is the record.
        further = accepted not in there and _progress(lake / file) > _progress(fetch(file))
        return lake / file if further else None
    if file == kept_build.LATEST and fetch(file).read_bytes() == (lake / file).read_bytes():
        return None
    return lake / kept_build.name_here(file)


def is_the_file(path: Path, given: str) -> bool:
    if not path.is_file():
        return False
    body = path.read_bytes()
    in_git = hashlib.sha1(b"blob %d\0" % len(body) + body, usedforsecurity=False)
    return given in (in_git.hexdigest(), hashlib.sha256(body).hexdigest())


def _refuse_another_ledger(store: Store, lake: Path, name: str, state: str, held: Dataset) -> None:
    if not held.fixed:
        return
    there = {file: given for file, given in store.ids(name, state).items() if _belongs(file, held)}
    ledger = [file for file in there if listed(file, held.fixed)]
    if other := [file for file in ledger if not is_the_file(lake / file, there[file])]:
        raise AnotherLedger(
            f"{name} holds {len(other)} file(s) under fixed: that this lake lacks or has with "
            "other bytes, so another machine went on without it; nothing was sent. Pull into a "
            "new lake and go on from there"
        )


def _refuse_strangers(name: str, there: set[str]) -> None:
    if others := kept_build.strangers(there):
        raise ValueError(
            f"{name} holds {len(others)} file(s) that covenant didn't put there among the tables "
            f"that it keeps, such as {others[0]}. Whoever reads {others[0].split('/')[0]}/ would "
            "take them for one; nothing was sent. Move them to another folder of the dataset"
        )


def _refuse_unseen_builds(
    lake: Path, name: str, there: set[str], fetch: Callable[[str], Path]
) -> None:
    """The dataset's build is the one that others compare with, and its log says what was taken
    back. Where this lake lacks a line of that log, its own in place would hide both. So would a
    build that is older than this lake's own log, as where LATEST was put back by hand."""
    log = release.serving_log(lake / "builds")
    latest = release.latest_id(lake / "builds")
    if latest and (last := release.in_use(log)) not in (None, latest):
        raise AnotherLedger(
            f"builds/LATEST names {latest} and the last line of builds/serving_log.jsonl names "
            f"{last}, so which build is in use can't be told; nothing was sent. Serve the "
            "right one: covenant rollback BUILD --reason WHY"
        )
    if lost := release.lost(lake / "builds"):
        raise AnotherLedger(f"{lost}. Nothing was sent")
    own = lake / kept_build.LOG
    here = own.read_text(encoding="utf-8").splitlines() if own.is_file() else []
    served = (
        fetch(kept_build.LOG).read_text(encoding="utf-8").splitlines()
        if kept_build.LOG in there
        else []
    )
    if missing := [line for line in served if line not in {*here}]:
        raise AnotherLedger(
            f"the serving log of {name} has {len(missing)} line(s) that this lake lacks, since "
            "another machine served or took back a build; nothing was sent. Pull into a new lake, "
            "and build there"
        )
    if latest is None or kept_build.LATEST not in there:
        return
    base = fetch(kept_build.LATEST).read_text(encoding="utf-8").strip()
    known = {*served}
    moves = [json.loads(line) for line in here if line and line not in known]
    if latest not in release.compared(moves, base):
        raise AnotherLedger(
            f"{latest} was served here without being compared with {base}, which is in use in "
            f"{name}, so rows that it lost would not show; nothing was sent. Pull into a new lake, "
            "and build there"
        )


def _exported(
    lake: Path,
    dataset: Dataset,
    there: set[str],
    fetch: Callable[[str], Path],
    folder: Path,
    memory_limit: str,
    never: Collection[str],
    barred: Collection[str],
) -> dict[str, Path]:
    """The files that go with what happened here since the last push."""
    if not dataset.exports:
        return {}
    log, runs = (
        fetch(name).read_bytes() if name in there else b""
        for name in (kept_build.LOG, kept_build.RUNS)
    )
    return exports.files(
        exports.events(lake, log, runs),
        dataset.exports,
        folder,
        own_folders=OF_SOURCES,
        memory_limit=memory_limit,
        never=never,
        barred=barred,
    )


def _refuse_secrets(
    lake: Path,
    name: str,
    sending: Mapping[str, Path],
    asked: tuple[Iterable[NotSecret], Iterable[SecretShape]],
    limit: str,
) -> None:
    try:
        secrets.refuse(sending, *asked, memory_limit=limit)
    except secrets.SecretFound as exc:
        for build_id in {b for file in exc.files if (b := kept_build.build_of(file))}:
            kept_build.take_back(lake / "builds" / build_id)
        raise secrets.SecretFound(f"{name}: {exc}", exc.files) from None


def push(
    store: Store,
    lake: Path,
    name: str,
    dataset: Dataset,
    *,
    memory_limit: str = "6GB",
    never: Collection[str] = (),
    barred: Mapping[str, str] = MappingProxyType({}),
    not_secret: Iterable[NotSecret] = (),
    secret_shapes: Iterable[SecretShape] = (),
) -> int:
    """Send what the dataset lacks; how many files were sent. A missing dataset is made even when
    this lake has nothing for it yet, so that a pull finds one. `never` names the tables that are
    not copied, nor written by an export, beside those that each build says so of, and `barred` the
    builds of which nothing is, each with why. `not_secret` are the places that may hold what looks
    like a key, and `secret_shapes` what else looks like one."""
    if dataset.served:
        for tables in (lake / "builds").glob(f"*/{kept_build.TABLES}"):
            kept_build.leave_out(tables.parent, never)
    fixed, growing = kept(lake, dataset)
    kept_back = {f: b for f in fixed | growing if (b := _build_under(f)) in barred}
    fixed, growing = fixed - kept_back.keys(), growing - kept_back.keys()
    if not store.exists(name):
        store.create_private(name)
    state = private_state(store, name)
    there = store.files(name, state)
    _refuse_another_ledger(store, lake, name, state, dataset)
    raw = sorted(file.removeprefix("raw/") for file in fixed - there if file.startswith("raw/"))
    if bad := [why for sha in raw if (why := raw_problem(lake, sha))]:
        raise ValueError(
            f"{len(bad)} raw file(s) can't be kept, so nothing was sent: {bad[0]}. Put it back "
            "from another copy, or delete what is there and load the same file again"
        )
    with TemporaryDirectory(prefix="covenant-push-") as folder:
        fetch = partial(_fetched, store, name, state, Path(folder))
        if dataset.served:
            fixed = kept_build.as_kept(fixed, there)
            _refuse_strangers(name, there)
            _refuse_unseen_builds(lake, name, there, fetch)
        # Before the logs are merged in place of the copies they are told from.
        sending = _exported(lake, dataset, there, fetch, Path(folder), memory_limit, never, barred)
        sending |= {f: lake / kept_build.name_here(f) for f in (fixed | growing) - there}
        for file in sorted(growing & there):
            if path := _changed(lake, file, there, fetch):
                sending[file] = path
        _refuse_secrets(lake, name, sending, (not_secret, secret_shapes), memory_limit)
        sent = 0
        # A push that breaks off never leaves a part of a ledger's day, or of a build.
        whole = dataset.fixed or dataset.served
        for batch in [sorted(sending)] if whole and sending else _batches(sending):
            _still_private(store, name, sent, "the push")
            files = {file: sending[file] for file in batch}
            state = store.commit(name, files, f"Lake: {len(batch)} files", state)
            sent += len(batch)
        if sent:
            _still_private(store, name, sent, "the push")
    _say_kept_back({str(build) for build in kept_back.values()}, barred, name, there)
    if still := kept_build.holding(there, never):
        print(
            f"{name} has {len(still)} file(s) from before that hold or may hold "
            f"{', '.join(sorted(never))}, such as {still[0]}. Its contract says keepNoCopy now, "
            "and covenant deletes nothing in a dataset: delete them there, and from its history",
            file=sys.stderr,
        )
    return len(sending)


def _build_under(file: str) -> str | None:
    """The build that a file is of, also one that `files:` lists from its folder."""
    if build_id := kept_build.build_of(file):
        return build_id
    root, _, rest = file.partition("/")
    return rest.partition("/")[0] if root == "builds" else None


def _say_kept_back(
    builds: Collection[str], barred: Mapping[str, str], name: str, there: Collection[str]
) -> None:
    before = {_build_under(file) for file in there}
    for build_id in sorted(builds):
        more = (
            f". {name} has files of it from before, and covenant deletes nothing in a dataset: "
            "where the terms allow no copy, delete them there, and from its history"
        )
        said = f"{build_id} was not sent: {barred[build_id]}{more if build_id in before else ''}"
        print(said, file=sys.stderr)


@contextmanager
def _damaged(build_id: str) -> Iterator[None]:
    """What the owner does about a copy that is not whole. Nothing is fetched in here: a store that
    is busy says nothing of the copy."""
    from covenant.build.run import ManifestNewer  # which reads the lake through this package

    try:
        yield
    except ManifestNewer:
        raise
    except (ValueError, TypeError, AttributeError) as exc:
        raise Damaged(
            f"{exc}. Delete builds/{build_id}/ and each folder build={build_id} in the dataset, "
            "then covenant push from a machine that has that build"
        ) from None


def _take_build(
    lake: Path,
    there: set[str],
    fetch: Callable[[str], Path],
    staging: Path,
    build_id: str,
    limit: str,
    never: Collection[str],
    fits: Callable[[Path], None] = lambda directory: None,
) -> int:
    """Bring the kept files of one build, without the tables of `never`; how many. It is put
    together under `staging` and moved to its place whole, so a pull that is killed leaves no part
    of one there. `fits` is shown its folder while only its manifest is in it, and may refuse."""
    from covenant.build.run import read_manifest  # which reads the lake through this package

    made = staging / "whole"  # laid out as a lake is

    def take(part: str) -> None:
        got, target = fetch(part), made / kept_build.name_here(part)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(got, target)

    first = f"builds/{build_id}/manifest.json"
    if first not in there:
        raise kept_build.NotKept(f"the dataset keeps no copy of {build_id}: it lacks {first}")
    take(first)
    directory, place = (root / "builds" / build_id for root in (made, lake))
    if (left_out := f"builds/{build_id}/{kept_build.NOT_KEPT}") in there:
        take(left_out)
    with _damaged(build_id):
        read_manifest(made, build_id)
        kept_build.leave_out(directory, never)
        parts = kept_build.names(directory)
        if kept_build.is_older_copy(there, build_id):
            parts = [f"builds/{build_id}/{part}" for part in (*kept_build.PARTS, kept_build.SERVED)]
        if missing := sorted(set(parts) - there):
            raise ValueError(f"the copy of {build_id} lacks {', '.join(missing)}")
        # What a build here goes on from. One that lacks it works those tables out in full.
        parts += sorted({*kept_build.incremental_names(directory)} & there)
    fits(directory)
    for part in parts:
        if part != first:
            take(part)
    with _damaged(build_id):
        kept_build.take(directory, limit)
    if place.exists():
        shutil.rmtree(place)  # a run here that did not pass, or a build whose tables are gone
    directory.rename(place)
    return len(parts)


def pull_build(
    store: Store,
    lake: Path,
    name: str,
    build_id: str,
    *,
    memory_limit: str = "6GB",
    never: Collection[str] = (),
) -> None:
    """Bring one build that the dataset keeps, beside what is here, to go back to. No build runs
    meanwhile, as it may be this one."""
    from covenant.build.run import one_at_a_time  # which reads the lake through this package

    if kept_build.is_here(lake / "builds" / build_id):
        _keep(lake, build_id)
        return
    state = private_state(store, name)
    there = kept_build.of_builds(store.files(name, state))
    with one_at_a_time(lake), TemporaryDirectory(dir=lake, prefix=".pull-") as staging:
        fetch = partial(_fetched, store, name, state, Path(staging))
        _keep(lake, build_id)
        _take_build(lake, there, fetch, Path(staging), build_id, memory_limit, never)


def take_newer(
    store: Store,
    lake: Path,
    name: str,
    state: str,
    fits: Callable[[Path], None],
    *,
    memory_limit: str = "6GB",
    never: Collection[str] = (),
) -> None:
    """Take up the build that is in use in the dataset at one state, where that is a newer one than
    the one here. Newer is what the publisher's log says, so a build that they went back to is one.
    `fits` refuses a build that whoever reads here can't use. LATEST moves last."""
    from covenant.build.run import one_at_a_time  # which reads the lake through this package

    listed = store.files(name, state)
    there, builds = kept_build.of_builds(listed), lake / "builds"
    if kept_build.LATEST not in there:
        raise ValueError(f"{name} names no build in use yet. covenant push sends the one that is")
    with one_at_a_time(lake), TemporaryDirectory(dir=lake, prefix=FOLLOWING) as staging:
        fetch = partial(_fetched, store, name, state, Path(staging))
        build_id = _in_use_there(name, fetch)
        log = fetch(kept_build.LOG).read_bytes() if kept_build.LOG in listed else b""
        before = release.latest_id(builds)
        _refuse_own_moves(lake, name, log, build_id)
        if build_id != before:
            if kept_build.is_here(builds / build_id):
                fits(builds / build_id)
                if kept_build.only_served(builds / build_id):
                    kept_build.check(builds / build_id, memory_limit)
            else:
                # Written first: a build that no line names would stay for good.
                if not _brought(_followed(lake), build_id):
                    _note(lake, "bring", build_id)
                _take_build(lake, there, fetch, Path(staging), build_id, memory_limit, never, fits)
            _still_private(store, name, len(kept_build.names(builds / build_id)), "the pull")
        # Before LATEST, as in every pull. Stopped between the two, the next look goes on from here.
        _grow(lake / kept_build.LOG, log)
        if build_id != before:
            _note(lake, "use", build_id, before=before)
            atomic_write(lake / kept_build.LATEST, build_id + "\n")


def _in_use_there(name: str, fetch: Callable[[str], Path]) -> str:
    """The build that is in use in a dataset. Its id is a folder's name here."""
    from covenant.build.run import BUILD_ID  # which reads the lake through this package

    build_id = fetch(kept_build.LATEST).read_text(encoding="utf-8").strip()
    if not re.fullmatch(BUILD_ID, build_id):
        raise ValueError(
            f"builds/LATEST in {name} names no build; nothing was taken. Push again from the "
            "machine that serves"
        )
    return build_id


def _refuse_own_moves(lake: Path, name: str, log: bytes, build_id: str) -> None:
    """The dataset is newer only where its log goes on from this lake's."""
    own = lake / kept_build.LOG
    lines = {*own.read_bytes().splitlines()} if own.is_file() else set()
    if lacking := lines - {*log.splitlines()} - {b""}:
        raise AnotherLedger(
            f"builds/serving_log.jsonl here has {len(lacking)} line(s) that the one of {name} "
            "lacks, so this lake served a build of its own, or that dataset is the older one; "
            "nothing was taken. Serve and go back where the builds are made and push from there, "
            "or follow in a new lake"
        )
    said = release.in_use(json.loads(line) for line in log.splitlines() if line)
    if said not in (None, build_id):
        raise AnotherLedger(
            f"builds/LATEST in {name} names {build_id} and its serving log {said}, so which build "
            "is in use can't be told; nothing was taken. Push again from the machine that serves"
        )


def _note(lake: Path, action: str, build_id: str, **more: str | None) -> None:
    entry = {"at": f"{datetime.now(UTC):%FT%TZ}", "action": action, "build_id": build_id}
    append_record(lake / "builds" / FOLLOWED, entry | more)


def _followed(lake: Path) -> list[dict[str, Any]]:
    """The lines of followed.jsonl. One that was cut short, as a full disk leaves it, is passed
    over: a build that it named stays, and the others are cleared away all the same."""
    path, found = lake / "builds" / FOLLOWED, []
    for line in path.read_bytes().splitlines() if path.is_file() else ():
        with suppress(ValueError, KeyError, TypeError):
            entry = json.loads(line)
            at = datetime.fromisoformat(entry["at"]).timestamp()
            found.append({"before": None, **entry, "at": at, "action": entry["action"]})
    return found


def _keep(lake: Path, build_id: str) -> None:
    """A person asked for this build, so following takes it away no more."""
    if _brought(_followed(lake), build_id):
        _note(lake, "keep", build_id)


def _brought(lines: Iterable[Mapping[str, Any]], build_id: str) -> bool:
    """Whether a build is one that following brought, and that no person asked for since."""
    said = [e["action"] for e in lines if e["build_id"] == build_id and e["action"] != "use"]
    return said[-1:] == ["bring"]


def _left_at(lines: Sequence[Mapping[str, Any]], build_id: str) -> float:
    """When a build stopped being the one in use or the one before it: at the first move after the
    last that names it. One that never was in use counts from when it was brought."""
    named = [n for n, e in enumerate(lines) if build_id in (e["build_id"], e["before"])]
    moved = (e["at"] for e in lines[named[-1] + 1 :] if e["action"] == "use")
    return float(next(moved, lines[named[-1]]["at"]))


def tidy(lake: Path) -> None:
    """Take away what earlier looks brought and nobody needs, and what was killed halfway. The
    build in use and the one before stay, and so does each that a server in this lake answers from
    (lease). Any other stays for a day, since a query may still read it, and DuckDB puts what
    does not fit into memory beside the file. A build that was made here, or that a person pulled,
    is never touched. Where another process is at work in the lake, the next look does it."""
    from covenant.build.run import BuildFailed, one_at_a_time  # which reads the lake through here

    builds, now = lake / "builds", time.time()
    with suppress(BuildFailed), one_at_a_time(lake):
        for left in lake.glob(f"{FOLLOWING}*"):
            shutil.rmtree(left, ignore_errors=True)
        for left in lake.glob(".pull-*"):
            if left.stat().st_mtime < now - KILLED_AFTER_S:
                shutil.rmtree(left, ignore_errors=True)
        lines = _followed(lake)
        uses = [e for e in lines if e["action"] == "use"]
        stay = {
            release.latest_id(builds),
            *(e[k] for e in uses[-1:] for k in ("build_id", "before")),
        }
        for build_id in {e["build_id"] for e in lines if e["action"] == "bring"} - stay:
            folder = builds / build_id
            if (
                _brought(lines, build_id)
                and kept_build.only_served(folder)
                and _left_at(lines, build_id) < now - LEFT_FOR_S
            ):
                _clear_away(lake, folder)


def _clear_away(lake: Path, folder: Path) -> None:
    """Out of its place whole, and then away, so that no part of it is taken for a build."""
    with suppress(OSError), lease(folder, alone=True):
        away = lake / f"{FOLLOWING}{folder.name}"
        folder.rename(away)
        shutil.rmtree(away, ignore_errors=True)


def lease(folder: Path, *, alone: bool = False) -> IO[bytes]:
    """Hold a build for as long as the file that this gives is open: a process that ends lets go of
    it, however it ends. Who wants it `alone`, to take it away, is refused while anyone holds it."""
    held = (folder / "manifest.json").open("rb")
    try:
        fcntl.flock(held, (fcntl.LOCK_EX if alone else fcntl.LOCK_SH) | fcntl.LOCK_NB)
    except OSError:
        held.close()
        raise
    return held


def _take_served(
    lake: Path,
    name: str,
    there: set[str],
    listed: set[str],
    fetch: Callable[[str], Path],
    staging: Path,
    limit: str,
    never: Collection[str],
) -> int:
    """Bring the served tables of the dataset's build to a lake that has none, LATEST last.
    `there` are its files of a build, `listed` the others."""
    from covenant.build.run import one_at_a_time  # which reads the lake through this package

    if (lake / kept_build.LATEST).exists():
        return 0
    if kept_build.LATEST not in there:
        # Nothing was in use there yet, and the log names the drafts that wait.
        return kept_build.LOG in listed and _grow(
            lake / kept_build.LOG, fetch(kept_build.LOG).read_bytes()
        )
    with one_at_a_time(lake):
        passed = (path.parent for path in (lake / "builds").glob("*/manifest.json"))
        whole = [p for p in passed if (p / kept_build.WAREHOUSE).is_file()]
        if own := [p.name for p in whole if p.suffix != ".rebuild"]:
            print(
                f"The served tables were not taken: {len(own)} build(s) are here, such as "
                f"{own[0]}, and builds/LATEST is gone. Name the one in use: covenant rollback "
                "BUILD --reason WHY",
                file=sys.stderr,
            )
            return 0
        build_id = _in_use_there(name, fetch)
        log = fetch(kept_build.LOG).read_bytes() if kept_build.LOG in listed else b""
        parts = _take_build(lake, there, fetch, staging, build_id, limit, never)
        # Before LATEST: what was taken back stays out only where the log says so.
        grown = _grow(lake / kept_build.LOG, log)
        atomic_write(lake / kept_build.LATEST, build_id + "\n")
        return parts + 1 + grown


def pull(
    store: Store,
    lake: Path,
    name: str,
    dataset: Dataset,
    *,
    never: Collection[str] = (),
    memory_limit: str = "6GB",
) -> int:
    """Add what this lake lacks of the dataset's files, and of the lines of its logs of files set
    aside and of runs; how many files changed. The tables that `never` names are left there."""
    if not store.exists(name):
        raise Missing(
            f"{name} is not there, or your key may not read it; nothing was fetched. "
            "covenant push makes the dataset"
        )
    state = private_state(store, name)
    listed = store.files(name, state)
    of_build = kept_build.of_builds(listed) if dataset.served else set()
    ours = {file for file in listed if _belongs(file, dataset)} - of_build
    logs = {file for file in ours if file.startswith("rejected/")}
    logs |= ours & {kept_build.RUNS} if dataset.served else set()
    # The serving log comes with the build that it speaks of, or not at all (_take_served).
    apart = {kept_build.LOG} if dataset.served else set()
    new = {file for file in ours - logs - apart if not (lake / file).exists()}
    lake.mkdir(parents=True, exist_ok=True)
    unfinished = lake / "builds" / release.PULLING
    if kept_build.LATEST in of_build and not (lake / kept_build.LATEST).exists():
        atomic_write(unfinished, "")
    with (
        TemporaryDirectory(dir=lake, prefix=".pull-") as staging,
        ThreadPoolExecutor(8) as pool,
    ):
        fetch = partial(_fetched, store, name, state, Path(staging))

        def take(file: str) -> None:
            got = fetch(file)
            if file.startswith("raw/"):
                _refuse_damaged(name, file, got)
            (lake / file).parent.mkdir(parents=True, exist_ok=True)
            os.replace(got, lake / file)

        # The decisions come first: one about a file that is not here yet does no harm.
        grown = [log for log in sorted(logs) if _grow(lake / log, fetch(log).read_bytes())]
        got = 0
        for batch in _batches(new):
            _still_private(store, name, got, "the pull")
            list(pool.map(take, batch))
            got += len(batch)
        refused = [f for f in sorted(ours - logs - apart - new) if _may_go_on(lake, f)]
        further = [f for f in refused if _progress(fetch(f)) > _progress(lake / f)]
        list(pool.map(take, further))
        taken = 0
        if dataset.served:
            taken = _take_served(
                lake, name, of_build, ours, fetch, Path(staging), memory_limit, never
            )
            unfinished.unlink(missing_ok=True)
        if logs or new or refused or of_build:
            _still_private(store, name, len(logs) + got + len(further) + taken, "the pull")
    return len(new) + len(grown) + len(further) + taken


def _may_go_on(lake: Path, file: str) -> bool:
    """Whether a file is the record of a load that was not accepted here."""
    return file.startswith("landing/") and not _progress(lake / file)[0]


def _refuse_damaged(dataset: str, file: str, got: Path) -> None:
    if hashlib.sha256(got.read_bytes()).hexdigest() != file.removeprefix("raw/"):
        raise ValueError(
            f"{dataset} holds other bytes under {file} than its name says. Delete that file there, "
            "then covenant push from a machine that has the good one"
        )


def _grow(log: Path, copy: bytes) -> bool:
    """Add the lines that a dataset's log has and this one lacks: a load that one machine set aside
    is read by none, and a band over builds is held against the runs of every machine."""
    own = log.read_bytes() if log.is_file() else b""
    merged = _merged(own, copy)
    if merged != own:
        atomic_write(log, merged.decode("utf-8"))
    return merged != own


# ---------------------------------------------------------------- the commands


def configured(project: Project) -> Remote:
    """The project's `remote:`, checked against its catalog."""
    config = project.config.remote
    if config is None:
        raise ValueError("covenant.yaml has no remote:, so there is nowhere to keep the lake")
    listed = {source for held in config.datasets.values() for source in held.sources}
    # A project that loads its own files has no catalog.
    catalog = load_catalog(project) if project.config.catalog or listed else {}
    if unknown := listed - catalog.keys():
        raise ValueError(f"remote: the catalog has no source {', '.join(sorted(unknown))}")
    for name, held in config.datasets.items():
        listed_files = [*held.files, *held.fixed]
        if reached := [pattern for pattern in listed_files if _reaches(pattern, OF_SOURCES)]:
            raise ValueError(
                f"remote: {name} lists {', '.join(reached)} as files, which reaches the files "
                f"of sources ({', '.join(f'{folder}/' for folder in OF_SOURCES)}). List those "
                "sources under sources:, so that each one's terms are asked first"
            )
        if reached := [p for p in listed_files if held.served and _reaches(p, kept_build.ROOTS)]:
            raise ValueError(
                f"remote: {name} lists {', '.join(reached)} as files. In a dataset with served: "
                f"true, {' and '.join(f'{folder}/' for folder in kept_build.ROOTS)} hold the "
                "tables of each build and nothing else. Give those files another folder in the "
                "lake, or a dataset of their own"
            )
    if any(held.served for held in config.datasets.values()):
        tables = load_tables(project)
        listed |= _known(named_sources(tables), catalog, "a contract names")
        for held in config.datasets.values():
            _refuse_exports(tables, held.exports)
    refuse_barred(catalog[source] for source in sorted(listed))
    return config


def _refuse_exports(tables: Tables, given: Iterable[Export]) -> None:
    """An export that names a table by hand asks for one that it can always have. A pattern takes
    what there is."""
    # Which read the lake through this package.
    from covenant.build.run import never_copied_now, served_tables

    served, never = served_tables(tables), never_copied_now(tables)
    for name, when in ((n, e.when) for e in given for n in e.tables if not exports.is_pattern(n)):
        if name in never:
            raise ValueError(
                f"remote: exports: {name} is never copied, as its contract says keepNoCopy. Take "
                "it out of the export"
            )
        if when == "release" and name not in served:
            raise ValueError(
                f"remote: exports: {name} is not served, and with: release writes served tables "
                "only, since a machine that goes back to a build has no others of it. Export it "
                "with: run"
            )


def _known(sources: Collection[str], catalog: Mapping[str, Any], who: str) -> set[str]:
    if gone := set(sources) - catalog.keys():
        raise ValueError(
            f"remote: {who} {', '.join(sorted(gone))}, which the catalog doesn't have, so whether "
            "a copy of what is served may be kept can't be told. Put it back there"
        )
    return set(sources)


def _refuse_barred_build(project: Project, lake: Path) -> None:
    """The build in use may be older than the contracts, and made from a source that they no longer
    name. Asked only of the dataset that keeps it, so that the others go all the same."""
    from covenant.build.run import latest_build  # which reads the lake through this package

    if found := latest_build(lake):
        _refuse_barred_of(lake / "builds" / found[0].build_id, _terms(project))


def _barred_builds(project: Project, lake: Path) -> dict[str, str]:
    """Why no copy may be kept of a build here that is not in use, such as a draft, by its id. One
    that failed counts too, as an export writes the tables it made."""
    catalog, found = _terms(project), {}
    records = {p.parent for name in _RECORDS for p in (lake / "builds").glob(f"*/{name}")}
    for directory in sorted(records):
        try:
            _refuse_barred_of(directory, catalog)
        except ValueError as exc:
            found[directory.name] = str(exc)
    return found


def _terms(project: Project) -> dict[str, Any]:
    return load_catalog(project) if project.config.catalog else {}


def _refuse_barred_of(directory: Path, catalog: Mapping[str, Any]) -> None:
    """Refuse a build made from a source whose terms allow no copy, or can't be asked."""
    path = next(path for name in _RECORDS if (path := directory / name).is_file())
    record = json.loads(path.read_text(encoding="utf-8"))
    if path.name == "manifest.json":
        inputs = record["inputs"]
    else:  # which has the files that a repository staged itself among them, by table
        inputs = {} if "staged" in record["pinned"] else record["pinned"]["inputs"]
    who = f"{directory.name} was made from"
    read = _known({*inputs, *record.get("sources", ())}, catalog, who)
    refuse_barred(catalog[source] for source in sorted(read))


def _reaches(pattern: str, folders: Iterable[str]) -> bool:
    path = PurePosixPath(pattern)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"remote: {pattern!r} is not a path inside the lake")
    first, more = path.parts[0], len(path.parts) > 1
    return first == "**" or (more and any(fnmatch(folder, first) for folder in folders))


def left_out(lake: Path, config: Remote) -> list[str]:
    """Sources this lake holds that no dataset lists."""
    listed = {source for held in config.datasets.values() for source in held.sources}
    found = {path.name for path in (lake / "manifests").glob("*") if path.is_dir()}
    return sorted(found - listed)


def _moved(project: Project, lake: Path, store: Store, action: str, name: str, there: str) -> int:
    """Push or pull one dataset, by the name it has in covenant.yaml and at the store."""
    # Which read the lake through this package.
    from covenant.build.run import keep_served, never_copied_now

    config, limit = configured(project), project.config.build.memory_limit
    held = config.datasets[name]
    never = never_copied_now(load_tables(project)) if held.served else set()
    barred: dict[str, str] = {}
    if action == "pull":
        return pull(store, lake, there, held, memory_limit=limit, never=never)
    if held.served:
        _refuse_barred_build(project, lake)
        _refuse_unproven(lake)
        barred = _barred_builds(project, lake)
        keep_served(project, lake)
    return push(
        store,
        lake,
        there,
        held,
        memory_limit=limit,
        never=never,
        barred=barred,
        not_secret=config.not_secret,
        secret_shapes=config.secret_shapes,
    )


def _refuse_unproven(lake: Path) -> None:
    """A build that the owner serves without a test that has to pass stays on their machine."""
    latest = release.latest_id(lake / "builds")
    moves = [e for e in release.serving_log(lake / "builds") if e["action"] in release.MOVES]
    last = next((e for e in reversed(moves) if e["action"] != "reexport"), None)
    if last and last["to"] == latest and last.get("without"):
        raise ValueError(
            f"{latest} is in use here without {', '.join(last['without'])}, so it is not sent. "
            "Build one whose tests pass, or go back: covenant rollback previous --reason WHY"
        )


def bring(project: Project, lake: Path, which: str) -> str:
    """Have a build here to go back to, by its id or as `previous`, from the dataset that keeps the
    served tables. Its id. A lake without a build first pulls the one in use, with the log that
    says what came before it."""
    # Which read the lake through this package.
    from covenant.build.run import never_copied_now, previous

    config = configured(project)
    keeps = [name for name, held in config.datasets.items() if held.served]
    if not keeps:
        raise ValueError("no dataset under remote: has served: true, so no build is kept there")
    store = open_store(config)
    there = f"{config.owner or store.owner()}/{keeps[0]}"
    limit, never = project.config.build.memory_limit, never_copied_now(load_tables(project))

    def fetched(build_id: str) -> None:
        steadily(lambda: pull_build(store, lake, there, build_id, memory_limit=limit, never=never))

    if which == "previous":
        if release.latest_id(lake / "builds") is None:
            held = config.datasets[keeps[0]]
            steadily(lambda: pull(store, lake, there, held, memory_limit=limit, never=never))
        return previous(lake, project.config.build.servable_if, fetched)
    fetched(which)
    return which


def steadily[Made](work: Callable[[], Made]) -> Made:
    """Do it again where the store was busy or the line dropped. All that is asked of a store here
    may be asked twice: a push first looks at what is there, so one that landed although its answer
    was lost is not sent again."""
    for wait in WAITS_S:
        try:
            return work()
        except Unsteady as exc:
            print(f"{exc}; again in {wait} s", file=sys.stderr)
            time.sleep(wait)
    return work()


def run(
    project: Project, lake: Path, action: str, names: Iterable[str] = (), *, if_there: bool = False
) -> Iterator[str]:
    """Push or pull the named datasets, all by default; a line for each as it is done. With
    `if_there`, a dataset nobody has made yet is said to be so, and is no fault."""
    config = configured(project)
    chosen = list(names) or list(config.datasets)
    if unknown := set(chosen) - config.datasets.keys():
        raise ValueError(f"remote: no dataset is named {', '.join(sorted(unknown))}")
    # What a publisher never sends again goes first; a build can be made again.
    chosen.sort(key=lambda name: config.datasets[name].served)
    store = open_store(config)
    owner = config.owner or store.owner()
    for name in chosen:
        try:
            done = steadily(partial(_moved, project, lake, store, action, name, f"{owner}/{name}"))
        except Missing:
            if not if_there:
                raise
            yield f"{name}: not there yet, or your key may not read it"
        else:
            yield f"{name}: {action} {done} file(s)"
    if action == "push" and (left := left_out(lake, config)):
        yield f"Not kept, as no dataset under remote: lists them: {', '.join(left)}"
