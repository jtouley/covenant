"""What one question may take: time, memory and room on disk, under a build's names for them."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager

import duckdb

from covenant.sqltext import SPILL_FULL, literal, no_room

# Several times what the widest question that was measured needed; see docs/builds.md.
TIME_LIMIT_S = 30.0
MEMORY_LIMIT = "2GB"
MAX_TEMP_DIRECTORY_SIZE = "2GB"
_AGAIN = 0.05  # seconds: an interrupt between two statements stops neither


class OutOfTime(Exception):
    """The question ran longer than its time limit."""


def bound_room(con: duckdb.DuckDBPyConnection, memory: str, temp: str) -> None:
    con.execute(f"SET memory_limit = {literal(memory)}")
    con.execute(f"SET max_temp_directory_size = {literal(temp)}")


def full(error: duckdb.Error) -> str | None:
    """The name of the limit that a statement failed for, if it failed for room."""
    said = no_room(f"{type(error).__name__.removesuffix('Exception')}: {error}") or no_room(
        str(error)
    )
    if said is None:
        return None
    return "max_temp_directory_size" if said == SPILL_FULL else "memory_limit"


@contextmanager
def time_limit(seconds: float | None, *cons: duckdb.DuckDBPyConnection) -> Iterator[None]:
    """Interrupt what the connections run once the time is up, and raise OutOfTime."""
    if seconds is None:
        yield
        return
    done, up = threading.Event(), threading.Event()

    def watch() -> None:
        if done.wait(seconds):
            return
        up.set()
        while True:
            for con in cons:
                con.interrupt()
            if done.wait(_AGAIN):
                return

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        yield
    except duckdb.Error:
        if up.is_set():
            raise OutOfTime from None
        raise
    finally:
        done.set()
        watcher.join()
