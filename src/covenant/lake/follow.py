"""The newest served build, for a server that answers from it while it runs.

    from covenant.lake.follow import Following

    following = Following(project)

    def answer(sql):
        manifest, file = following.build()
        with duckdb.connect(str(file), read_only=True) as con:
            return con.execute(sql).fetchall()

`build` gives the build that `LATEST` names here. Once an hour, or as `every_s` says, it has the
dataset with `served: true` asked for a newer one, in the background: no answer waits for that.
Only a lake without a build that will do is filled first. `look` asks now and waits, and `state`
says which build is in use, why nothing newer was taken, and what the contracts here refuse of it.

- A newer build is taken as remote.take_newer does it: whole, once its tables are the ones that its
  manifest digested, and with LATEST last. Whatever fails, the build in use stays.
- A build that lacks a table or a column that the contracts here name, or has one of another type,
  is refused before its tables are fetched. So is one whose contract has another major version,
  which is what a change bears that a reader may have to follow (change_classes.yaml).
- Each build is a file of its own. A query under way ends on the one that it opened, and two that
  open the same `file` read the same build.
- Several processes of one machine may follow in one lake. One of them brings a build, and the
  others find it. None takes away the build that another still answers from (remote.tidy).
- Nothing is ever sent.

The hourly look and the check against the contracts are how health-data-registry and QuantFlux do
it, each its half.
"""

import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from covenant.build import kept, release
from covenant.build.run import (
    BuildFailed,
    BuildManifest,
    latest_build,
    never_copied_now,
    read_manifest,
    served_tables,
)
from covenant.column_types import differences
from covenant.contracts import Table, load_tables
from covenant.lake.remote import (
    Damaged,
    configured,
    lease,
    open_store,
    private_state,
    steadily,
    take_newer,
    tidy,
)
from covenant.project import Project

# How soon a look is made again where another process was at work in the lake, or there is no build.
AGAIN_S = 60.0


class Unfit(ValueError):
    """A build that lacks what the contracts here ask of it."""


@dataclass(frozen=True)
class State:
    """What a server can say of its data."""

    build_id: str | None
    built_at: datetime | None
    # When the dataset was last asked, whatever came of it.
    looked_at: datetime | None
    # Why nothing newer was taken; None where the build in use is the newest.
    problem: str | None
    # What the contracts here refuse of a newer build, which no later look mends by itself: the code
    # or the build has to change. It stays while the store is out of reach, until a look succeeds.
    refusal: str | None


class Following:
    """One process that reads the served build and takes up newer ones. Any thread may ask."""

    def __init__(
        self, project: Project, lake: Path | None = None, *, every_s: float = 3600.0
    ) -> None:
        self._project, self._lake = project, lake or project.lake()
        self._every_s = every_s
        self._tables = load_tables(project)
        self._never = never_copied_now(self._tables)
        self._remote = configured(project)
        kept_in = [name for name, held in self._remote.datasets.items() if held.served]
        if not kept_in:
            raise ValueError("no dataset under remote: has served: true, so none can be followed")
        self._dataset = kept_in[0]
        # The build in use, its file, and what keeps both here while this process has them.
        self._held: tuple[BuildManifest, Path, IO[bytes]] | None = None
        self._looking = threading.Lock()
        self._due = 0.0
        self._looked_at: datetime | None = None
        # Why the last look took nothing, and why the build that LATEST names is not used here.
        self._problem: str | None = None
        self._unfit: Exception | None = None
        self._refused: str | None = None
        # The state of the dataset that there is no more to get from while this lake is as it was
        # then, and what was wrong with it.
        self._settled: tuple[str, tuple[str | None, bytes], str | None] | None = None

    def build(self) -> tuple[BuildManifest, Path]:
        """The build in use and the DuckDB file with its served tables."""
        if self._held is None:
            self._begin()
        if time.monotonic() >= self._due and self._looking.acquire(blocking=False):
            threading.Thread(target=self._look_and_release, daemon=True).start()
        return self._in_use()

    def look(self) -> State:
        """Ask the dataset now, and wait for what comes of it."""
        with self._looking:
            self._look()
        return self.state()

    def state(self) -> State:
        try:
            manifest, _ = self._in_use()
        except (OSError, ValueError) as exc:
            return State(None, None, self._looked_at, str(exc), self._refusal(exc))
        problem = str(self._unfit) if self._unfit else self._problem
        refusal = self._refusal(self._unfit)
        return State(manifest.build_id, manifest.built_at, self._looked_at, problem, refusal)

    def _refusal(self, now: Exception | None) -> str | None:
        """What is refused of the build that LATEST names here, or else of the dataset's."""
        return str(now) if isinstance(now, Unfit) else self._refused

    def _begin(self) -> None:
        """Wait for a look where there is nothing to answer with: the lake is empty, or this is
        newer code, which can't do with the build that is here."""
        with self._looking:
            for _ in range(2):
                try:
                    self._in_use()
                    return
                except (OSError, ValueError):
                    if time.monotonic() >= self._due:
                        self._look()
            self._soon()

    def _in_use(self) -> tuple[BuildManifest, Path]:
        """What LATEST names, unless the contracts here can't do with it, as where a server with
        newer code follows in this lake too. This one then stays on the build it had."""
        held = self._held
        if held and held[0].build_id == release.latest_id(self._lake / "builds"):
            self._unfit = None
            return held[:2]
        try:
            found = latest_build(self._lake)
            if found is None:
                raise ValueError(self._problem or "no build is in use here yet")
            self._refuse_unfit(found[1].parent)
            self._held = (*found, lease(found[1].parent))
        except (OSError, ValueError) as exc:
            if held is None or not held[1].is_file():
                raise
            self._unfit = exc.with_traceback(None)  # which would hold on to the build before
            return held[:2]
        self._unfit = None
        return found

    def _refuse_unfit(self, directory: Path) -> None:
        manifest = read_manifest(directory.parents[1], directory.name)
        wanted = {n: t for n, t in served_tables(self._tables).items() if n not in self._never}
        if lacking := _lacking(wanted, manifest, kept.served(directory)):
            raise Unfit(
                f"{manifest.build_id} does not hold what the contracts here ask: "
                f"{'; '.join(lacking)}. Run the code that goes with it, or build with these "
                "contracts and push"
            )

    def _look_and_release(self) -> None:
        try:
            self._look()
        finally:
            self._looking.release()

    def _look(self) -> None:
        """Nothing that goes wrong here may reach an answer."""
        self._due = time.monotonic() + self._every_s
        try:
            self._problem = self._take()
            if self._problem is None:
                self._refused = None
        except BuildFailed as exc:
            self._soon()
            self._problem = str(exc)
        except (OSError, ValueError) as exc:
            self._problem = str(exc)
            if isinstance(exc, Unfit):
                self._refused = str(exc)
        except Exception as exc:
            self._problem = type(exc).__name__  # its words may hold a value
        self._looked_at = datetime.now(UTC)

    def _soon(self) -> None:
        self._due = min(self._due, time.monotonic() + AGAIN_S)

    def _take(self) -> str | None:
        """Clear up, and take what is newer. Why a copy is not taken that would be fetched whole
        each time to find it damaged again, until the dataset changes."""
        tidy(self._lake)
        store = open_store(self._remote)
        there = f"{self._remote.owner or steadily(store.owner)}/{self._dataset}"
        state = steadily(lambda: private_state(store, there))
        if self._settled and self._settled[:2] == (state, self._served_here()):
            return self._settled[2]
        limit = self._project.config.build.memory_limit
        problem = None
        try:
            steadily(
                lambda: take_newer(
                    store,
                    self._lake,
                    there,
                    state,
                    self._refuse_unfit,
                    memory_limit=limit,
                    never=self._never,
                )
            )
        except Damaged as exc:
            problem = str(exc)
        self._settled = (state, self._served_here(), problem)
        return problem

    def _served_here(self) -> tuple[str | None, bytes]:
        """The build in use in this lake and its serving log, which a person may move as well."""
        builds = self._lake / "builds"
        log = builds / release.SERVING_LOG
        return release.latest_id(builds), log.read_bytes() if log.is_file() else b""


def _lacking(
    wanted: Mapping[str, Table], manifest: BuildManifest, held: Mapping[str, Any]
) -> list[str]:
    """What these tables have by their contracts and a build has not. More columns do no harm."""
    found = []
    for name, table in wanted.items():
        if name not in held:
            found.append(f"it has no {name}")
            continue
        asked = {column.name: column.kind for column in table.columns}
        columns = {column: kind for column, kind in held[name]["columns"] if column in asked}
        found += differences(asked, columns, name)
        then, now = manifest.contracts.get(table.id, table.version), table.version
        if then.split(".")[0] != now.split(".")[0]:
            found.append(
                f"{name} was made under version {then} of its contract, not {table.version}"
            )
    return found
