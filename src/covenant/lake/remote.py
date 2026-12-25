"""Keep the lake somewhere off this machine (`covenant push`, `covenant pull`).

A lost disk would take what no publisher sends again: files as they were on the day, and the
record of which build was served when. `remote:` in covenant.yaml says which store, and which
dataset there holds what: some sources, or some files.

- Every read and write first asks the store whether the dataset is private. A public one is
  refused, and a missing one is created private.
- Push sends the raw bytes first and the manifests that name them after, so a dataset never lists
  a file it does not hold. Raw files and manifests never change, so only missing ones are sent.
- Every commit names the state it was worked out from, so a push from another machine in between
  is found by the store and nothing of either is lost.
- Pull adds what this lake lacks and overwrites nothing. A log of files set aside takes in the
  lines it lacks, so a load one machine set aside is read by none. A build checks each raw file
  against its manifest's hash, wherever the file came from.
- A log that only grows is refused when the copy there holds lines this one lacks.

`store` is `huggingface` (huggingface.py), or `package.module:Class` for a store of the project's
own with the methods of Store.

From QuantFlux's backup.py, ported from health-data-registry; the state of a commit is from
wine-registry's lake.py.
"""

import json
import os
from collections.abc import Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from fnmatch import fnmatch
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from covenant.lake.sources import load_catalog, refuse_barred
from covenant.project import Dataset, Project, Remote

PER_COMMIT = 500
STORES = {"huggingface": "covenant.lake.huggingface:HuggingFace"}


class RemoteError(ValueError):
    """The store could not be reached, or refused the request."""


class NotPrivate(ValueError):
    """The dataset could not be shown to be private, so nothing was sent or read."""


class Store(Protocol):
    """Where datasets are kept. A state is the store's own name for one version of a dataset."""

    def owner(self) -> str:
        """The account the key in the environment belongs to."""

    def exists(self, dataset: str) -> bool: ...

    def create_private(self, dataset: str) -> None: ...

    def state(self, dataset: str) -> tuple[bool, str]:
        """Whether the store says the dataset is private, and its state."""

    def files(self, dataset: str, state: str) -> set[str]: ...

    def commit(self, dataset: str, files: Mapping[str, Path], message: str, after: str) -> str:
        """Add the files in one step and give the new state. Refused if the state is not `after`."""

    def fetch(self, dataset: str, name: str, state: str, folder: Path) -> Path:
        """One file of the dataset, saved somewhere under `folder`."""


def open_store(config: Remote) -> Store:
    module, _, name = STORES.get(config.store, config.store).partition(":")
    store: Store = getattr(import_module(module), name)()
    return store


def private_state(store: Store, dataset: str) -> str:
    """The dataset's state, once the store says it is private."""
    private, state = store.state(dataset)
    if private is not True:
        raise NotPrivate(f"{dataset} is not private; nothing was sent or read")
    return state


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
        if path.is_file()
    }


def kept(lake: Path, dataset: Dataset) -> tuple[set[str], set[str]]:
    """The files of this lake the dataset keeps: those that never change, and those that grow."""
    manifests = _under(lake, (f"manifests/{s}/*.json" for s in dataset.sources))
    growing = [f"landing/{s}/*.json" for s in dataset.sources]
    growing += [f"rejected/{s}.jsonl" for s in dataset.sources]
    fixed = _raw_named(lake, dataset.sources) | manifests
    return fixed, _under(lake, [*growing, *dataset.files])


def _belongs(name: str, dataset: Dataset) -> bool:
    """Whether a file there is one this dataset keeps, so nothing else lands here."""
    if Path(name).is_absolute() or ".." in Path(name).parts:
        return False
    if dataset.files:
        # fnmatch's * also crosses folders, as ** does for Path.glob.
        return any(fnmatch(name, p.replace("**/", "")) for p in dataset.files)
    folder, _, rest = name.partition("/")
    if folder == "raw":
        return len(rest) == 64 and rest.isalnum()
    owned = rest.removesuffix(".jsonl") if folder == "rejected" else rest.split("/")[0]
    return folder in ("manifests", "landing", "rejected") and owned in dataset.sources


# ---------------------------------------------------------------- push and pull


def _refuse_lost_lines(
    store: Store, name: str, state: str, lake: Path, growing: Iterable[str]
) -> None:
    with TemporaryDirectory(prefix="covenant-push-") as folder:
        for log in sorted(growing):
            copy = store.fetch(name, log, state, Path(folder)).read_bytes()
            if not (lake / log).read_bytes().startswith(copy):
                raise ValueError(f"{name} holds lines of {log} this lake lacks; nothing was sent")


def _batches(names: set[str]) -> Iterator[list[str]]:
    """Raw bytes first, then the files that name them."""
    raw = {name for name in names if name.startswith("raw/")}
    for group in (sorted(raw), sorted(names - raw)):
        for start in range(0, len(group), PER_COMMIT):
            yield group[start : start + PER_COMMIT]


def push(store: Store, lake: Path, name: str, dataset: Dataset) -> int:
    """Send what the dataset lacks; how many files were sent."""
    fixed, growing = kept(lake, dataset)
    if not fixed | growing:
        return 0
    if not store.exists(name):
        store.create_private(name)
    state = private_state(store, name)
    there = store.files(name, state)
    gone = sorted(file for file in fixed - there if not (lake / file).is_file())
    if gone:
        raise ValueError(f"{len(gone)} raw files are missing here, such as {gone[0]}")
    logs = {file for file in growing & there if file.endswith(".jsonl")}
    _refuse_lost_lines(store, name, state, lake, logs)
    sending = (fixed - there) | growing
    for batch in _batches(sending):
        files = {file: lake / file for file in batch}
        state = store.commit(name, files, f"Lake: {len(batch)} files", state)
    return len(sending)


def pull(store: Store, lake: Path, name: str, dataset: Dataset) -> int:
    """Add the dataset's files this lake lacks, and the lines its logs of files set aside lack;
    how many files changed. Nothing here is overwritten."""
    if not store.exists(name):
        return 0
    state = private_state(store, name)
    there = store.files(name, state)
    names = {n for n in there if _belongs(n, dataset) and not (lake / n).exists()}
    lake.mkdir(parents=True, exist_ok=True)
    with (
        TemporaryDirectory(dir=lake, prefix=".pull-") as staging,
        ThreadPoolExecutor(8) as pool,
    ):

        def fetch(file: str) -> None:
            got = store.fetch(name, file, state, Path(staging))
            (lake / file).parent.mkdir(parents=True, exist_ok=True)
            os.replace(got, lake / file)

        for batch in _batches(names):  # a manifest lands only after its bytes
            list(pool.map(fetch, batch))
        logs = {f"rejected/{source}.jsonl" for source in dataset.sources} & there - names
        return len(names) + sum(
            _grow(lake / log, store.fetch(name, log, state, Path(staging)).read_bytes())
            for log in sorted(logs)
        )


def _grow(log: Path, copy: bytes) -> bool:
    """Add the lines a dataset's log of files set aside has and this one lacks, so that a load
    one machine set aside is read by none. A log with more lines of its own stays."""
    own = log.read_bytes()
    if own.startswith(copy):
        return False
    if not copy.startswith(own):
        raise ValueError(f"the dataset and this lake disagree on {log.parent.name}/{log.name}")
    with log.open("ab") as held:
        held.write(copy[len(own) :])
    return True


# ---------------------------------------------------------------- the commands


def configured(project: Project) -> Remote:
    """The project's `remote:`, checked against its catalog."""
    config = project.config.remote
    if config is None:
        raise ValueError("covenant.yaml has no remote:, so there is nowhere to keep the lake")
    listed = {source for held in config.datasets.values() for source in held.sources}
    catalog = load_catalog(project)
    if unknown := listed - catalog.keys():
        raise ValueError(f"remote: the catalog has no source {', '.join(sorted(unknown))}")
    refuse_barred(catalog[source] for source in sorted(listed))
    return config


def left_out(lake: Path, config: Remote) -> list[str]:
    """Sources this lake holds that no dataset lists."""
    listed = {source for held in config.datasets.values() for source in held.sources}
    found = {path.name for path in (lake / "manifests").glob("*") if path.is_dir()}
    return sorted(found - listed)


def run(project: Project, lake: Path, action: str, names: Iterable[str] = ()) -> Iterator[str]:
    """Push or pull the named datasets, all by default; a line for each as it is done."""
    config = configured(project)
    chosen = list(names) or list(config.datasets)
    if unknown := set(chosen) - config.datasets.keys():
        raise ValueError(f"remote: no dataset is named {', '.join(sorted(unknown))}")
    store = open_store(config)
    owner = config.owner or store.owner()
    move = {"push": push, "pull": pull}[action]
    for name in chosen:
        done = move(store, lake, f"{owner}/{name}", config.datasets[name])
        yield f"{name}: {action} {done} file(s)"
    if action == "push" and (left := left_out(lake, config)):
        yield f"Not kept, as no dataset under remote: lists them: {', '.join(left)}"
