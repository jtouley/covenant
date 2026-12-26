"""A folder of this machine as a store for the lake (remote.py): a disk that is mounted, or the lake
of someone who works on a copy.

A subclass says where a dataset is, and is named under `remote.store`:

    class Local(Folder):
        def home(self, dataset):
            return Path("/mnt/lakes") / dataset

A folder has no owner, no versions and no one who may be let in, so its state is what is in it. A
name that starts with a dot is not the dataset's: a project may keep its own builds in such a one.
"""

import hashlib
import os
import shutil
from collections.abc import Iterator, Mapping
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from covenant.build.release import LATEST
from covenant.lake.remote import Unsteady

# In a dataset's folder: the files of a commit, once all of them are written.
WRITTEN = ".written"


class Folder:
    def home(self, dataset: str) -> Path:
        raise NotImplementedError("say where the dataset is: def home(self, dataset) -> Path")

    def owner(self) -> str:
        return "local"

    def exists(self, dataset: str) -> bool:
        return self.home(dataset).is_dir()

    def create_private(self, dataset: str) -> None:
        self.home(dataset).mkdir(parents=True, exist_ok=True)

    def _held(self, dataset: str) -> Iterator[tuple[str, Path]]:
        home = self.home(dataset)
        for folder, folders, names in os.walk(home):
            folders[:] = sorted(name for name in folders if not name.startswith("."))
            for name in sorted(names):
                if not name.startswith("."):
                    yield (Path(folder) / name).relative_to(home).as_posix(), Path(folder) / name

    def state(self, dataset: str) -> tuple[bool, str]:
        self._finish(self.home(dataset))
        found = hashlib.sha256()
        for name, path in self._held(dataset):
            at = path.stat()
            found.update(f"{name}\0{at.st_size}\0{at.st_mtime_ns}\n".encode())
        return True, found.hexdigest()

    def files(self, dataset: str, state: str) -> set[str]:
        return {name for name, _ in self._held(dataset)}

    def ids(self, dataset: str, state: str) -> dict[str, str]:
        return {
            name: hashlib.sha256(path.read_bytes()).hexdigest()
            for name, path in self._held(dataset)
        }

    def commit(self, dataset: str, files: Mapping[str, Path], message: str, after: str) -> str:
        """All files are written beside the others first, and then moved to their places, what names
        a build in use last. One that is stopped before all are written changed nothing, and one
        that is stopped later is finished by whoever asks for the state next."""
        home = self.home(dataset)
        if self.state(dataset)[1] != after:
            raise Unsteady(f"{home} changed meanwhile")
        with TemporaryDirectory(dir=home, prefix=".part-") as folder:
            whole = Path(folder) / "whole"
            for name, path in files.items():
                (whole / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, whole / name)
            try:
                whole.rename(home / WRITTEN)
            except OSError:
                raise Unsteady(f"{home} changed meanwhile") from None
        return self.state(dataset)[1]

    def _finish(self, home: Path) -> None:
        """Move what a commit wrote to its places. Another process may be doing the same."""
        written = home / WRITTEN
        names = [path.relative_to(written) for path in written.rglob("*") if path.is_file()]
        for name in sorted(names, key=lambda name: (name.name == LATEST, name)):
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            with suppress(FileNotFoundError):
                os.replace(written / name, home / name)
        # Empty folders only: by now this may be the next commit.
        for left, _, _ in [*os.walk(written, topdown=False)]:
            with suppress(OSError):
                os.rmdir(left)

    def fetch(self, dataset: str, name: str, state: str, folder: Path) -> Path:
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.home(dataset) / name, target)
        return target
