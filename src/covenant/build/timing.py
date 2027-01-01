"""What a build cost, and whether it costs more than usual.

    clock = Clock()
    ...                                          dbt runs
    took = clock.took([target], kind="whole")    seconds, processor time, memory, each model
    slower(records, took)                        a warning, or nothing

`covenant build` writes this into its line of builds/runs.jsonl and warns on the screen. It is never
a reason to refuse a build, and no part of its id. A project that runs dbt itself can do the same
with a log of its own.

Processor time is compared, and not the time that passed: that grows with whatever else the machine
does. Usual is the middle one of the last builds that passed, of the same kind and on the same kind
of machine.
"""

import json
import os
import platform
import resource
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from statistics import median
from typing import Any

ENOUGH = 5  # builds, before anything is called usual
SHARE, SECONDS = 1.2, 2.0  # a build that takes more than both warns
SHOWN = 3  # models
TOOK = "took"


class Clock:
    """Runs from when it is made. It counts what this process and those it waited for use."""

    def __init__(self) -> None:
        self._began, self._cpu = time.monotonic(), _cpu()

    def took(self, targets: Iterable[Path], kind: str) -> dict[str, Any]:
        """The record of one build. `targets` are the folders in which dbt left its results, and
        `kind` tells builds apart that do different work."""
        return {
            "kind": kind,
            "machine": machine(),
            "seconds": round(time.monotonic() - self._began, 1),
            "cpu_seconds": round(_cpu() - self._cpu, 1),
            "peak_mb": _peak_mb(),
            "models": _models(targets),
        }


def _cpu() -> float:
    used = [resource.getrusage(w) for w in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    return sum(one.ru_utime + one.ru_stime for one in used)


def _peak_mb() -> int:
    """The most memory that any one process it waited for held."""
    held = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return round(held / (1 << 20 if sys.platform == "darwin" else 1 << 10))


def machine() -> str:
    """The kind of machine, and never its name."""
    try:
        said = Path("/proc/cpuinfo").read_text(encoding="utf-8")
    except OSError:
        said = ""
    called = [line.partition(":")[2].strip() for line in said.splitlines() if "model name" in line]
    chip = called[0] if called else platform.machine()
    return f"{platform.system()}, {os.cpu_count()} x {chip}"


def _models(targets: Iterable[Path]) -> dict[str, float]:
    """The seconds that each model took, by its name."""
    found: dict[str, float] = {}
    for target in targets:
        try:
            ended = json.loads((target / "run_results.json").read_text(encoding="utf-8"))["results"]
        except (OSError, ValueError, KeyError):
            continue  # it was stopped before it wrote them
        for one in ended:
            kind, _, name = str(one["unique_id"]).partition(".")
            if kind == "model":
                name = name.rpartition(".")[2]
                found[name] = round(found.get(name, 0) + float(one["execution_time"]), 2)
    return found


def slower(records: Sequence[Mapping[str, Any]], took: Mapping[str, Any]) -> str:
    """A warning where a build took more than usual, or an empty text. `records` are those of the
    builds before that passed, oldest first."""
    alike = [
        one
        for one in records
        if (one.get("kind"), one.get("machine")) == (took["kind"], took["machine"])
    ][-ENOUGH:]
    if len(alike) < ENOUGH:
        return ""
    usual, now = median(one["cpu_seconds"] for one in alike), took["cpu_seconds"]
    if now <= usual * SHARE or now - usual <= SECONDS:
        return ""
    return (
        f"this build took {now:.1f} s of processor time, and the last {ENOUGH} of its kind took "
        f"{usual:.1f} s. {_grown(alike, took['models'])}"
    )


def _grown(alike: Sequence[Mapping[str, Any]], models: Mapping[str, float]) -> str:
    """The models that account for most of it."""
    more = []
    for name, seconds in models.items():
        before = [one["models"][name] for one in alike if name in one["models"]]
        usual = median(before) if before else 0.0
        if seconds > usual * SHARE and seconds - usual >= 0.1:
            said = f"it took {usual:.1f} s" if before else "it is new"
            more.append((seconds - usual, f"{name} took {seconds:.1f} s ({said})"))
    if not more:
        return "No model stands out"
    return "Slower: " + ", ".join(text for _, text in sorted(more, reverse=True)[:SHOWN])
