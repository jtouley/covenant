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
from pathlib import Path

from covenant.build.release import LATEST
from covenant.lake.remote import Unsteady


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
        """Each file whole, and what names a build in use last: a reader who is there meanwhile
        finds the old one until all of the new one is there."""
        if self.state(dataset)[1] != after:
            raise Unsteady(f"{self.home(dataset)} changed meanwhile")
        for name in sorted(files, key=lambda name: (Path(name).name == LATEST, name)):
            target = self.home(dataset) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            part = target.with_name(f".{target.name}.part")
            shutil.copyfile(files[name], part)
            os.replace(part, target)
        return self.state(dataset)[1]

    def fetch(self, dataset: str, name: str, state: str, folder: Path) -> Path:
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.home(dataset) / name, target)
        return target
