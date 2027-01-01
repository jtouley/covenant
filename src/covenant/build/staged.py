"""What a repository that loads its own files gives a build: `build(project, staged=Staged(...))`.

covenant ingest knows the files it brought in. A repository whose own jobs write its lake, as
typed files, names the ones a build may read instead, each under the table it belongs to. They are
hashed before dbt starts, laid out in one folder that dbt is told of ($COVENANT_STAGED), and
looked at again when it is done: a file that changed meanwhile holds the build.

    <COVENANT_STAGED>/<table>/<name>    a link to each file; the folder is there without any

How many files each table has is in $COVENANT_STAGED_FILES, as JSON, so that covenant's own macro
stops where it finds another number. A macro named under raw.macro reads the folder too, and
nothing else of the lake. Everything given here is part of the build id. A folder of this machine is
not, but what is in it is.

From wine-registry's warehouse.py, which stages its own lines and runs dbt on them, and
coffee-data-tracker's `coffeedata build`, whose dbt variables decide what a release is.
"""

import hashlib
import json
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from covenant import parquet
from covenant.build.manifest import BuildManifestError, sha256_file
from covenant.sqltext import UnsupportedPrecision

FOLDER = "staged"

# A file as it was when it was hashed: hashing a lake twice would double the time.
Stamp = tuple[int, int, int]


class StagedFile(BaseModel):
    """One file a build read, by the name the repository knows it by."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    # As a load of covenant's own is read: one file of each name, and what tells it from another.
    @property
    def period(self) -> str:
        return self.name

    @property
    def dataset_version(self) -> str:
        return self.sha256


@dataclass(frozen=True)
class Staged:
    """`files` gives each raw table its files by name, such as `run_date=2026-12-21/part.parquet`;
    a table that has none yet gives none. `vars` are dbt variables. `paths` are too, each a file or
    a folder of this machine, whose content is what counts. `leave_out` names models that this
    build does without, with the project's own tests that read them; none may have a contract, nor
    be read by a contract's rule. `attached` are documents that decide what the build is, such as
    the owner's decisions that `vars` were made from: they are kept in its manifest."""

    files: Mapping[str, Mapping[str, Path]]
    vars: Mapping[str, Any] = field(default_factory=dict)
    paths: Mapping[str, Path] = field(default_factory=dict)
    leave_out: Collection[str] = ()
    attached: Mapping[str, Any] = field(default_factory=dict)


def document_hash(document: Any) -> str:
    """The hash of a document as JSON has it."""
    try:
        text = json.dumps(document, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise BuildManifestError(f"an attached document can't be written as JSON: {exc}") from None
    if json.loads(text) != document:
        raise BuildManifestError("an attached document reads otherwise once written as JSON")
    return hashlib.sha256(text.encode()).hexdigest()


def _stamp(path: Path) -> Stamp:
    try:
        found = path.stat()
    except OSError:
        return (0, 0, 0)
    return (found.st_size, found.st_mtime_ns, found.st_ino)


def _named(table: str, name: str) -> str:
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or path.as_posix() != name or not path.parts:
        raise BuildManifestError(f"{table}: {name!r} is not the name of a file inside its table")
    return name


def _under(path: Path) -> dict[str, Path]:
    """Each file of a folder by its path there, links followed, as dbt would find it."""
    found = sorted(path.rglob("*", recurse_symlinks=True))
    return {file.relative_to(path).as_posix(): file for file in found if file.is_file()}


def _not_text(value: Any) -> Iterator[Any]:
    """The keys in a value that are not text."""
    if isinstance(value, Mapping):
        yield from (key for key in value if not isinstance(key, str))
        value = value.values()
    elif not isinstance(value, list | tuple):
        return
    for part in value:
        yield from _not_text(part)


def _plain(given: Mapping[str, Any]) -> dict[str, Any]:
    """The variables as they are written down, in the build's record and for dbt alike."""
    for name, value in given.items():
        for key in _not_text(value):
            # In JSON it would be the text '9', and another one than the build was named by.
            raise BuildManifestError(f"the dbt variable {name} has the key {key!r}; use text")
    try:
        found: dict[str, Any] = json.loads(json.dumps(dict(given), allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise BuildManifestError(f"a dbt variable can't be written down: {exc}") from None
    return found


def _as_yaml(given: Mapping[str, Any]) -> str:
    """dbt reads its variables as YAML 1.1, where the 1e-05 of JSON is a text."""
    text: str = yaml.safe_dump(
        dict(given), default_flow_style=True, allow_unicode=True, width=float("inf")
    )
    if yaml.safe_load(text) != given:
        raise BuildManifestError("dbt would read a variable otherwise than it was given")
    return text


@dataclass(frozen=True)
class Prepared:
    """What was given, once every file of it has been hashed."""

    given: Staged
    inputs: dict[str, list[StagedFile]]
    pinned: dict[str, Any]
    stamps: dict[Path, Stamp]

    def changed(self) -> list[str]:
        """The files that are not what they were when they were hashed, or were not there."""
        found = {p for p, stamp in self.stamps.items() if _stamp(p) != stamp}
        folders = [path for path in self.given.paths.values() if path.is_dir()]
        found |= {f for folder in folders for f in _under(folder).values() if f not in self.stamps}
        return sorted(map(str, found))

    def places(self) -> dict[str, str]:
        """Where on this machine each of `paths` is."""
        return {name: str(path.resolve()) for name, path in self.given.paths.items()}

    def lay_out(self, folder: Path) -> None:
        for table, files in self.given.files.items():
            (folder / table).mkdir(parents=True)
            for name, path in files.items():
                (folder / table / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / table / name).symlink_to(path.resolve())

    def environment(self, folder: Path) -> dict[str, str]:
        """What dbt is told of the folder: where it is, and how many files of each table to find."""
        counts = {table: len(files) for table, files in self.given.files.items()}
        return {"COVENANT_STAGED": str(folder), "COVENANT_STAGED_FILES": json.dumps(counts)}

    def arguments(self, published: Mapping[str, Any] | None = None) -> list[str]:
        """What dbt is told beside its project. `published` are the variables of the settings
        whose values are published (limits.py)."""
        return as_vars({**self.pinned["vars"], **self.places(), **(published or {})})


def as_vars(given: Mapping[str, Any]) -> list[str]:
    """How dbt is given these variables."""
    return ["--vars", _as_yaml(given)] if given else []


def prepare(given: Staged) -> Prepared:
    """Hash everything given. A file that is not there is refused by name, and so is one that
    DuckDB would not read as it is."""
    if twice := given.vars.keys() & given.paths.keys():
        raise BuildManifestError(f"{', '.join(sorted(twice))}: given under vars and under paths")
    stamps: dict[Path, Stamp] = {}
    known: dict[Path, str] = {}

    def hashed(path: Path) -> str:
        if path in known:  # under two tables: read twice, it might be two files
            return known[path]
        stamps[path] = _stamp(path)
        try:
            return known.setdefault(path, sha256_file(path))
        except OSError as exc:
            raise BuildManifestError(f"{path} can't be read ({type(exc).__name__})") from None

    def held(path: Path) -> dict[str, str] | str:
        if not path.is_dir():
            return hashed(path)
        return {name: hashed(file) for name, file in _under(path).items()}

    def named(name: str, path: Path) -> dict[Path, str]:
        beside = _under(path) if path.is_dir() else {"": path}
        return {file: f"{name}, {inside or file.name}" for inside, file in beside.items()}

    inputs = {
        table: [
            StagedFile(name=_named(table, name), sha256=hashed(path))
            for name, path in sorted(files.items())
        ]
        for table, files in sorted(given.files.items())
    }
    pinned = {
        "vars": _plain(given.vars),
        "attached": {name: document_hash(held) for name, held in given.attached.items()},
        "paths": {name: held(path) for name, path in given.paths.items()},
        "leave_out": sorted(given.leave_out),
    }
    try:  # whatever its name, and whichever macro reads it: no cast could tell afterwards
        for table, files in given.files.items():
            parquet.check_whole({path: f"{table}, {name}" for name, path in files.items()})
        for name, path in given.paths.items():
            parquet.check_whole(named(name, path))
    except UnsupportedPrecision as exc:
        raise BuildManifestError(str(exc)) from None
    return Prepared(given, inputs, pinned, stamps)
