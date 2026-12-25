"""What a repository that loads its own files gives a build: `build(project, staged=Staged(...))`.

covenant ingest knows the files it brought in. A repository whose own jobs write its lake, as
typed files, names the ones a build may read instead, each under the table it belongs to. They are
hashed before dbt starts, laid out in one folder that dbt is told of ($COVENANT_STAGED), and
looked at again when it is done: a file that changed meanwhile holds the build.

    <COVENANT_STAGED>/<table>/<name>    a link to each file; the folder is there without any

So the macro named under raw.macro reads that folder and nothing else of the lake. Everything given
here is part of the build id. A folder of this machine is not, but what is in it is.

From wine-registry's warehouse.py, which stages its own lines and runs dbt on them, and
coffee-data-tracker's `coffeedata build`, whose dbt variables decide what a release is.
"""

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from covenant.build.manifest import BuildManifestError, sha256_file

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
    build does without, with the tests that read them; none may have a contract."""

    files: Mapping[str, Mapping[str, Path]]
    vars: Mapping[str, Any] = field(default_factory=dict)
    paths: Mapping[str, Path] = field(default_factory=dict)
    leave_out: Collection[str] = ()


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


@dataclass(frozen=True)
class Prepared:
    """What was given, once every file of it has been hashed."""

    given: Staged
    inputs: dict[str, list[StagedFile]]
    pinned: dict[str, Any]
    stamps: dict[Path, Stamp]

    def changed(self) -> list[str]:
        """The files that are not what they were when they were hashed."""
        return sorted(str(p) for p, stamp in self.stamps.items() if _stamp(p) != stamp)

    def lay_out(self, folder: Path) -> None:
        for table, files in self.given.files.items():
            (folder / table).mkdir(parents=True)
            for name, path in files.items():
                (folder / table / name).parent.mkdir(parents=True, exist_ok=True)
                (folder / table / name).symlink_to(path.resolve())

    def arguments(self) -> list[str]:
        """What dbt is told beside its project."""
        places = {name: str(path.resolve()) for name, path in self.given.paths.items()}
        said = ["--vars", json.dumps({**self.given.vars, **places})]
        return said + (["--exclude", *sorted(self.given.leave_out)] if self.given.leave_out else [])


def prepare(given: Staged) -> Prepared:
    """Hash everything given. A file that is not there is refused by name."""
    if twice := given.vars.keys() & given.paths.keys():
        raise BuildManifestError(f"{', '.join(sorted(twice))}: given under vars and under paths")
    stamps: dict[Path, Stamp] = {}

    def hashed(path: Path) -> str:
        stamps[path] = _stamp(path)
        try:
            return sha256_file(path)
        except OSError as exc:
            raise BuildManifestError(f"{path} can't be read ({type(exc).__name__})") from None

    def held(path: Path) -> dict[str, str] | str:
        if not path.is_dir():
            return hashed(path)
        found = [file for file in sorted(path.rglob("*")) if file.is_file()]
        return {file.relative_to(path).as_posix(): hashed(file) for file in found}

    inputs = {
        table: [
            StagedFile(name=_named(table, name), sha256=hashed(path))
            for name, path in sorted(files.items())
        ]
        for table, files in sorted(given.files.items())
    }
    pinned = {
        "vars": dict(given.vars),
        "paths": {name: held(path) for name, path in given.paths.items()},
        "leave_out": sorted(given.leave_out),
    }
    try:
        json.dumps(pinned, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise BuildManifestError(f"a dbt variable can't be written down: {exc}") from None
    return Prepared(given, inputs, pinned, stamps)
