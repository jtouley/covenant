"""Files that are held open, as the only files of a DuckDB connection that may read no other.

The connection reads them under names of its own, through a filesystem that gives those files, to
be read, and nothing else. So no path of this computer has to be allowed on it.
"""

import datetime as dt
import io
import os
from collections.abc import Sequence
from typing import Any

import fsspec

PROTOCOL = "covenantheld"


class HeldFiles(fsspec.AbstractFileSystem):  # type: ignore[misc]
    """The files of these paths, opened now. `names` is what to read each one as, in their order."""

    protocol = PROTOCOL
    cachable = False

    def __init__(self, paths: Sequence[str]) -> None:
        super().__init__()
        self._held: dict[str, int] = {}
        try:
            for at, path in enumerate(paths):
                self._held[str(at)] = os.open(path, os.O_RDONLY)
        except OSError:
            self.close()
            raise

    @property
    def names(self) -> list[str]:
        return [f"{PROTOCOL}://{name}" for name in self._held]

    def close(self) -> None:
        while self._held:
            os.close(self._held.popitem()[1])

    def _file(self, path: str) -> int:
        name = str(self._strip_protocol(path))
        if name not in self._held:
            raise FileNotFoundError(path)
        return self._held[name]

    def info(self, path: str, **kwargs: Any) -> dict[str, Any]:
        size = os.fstat(self._file(path)).st_size
        return {"name": str(self._strip_protocol(path)), "size": size, "type": "file"}

    def ls(self, path: str, detail: bool = True, **kwargs: Any) -> list[Any]:  # noqa: V105  fsspec and DuckDB call it
        return [self.info(path) if detail else str(self._strip_protocol(path))]

    def modified(self, path: str) -> dt.datetime:  # noqa: V105  fsspec and DuckDB call it
        return dt.datetime.fromtimestamp(os.fstat(self._file(path)).st_mtime, tz=dt.UTC)

    def _open(self, path: str, mode: str = "rb", **kwargs: Any) -> io.RawIOBase:
        if mode != "rb":
            raise PermissionError(f"{path} is read and never written")
        return _Reader(self._file(path))


class _Reader(io.RawIOBase):
    """One reader's own place in a held file, so that readers at once don't move each other."""

    def __init__(self, file: int) -> None:
        super().__init__()
        self._fd, self._at = file, 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:  # noqa: V105  fsspec and DuckDB call it
        return True

    def tell(self) -> int:  # noqa: V105  fsspec and DuckDB call it
        return self._at

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        start = {os.SEEK_SET: 0, os.SEEK_CUR: self._at}.get(whence)
        self._at = offset + (os.fstat(self._fd).st_size if start is None else start)
        return self._at

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            size = max(os.fstat(self._fd).st_size - self._at, 0)
        read = os.pread(self._fd, size, self._at)
        self._at += len(read)
        return read
