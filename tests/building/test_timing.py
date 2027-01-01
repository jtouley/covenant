"""What a build cost, and the warning where one costs more than usual."""

import json

import pytest
from builds import HEADER, land, row, served

from covenant.build import release, run, timing


def took(cpu, models=None, kind="whole", machine="m"):
    return {"kind": kind, "machine": machine, "cpu_seconds": cpu, "models": models or {}}


FIVE = [took(cpu, {"a": 1.0, "b": 2.0}) for cpu in (9.0, 10.0, 30.0, 10.0, 11.0)]


@pytest.mark.parametrize(
    ("before", "now", "warns"),
    [
        (FIVE, took(12.0), False),  # a fifth more, and no more
        (FIVE, took(12.1), True),
        (FIVE[1:], took(50.0), False),  # too few to say what is usual
        ([took(1.0)] * 5, took(2.9), False),  # nearly three times as much, and not two seconds
        ([took(1.0)] * 5, took(3.1), True),
        (FIVE, took(50.0, kind="goes on"), False),
        (FIVE, took(50.0, machine="other"), False),
        ([took(40.0)] * 5 + FIVE, took(12.1), True),  # only the last five count
        ([*FIVE, took(1.0, kind="goes on")], took(12.1), True),
    ],
)
def test_a_build_warns_when_it_takes_more_than_usual(before, now, warns) -> None:
    assert bool(timing.slower(before, now)) == warns


def test_it_names_the_models_that_slowed_down() -> None:
    said = timing.slower(FIVE, took(20.0, {"a": 1.05, "b": 9.0, "c": 3.0}))
    assert said == (
        "this build took 20.0 s of processor time, and the last 5 of its kind took 10.0 s. "
        "Slower: b took 9.0 s (it took 2.0 s), c took 3.0 s (it is new)"
    )
    assert timing.slower(FIVE, took(20.0, {"a": 1.0})).endswith("No model stands out")


def test_a_slow_build_is_served_and_says_so(shop, capsys) -> None:
    land(shop, HEADER + row("A"))
    shop.sync()
    run.build(shop.project)
    log = shop.project.lake() / "builds" / release.RUNS
    (first,) = release.read_records(log)
    cost = first["took"]
    assert cost["kind"] == "whole" and cost["cpu_seconds"] > 0 and cost["peak_mb"] > 10
    assert "stg_orders" in cost["models"]
    quick = first | {"took": cost | {"cpu_seconds": 0.1, "models": {}}}
    failed = quick | {"outcome": "failed"}
    older = {name: said for name, said in first.items() if name != "took"}
    log.write_text("".join(f"{json.dumps(one)}\n" for one in [older, failed, *[quick] * 4]))
    land(shop, HEADER + row("B", "2026-02-04"), "2026-02")
    run.build(shop.project)
    assert "WARN this build took" not in capsys.readouterr().err  # four that passed
    second = served(shop)
    log.write_text("".join(f"{json.dumps(quick)}\n" for _ in range(5)))
    land(shop, HEADER + row("C", "2026-02-05"), "2026-03")
    made = run.build(shop.project)
    said = capsys.readouterr().err
    assert "WARN this build took" in said and "the last 5 of its kind took 0.1 s" in said
    assert served(shop) != second and served(shop) in str(made)
