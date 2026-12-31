"""A number that a contract holds against its own past: over a column, and over builds."""

import json
import random
from decimal import Decimal, localcontext
from fractions import Fraction
from itertools import product
from types import SimpleNamespace

import duckdb
import pytest
from builds import HEADER, land, row, served
from models import table

from covenant import bands
from covenant.bands import Band
from covenant.build import release
from covenant.build.run import BuildHeld, build
from covenant.contracts import ContractError
from covenant.quality import checks, results, without_a_past


def rule(name: str = "in_band", severity: str = "warning", **band) -> dict:
    return {"name": name, "description": "d", "type": "custom", "engine": "covenant",
            "implementation": {"band": band}, "severity": severity}  # fmt: skip


def off(band: Band, *values: float) -> list[tuple[int, bool]]:
    """Each step that was judged, and whether it was off."""
    rows = ", ".join(f"('a', {step}, {value}::double)" for step, value in enumerate(values))
    points = f"select [series] as series, step, value from (values {rows}) v(series, step, value)"
    return duckdb.sql(f"select step, off from ({band.judged(points)}) order by 1").fetchall()


# The middle of 10, 12, 14, 16 is 13, and they are 2 from it at the median: 3 x 1.4826 x 2 = 8.9.
PAST = (10, 12, 14, 16)


@pytest.mark.parametrize(
    ("words", "value", "is_off"),
    [
        ({"mads": 3}, 21, False),
        ({"mads": 3}, 22, True),
        ({"mads": 3}, 4, True),
        ({"mads": 3, "side": "below"}, 22, False),
        ({"mads": 3, "side": "above"}, 4, False),
        ({"mads": 3, "share": "100%"}, 25, False),  # the wider of the two
        ({"mads": 3, "least": 1}, 22, True),
        ({"share": "10%"}, 14.3, False),
        ({"share": "10%"}, 14.4, True),
        ({"least": 0.5}, 12.4, True),
        ({"times": 2}, 26, False),
        ({"times": 2}, 26.1, True),
        ({"times": 2}, 6.4, True),
    ],
)
def test_how_far_a_value_may_be_off(words, value, is_off) -> None:
    band = Band(of="x", over="week", last=8, atLeast=4, **words)
    assert off(band, *PAST, value) == [(4, is_off)]


@pytest.mark.parametrize("words", [{"times": 3}, {"mads": 3}, {"least": 1, "side": "above"}])
def test_a_newest_step_without_a_number_is_off(words) -> None:
    band = Band(of="x", over="week", last=8, atLeast=2, **words)
    assert off(band, 10, 10, 10, "null") == [(2, False), (3, True)]
    # Without enough of a past nothing is said of it, and one that others follow is no news.
    assert off(band, 10, "null") == []
    assert off(band, 10, 10, "null", 10) == [(3, False)]
    # Rows that name no step are none, so they do not hide which one is the newest.
    given = "(1, 10), (2, 10), (3, null), (null, {})"
    for value, last in (("null", []), ("10", [(None, False)])):
        points = "select [] as series, step, value::double as value "
        points += f"from (values {given.format(value)}) v(step, value)"
        found = duckdb.sql(f"select step, off from ({band.judged(points)}) order by 1").fetchall()
        assert found == [(3, True), *last]


@pytest.mark.parametrize(
    ("value", "side", "is_off"),
    [
        (-10, "both", False),
        (-30, "both", False),
        (-31, "both", True),
        (-31, "below", True),
        (-31, "above", False),
        (-3.4, "both", False),
        (-3.3, "both", True),
        (-3.3, "above", True),
        (-3.3, "below", False),
        (10, "above", True),
        (10, "below", False),
    ],
)
def test_times_goes_by_size_where_the_past_is_below_0(value, side, is_off) -> None:
    band = Band(of="x", over="week", last=8, atLeast=4, times=3, side=side)
    assert off(band, *[-10] * 4, value) == [(4, is_off)]


def test_a_step_without_enough_of_a_past_is_not_judged() -> None:
    band = Band(of="x", over="week", last=2, atLeast=2, times=2)
    assert off(band, 1, 1, 1, 9) == [(2, False), (3, True)]
    # Without `last`, every step is held against all.
    assert off(Band(of="x", over="_period", times=2, side="below"), 10, 10, 4) == [
        (0, False), (1, False), (2, True),
    ]  # fmt: skip


def of_weeks(shop, **band):
    """What the rule of a table with one row for each shop and week finds in rows made by hand."""
    fields = {"shop": "VARCHAR!", "week": "DATE!", "events": "BIGINT"}
    table(shop, "int_made", fields)
    shop.write("transform/models/intermediate/int_made.sql", "select 1")
    shop.edit("covenant.yaml", lambda d: d.update(handwritten="allow"))
    asked = {"of": "events", "over": "week", "per": ["shop"], "last": 8, "atLeast": 2, "times": 3}
    shop.edit("contracts/models/int_made.odcs.yaml",
              lambda d: d["schema"][0].update(quality=[rule(**asked | band)]))  # fmt: skip
    tables = shop.tables
    return next(c for c in checks(tables["int_made"], tables) if c.name == "in_band")


def test_each_series_has_a_past_of_its_own(cups) -> None:
    check, con = of_weeks(cups), duckdb.connect()
    con.execute("create table made (shop varchar, week date, events bigint)")
    for shop, events in (("a", 10), ("b", 90)):
        weeks = "select ?, date '2026-01-05' + (7 * i)::int, ? from range(4) t(i)"
        con.execute(f"insert into made {weeks}", [shop, events])
    query = check.query.replace("{object}", "made")
    assert (check.severity, con.execute(query).fetchone()) == ("warning", (0,))
    con.execute("insert into made values ('a', date '2026-02-02', 90)")
    assert con.execute(query).fetchone() == (1,)
    filtered = of_weeks(cups, filter="shop <> 'a'").query.replace("{object}", "made")
    assert con.execute(filtered).fetchone() == (0,)


@pytest.mark.parametrize(("weeks", "status"), [(2, "no_data"), (3, "pass")])
def test_a_band_without_a_past_has_judged_nothing(cups, tmp_path, weeks, status) -> None:
    check, warehouse = of_weeks(cups), tmp_path / "warehouse.duckdb"
    tables = {"int_made": cups.tables["int_made"]}
    schema = tables["int_made"].schema
    rows = "select 'a' as shop, date '2026-01-05' + (7 * i)::int as week, 10 as events"
    with duckdb.connect(str(warehouse)) as con:
        con.execute(f"create schema if not exists {schema}")
        con.execute(f"create table {schema}.int_made as {rows} from range({weeks}) t(i)")
    empty = without_a_past(warehouse, tables)
    told = results(tables, {check.test_name: "pass"}, {check.test_name: 0.0}, empty=empty)
    assert [one.status for one in told if one.rule == "in_band"] == [status]


@pytest.mark.parametrize(
    ("band", "said"),
    [
        ({"times": None}, "say how far"),
        ({"mads": 3}, "say how far"),
        ({"last": 1}, "atLeast asks for more steps"),
        ({"of": "evnts"}, "names evnts, which is no column"),
        ({"over": "builds", "last": None, "atLeast": 1}, "say how many of them"),
        ({"within": 3}, "within"),
        ({"times": float("inf")}, "times"),
        ({"times": None, "least": 0}, "least"),
        # Python's own decimals would round each of these before anybody counted its digits.
        ({"times": "1." + "9" * 29}, "a factor of 30 digits"),
        ({"times": None, "least": "0." + "9" * 29}, "a factor of 30 digits"),
        ({"times": None, "share": "99." + "9" * 29 + "%"}, "a factor of 31 digits"),
    ],
)
def test_a_band_that_says_too_little_is_refused(cups, band, said) -> None:
    with pytest.raises(ContractError, match=said):
        of_weeks(cups, **band)


@pytest.mark.parametrize("taken", ["rows", "builds"])
def test_a_column_is_not_taken_for_the_rows_or_the_builds(cups, taken) -> None:
    table(cups, "int_made", {"shop": "VARCHAR!", taken: "BIGINT"})
    said = rule(of="rows", over="builds", last=2, atLeast=1, times=2)
    cups.edit(
        "contracts/models/int_made.odcs.yaml", lambda d: d["schema"][0].update(quality=[said])
    )
    with pytest.raises(ContractError, match=f"{taken} are the {taken} themselves"):
        bands.check(cups.tables)


# On the edge ---------------------------------------------------------------------

CENTS, WHOLE, FAR = "DECIMAL(10,2)", "BIGINT", 2**52
# The kind of the column, its past, how far off a value may be, the last value that is in the band
# on each side, and the smallest step out of it.
EDGES = [
    (CENTS, ["0.90"], {"times": 3}, "0.30", "2.70", "0.01"),
    (CENTS, ["0.70"], {"times": 3}, "0.24", "2.10", "0.01"),
    (CENTS, ["-0.90"], {"times": 3}, "-2.70", "-0.30", "0.01"),
    (CENTS, ["1.10"], {"times": 1.1}, "1.00", "1.21", "0.01"),
    (CENTS, ["0.30"], {"share": "10%"}, "0.27", "0.33", "0.01"),
    (CENTS, ["-0.30"], {"share": "10%"}, "-0.33", "-0.27", "0.01"),
    (CENTS, ["80.00"], {"share": "0.1%"}, "79.92", "80.08", "0.01"),
    (CENTS, ["0.30"], {"share": "0%"}, "0.30", "0.30", "0.01"),
    (CENTS, ["0.30"], {"least": 0.03}, "0.27", "0.33", "0.01"),
    (CENTS, ["0.30"], {"least": 0.01, "share": "10%"}, "0.27", "0.33", "0.01"),
    # The middle of two is 0.105 and has a digit more than they have: 10% of it is 0.0105.
    ("DECIMAL(10,4)", ["0.1000", "0.1100"], {"share": "10%"}, "0.0945", "0.1155", "0.0001"),
    (CENTS, ["0.10", "0.11"], {"least": 0.015}, "0.09", "0.12", "0.01"),
    # The middle is 0.25, and at the median they are 0.10 from it: 1 x 1.4826 x 0.10 = 0.14826.
    ("DECIMAL(10,5)", ["0.1", "0.2", "0.3", "0.4"], {"mads": 1}, "0.10174", "0.39826", "0.00001"),
    (WHOLE, [FAR], {"times": 2}, FAR // 2, FAR * 2, 1),
    (WHOLE, [2**53 + 1], {"share": "0%"}, 2**53 + 1, 2**53 + 1, 1),
    (WHOLE, [2**53 + 1], {"least": 1}, 2**53, 2**53 + 2, 1),
    ("DECIMAL(38,2)", ["90071992547409.93"], {"times": 3},
     "30023997515803.31", "270215977642229.79", "0.01"),
    # Factors that a float can't hold.
    (WHOLE, [0], {"least": 2**53 + 3}, -(2**53) - 3, 2**53 + 3, 1),
    (WHOLE, [1], {"times": 2**53 + 1}, 1, 2**53 + 1, 1),
    ("DECIMAL(30,2)", [0], {"least": "9007199254740993.25"}, "-9007199254740993.25",
     "9007199254740993.25", "0.01"),
]  # fmt: skip


def around(low, high, step) -> list[tuple[Decimal, bool]]:
    """The last values in a band and the first ones out of it, with whether each is off."""
    low, high, step = Decimal(low), Decimal(high), Decimal(step)
    return [(low - step, True), (low, False), (high, False), (high + step, True)]


@pytest.mark.parametrize(("kind", "past_", "words", "low", "high", "step"), EDGES)
def test_a_value_on_the_edge_is_in_the_band(kind, past_, words, low, high, step) -> None:
    band = Band(of="n", over="week", last=8, atLeast=len(past_), **words)
    for value, is_off in around(low, high, step):
        rows = ", ".join(f"({i}, '{n}'::{kind})" for i, n in enumerate([*past_, value]))
        points = band.points().replace("{object}", f"(values {rows}) t(week, n)")
        said = duckdb.sql(f"select off from ({band.judged(points)}) where step = {len(past_)}")
        assert (value, said.fetchall()) == (value, [(is_off,)])


@pytest.mark.parametrize(("kind", "past_", "words", "low", "high", "step"), EDGES)
def test_a_build_on_the_edge_is_in_the_band(
    cups, tmp_path, kind, past_, words, low, high, step
) -> None:
    """The numbers go through a warehouse and the builds' log, as those of a build do."""
    given = {"of": "n", "over": "builds", "per": ["shop"], "last": 8, "atLeast": 1, "times": None}
    table(cups, "int_t", {"shop": "VARCHAR!", "n": kind})
    asked = {k: v for k, v in (given | words).items() if v is not None}
    cups.edit("contracts/models/int_t.odcs.yaml",
              lambda d: d["schema"][0].update(quality=[rule(**asked)]))  # fmt: skip
    tables = {"int_t": cups.tables["int_t"]}

    def numbers(name: str, value) -> dict:
        warehouse = tmp_path / f"{name}.duckdb"
        with duckdb.connect(str(warehouse)) as con:
            con.execute(f"create schema if not exists {tables['int_t'].schema}")
            made = f"{tables['int_t'].schema}.int_t"
            con.execute(f"create table {made} as select 'a' as shop, '{value}'::{kind} as n")
        return bands.measured(tables, warehouse)

    before = [(f"b{i}", numbers(f"b{i}", value)) for i, value in enumerate(past_)]
    log = [{"action": "serve", "to": name} for name, _ in before]
    (tmp_path / release.SERVING_LOG).write_text("".join(json.dumps(e) + "\n" for e in log))
    for place, (value, is_off) in enumerate(around(low, high, step)):
        runs = [*before, ("now", numbers(f"now{place}", value))]
        (tmp_path / release.RUNS).write_text("".join(
            json.dumps({"build_id": name, "outcome": "passed", "bands": found}) + "\n"
            for name, found in runs))  # fmt: skip
        assert (value, len(bands.judged(tables, tmp_path, "now"))) == (value, int(is_off))


def test_every_price_of_a_small_shop_is_judged_as_decimals_are() -> None:
    """Each pair of a price before and one now, beside the same question asked in Python."""
    words = [{"times": 3}, {"times": 1.1}, {"share": "10%"}, {"share": "0%"}, {"least": 0.07}]
    for said in words:
        band = Band(of="n", over="week", per=("pair",), last=1, **said)
        values = ("select a * 1000 + b as pair, week, (case week when 1 then a else b end / 100)"
                  "::decimal(10, 2) as n from range(1, 121) x(a), range(1, 121) y(b), "
                  "(values (1), (2)) w(week)")  # fmt: skip
        points = band.points().replace("{object}", f"({values})")
        found = dict(duckdb.sql(f"select series[1], off from ({band.judged(points)})").fetchall())
        for a, b in product(range(1, 121), repeat=2):
            if "times" in said:
                times = Decimal(str(said["times"]))
                is_off = b * times < a or b > a * times
            elif "share" in said:
                is_off = abs(b - a) * 100 > a * int(said["share"].rstrip("%"))
            else:
                is_off = abs(b - a) > 7
            assert found[str(a * 1000 + b)] == is_off, (said, a, b)


def middle(numbers: list[Fraction]) -> Fraction:
    ranked = sorted(numbers)
    return (ranked[(len(ranked) - 1) // 2] + ranked[len(ranked) // 2]) / 2


def off_by_fractions(words: dict, past_: list[Fraction], value: Fraction) -> bool:
    """The rule of the docs, asked a second time in exact fractions."""
    usual = middle(past_)
    if "times" in words:
        times = Fraction(str(words["times"]))
        if usual < 0:
            return value < usual * times or value * times > usual
        return value * times < usual or value > usual * times
    wide = [Fraction(0)]
    if "mads" in words:
        spread = middle([abs(one - usual) for one in past_])
        wide.append(Fraction(str(words["mads"])) * Fraction("1.4826") * spread)
    wide.append(Fraction(words.get("share", "0%").rstrip("%")) / 100 * abs(usual))
    wide.append(Fraction(str(words.get("least", 0))))
    return abs(value - usual) > max(wide)


@pytest.mark.parametrize("words", [
    {"times": 3}, {"times": 1.1}, {"share": "10%"}, {"share": "0%"}, {"mads": 1}, {"mads": 0.5},
    {"mads": 2, "share": "0.1%", "least": 0.01},
], ids=str)  # fmt: skip
@pytest.mark.parametrize("last", [None, 1, 2, 5])
def test_long_histories_are_judged_as_fractions_are(words, last) -> None:
    """Numbers of every length, and beside them the ones on an edge. The middle of two long ones is
    what DuckDB's own median rounds."""
    dice = random.Random(str((words, last)))  # noqa: S311 - made-up numbers, the same each time
    band = Band(of="n", over="week", per=("s",), last=last, **words)
    series = []
    for _ in range(60):
        size = 10 ** dice.randint(1, 24)
        steps = [dice.choice([1, 1, -1]) * dice.randint(1, size) for _ in range(dice.randint(2, 7))]
        before = [Fraction(n, 100) for n in steps[-(last or 0) :]]
        reach = Fraction(str(words.get("times", 1))) + Fraction(words.get("share", "0%")[:-1]) / 100
        steps.append(round(middle(before) * reach * 100) + dice.choice([-1, 0, 1]))
        series.append(steps)
    rows = ", ".join(
        f"({s}, {week}, '{Decimal(n).scaleb(-2):f}'::decimal(38, 2))"
        for s, steps in enumerate(series) for week, n in enumerate(steps)
    )  # fmt: skip
    points = band.points().replace("{object}", f"(values {rows}) t(s, week, n)")
    asked = f"select series[1]::int, step, off from ({band.judged(points)})"
    expected = {}
    for s, steps in enumerate(series):
        numbers = [Fraction(n, 100) for n in steps]
        for week, value in enumerate(numbers):
            if window := numbers if last is None else numbers[max(0, week - last) : week]:
                expected[s, week] = off_by_fractions(words, window, value)
    assert {(s, week): said for s, week, said in duckdb.sql(asked).fetchall()} == expected
    assert len(set(expected.values())) == 2


@pytest.mark.parametrize(
    ("before", "value", "words", "is_off"),
    [
        (0.9, 0.3, {"times": 3}, False),
        (0.7, 2.1, {"times": 3}, False),
        (0.3, 0.33, {"share": "10%"}, False),
        (0.3, 0.1 + 0.2, {"share": "0%"}, False),
        (0.9, 0.2999999, {"times": 3}, True),
        (0.7, 2.1000001, {"times": 3}, True),
        (0.3, 0.3300001, {"share": "10%"}, True),
        (0.3, 0.3000001, {"share": "0%"}, True),
        (0, 0, {"times": 3}, False),
        (0, 1e-300, {"times": 3}, True),
    ],
)
def test_a_double_is_off_only_past_its_own_noise(before, value, words, is_off) -> None:
    assert off(Band(of="x", over="week", last=8, **words), before, value) == [(1, is_off)]


@pytest.mark.parametrize("values", [("1e36", "1e36"), ("1e34", "1e34"), ("1", "1e36")])
def test_a_column_too_long_to_compare_says_so_and_shows_no_value(values) -> None:
    band = Band(of="n", over="week", last=1, times=1.0001)
    rows = ", ".join(f"({i}, '{n}'::decimal(38, 0))" for i, n in enumerate(values))
    points = band.points().replace("{object}", f"(values {rows}) t(week, n)")
    with pytest.raises(duckdb.Error, match="a number is too long to compare exactly") as failed:
        duckdb.sql(f"select off from ({band.judged(points)})").fetchall()
    assert "0000" not in str(failed.value)


def test_a_factor_that_no_decimal_holds_beside_its_column_is_refused(cups) -> None:
    with pytest.raises(ContractError, match="a factor of 30 digits"):
        of_weeks(cups, times=None, least=1e-29)
    with pytest.raises(ContractError, match="a factor of 21 digits"):  # times 1.4826
        of_weeks(cups, times=None, least=None, mads=2**53 + 1)
    cups.edit("contracts/models/int_made.odcs.yaml", lambda d: next(
        c for c in d["schema"][0]["properties"] if c["name"] == "events"
    ).update(physicalType="DECIMAL(38,30)", logicalType="number"))  # fmt: skip
    quality = [rule(of="events", over="week", per=["shop"], last=8, times=1.0000001)]
    cups.edit("contracts/models/int_made.odcs.yaml",
              lambda d: d["schema"][0].update(quality=quality))  # fmt: skip
    with pytest.raises(ContractError, match="events has 30 digits behind the point"):
        bands.of(cups.tables["int_made"])


# Over builds ---------------------------------------------------------------------


def orders(shop, n: int, name: str) -> None:
    """So many orders of one day. Named otherwise, they are new ones that add up to the same."""
    land(shop, HEADER + b"".join(row(f"{name}{i}") for i in range(n)))


@pytest.fixture
def counted(shop):
    """A shop whose build may hold twice the orders that the last three did, once there are two."""
    asked = rule(severity="error", of="rows", over="builds", last=3, atLeast=2, times=2)
    shop.edit("contracts/models/int_orders.odcs.yaml",
              lambda d: d["schema"][0].setdefault("quality", []).append(asked))  # fmt: skip
    shop.sync()
    return shop


def test_a_build_unlike_those_before_it_is_held_until_somebody_accepts_it(counted, capsys) -> None:
    for name in "ab":
        orders(counted, 10, name)
        before = build(counted.project)
    said = capsys.readouterr().err
    assert "int_orders.in_band: 0 builds came before, and it needs 2" in said
    assert "int_orders.in_band: 1 builds came before, and it needs 2" in said
    orders(counted, 40, "c")
    with pytest.raises(BuildHeld, match="int_orders.in_band: 40, where 10 is usual") as held:
        build(counted.project)
    assert served(counted) == before.build_id
    # Asked again, it is held again: what was never in use is no past.
    with pytest.raises(BuildHeld, match="40, where 10 is usual"):
        build(counted.project)
    build(counted.project, accept_id=held.value.build_id, accept_shrink="a second shop opened")
    *_, moved = release.serving_log(counted.project.lake() / "builds")
    assert "40, where 10 is usual" in moved["reason"]
    capsys.readouterr()
    orders(counted, 40, "d")
    build(counted.project)  # the past begins with the build that was accepted
    assert "int_orders.in_band: 1 builds came before, and it needs 2" in capsys.readouterr().err


def past(
    tmp_path,
    *moves: tuple[str, str, dict[str | None, float | None]],
    days: list[str] | None = None,
    accepted: tuple[str, ...] = (),
) -> None:
    """The logs of builds that ended as `moves` say: a build, how it was served, its numbers.
    `days` are the runs that they are of, and `accepted` the bands that the owner accepted."""
    runs, log = [], []
    for place, (build_id, action, numbers) in enumerate(moves):
        band = {"values": {json.dumps([name]): value for name, value in numbers.items()}}
        band |= {"as_of": days[place]} if days else {}
        runs.append({"build_id": build_id, "outcome": "passed", "bands": {"int_t.in_band": band}})
        moved = {"action": action, "to": build_id, "build_id": build_id, "reason": "r"}
        moved |= {"bands": [*accepted]} if action in ("accept_shrink", "hold") else {}
        log += [moved] if action else []
    for name, entries in ((release.RUNS, runs), (release.SERVING_LOG, log)):
        (tmp_path / name).write_text("".join(json.dumps(e) + "\n" for e in entries))


def told(shop, tmp_path, severity: str = "warning", **band) -> list[tuple[str, bool]]:
    """What the build `now` is told. A word that is None is left out of the band."""
    table(shop, "int_t", {"shop": "VARCHAR!", "n": "BIGINT"})
    given = {"of": "n", "per": ["shop"], "over": "builds", "last": 3, "atLeast": 2, "times": 2}
    said = {word: value for word, value in (given | band).items() if value is not None}
    asked = rule(severity=severity, **said)
    shop.edit("contracts/models/int_t.odcs.yaml", lambda d: d["schema"][0].update(quality=[asked]))
    return [(one.line, one.asked) for one in bands.judged(shop.tables, tmp_path, "now")]


def test_what_was_never_in_use_is_no_past(cups, tmp_path) -> None:
    ten, now = {"a": 10}, ("now", "", {"a": 30})
    past(tmp_path, ("b1", "serve", ten), ("b2", "serve", ten), now)
    assert told(cups, tmp_path) == [("int_t.in_band: a is 30, where 10 is usual", True)]
    # A draft that nobody served, and one that was held.
    past(tmp_path, ("b1", "serve", ten), ("b2", "draft", ten), ("b3", "hold", ten), now)
    assert told(cups, tmp_path) == [("int_t.in_band: 1 builds came before, and it needs 2", False)]


def test_of_several_builds_of_one_run_the_last_counts(cups, tmp_path) -> None:
    moves = [("b1", "serve", {"a": 10}), ("b2", "serve", {"a": 90}), ("b3", "serve", {"a": 12})]
    past(tmp_path, *moves, ("now", "", {"a": 90}), days=["1", "2", "2", "3"])
    assert told(cups, tmp_path) == [("int_t.in_band: a is 90, where 11 is usual", True)]


def test_a_number_that_is_gone_is_told(cups, tmp_path) -> None:
    both = {"a": 10, "b": 5}
    past(tmp_path, ("b1", "serve", both), ("b2", "serve", both), ("now", "", {"a": 10}))
    assert told(cups, tmp_path) == [("int_t.in_band: no number any more for b", False)]
    past(tmp_path, ("b1", "serve", both), ("b2", "serve", both), ("now", "", {}))
    assert ("int_t.in_band found no number to judge", False) in told(cups, tmp_path)


def test_a_private_project_writes_no_number_of_a_row_into_its_log(counted) -> None:
    counted.edit("covenant.yaml", lambda d: d.setdefault("build", {}).update(private=True))
    counted.generate()  # a count of rows is no value of one
    asked = rule(of="amount", over="builds", last=3, times=2)
    counted.edit("contracts/models/int_orders.odcs.yaml",
                 lambda d: d["schema"][0].update(quality=[asked]))  # fmt: skip
    with pytest.raises(ContractError, match="its log would hold"):
        counted.generate()


def test_a_number_without_end_is_none(cups, tmp_path) -> None:
    ten = {"a": 10}
    past(tmp_path, ("b1", "serve", ten), ("b2", "serve", ten), ("now", "", {"a": float("inf")}))
    assert told(cups, tmp_path) == [("int_t.in_band: a has no number, where 10 is usual", True)]


def test_a_series_without_a_name_is_told_like_any_other(cups, tmp_path) -> None:
    ten = {None: 10}
    before = [("b1", "serve", ten), ("b2", "serve", ten)]
    past(tmp_path, *before, ("now", "", {None: 90}))
    assert told(cups, tmp_path) == [("int_t.in_band: (none) is 90, where 10 is usual", True)]
    past(tmp_path, *before, ("now", "", {"a": 10}))
    assert ("int_t.in_band: no number any more for (none)", False) in told(cups, tmp_path)


def test_a_build_is_not_held_against_another_of_its_own_run(cups, tmp_path) -> None:
    asked = {"last": 1, "atLeast": 1}
    moves = [("b1", "serve", {"a": 10}), ("b2", "serve", {"a": 90, "b": 5})]
    past(tmp_path, *moves, ("now", "", {"a": 90}), days=["1", "2", "2"])
    assert told(cups, tmp_path, **asked) == [
        ("int_t.in_band: a is 90, where 10 is usual", True),
        # What the last build had and this one lacks is told, of the same run too.
        ("int_t.in_band: no number any more for b", False),
    ]
    past(tmp_path, *moves[:1], ("b2", "serve", {"a": 90}), ("now", "", {"a": 10}),
         days=["1", "2", "2"])  # fmt: skip
    assert told(cups, tmp_path, **asked) == []


def test_a_series_whose_rows_lost_their_number_is_off(cups, tmp_path) -> None:
    both = {"a": 10, "b": 5}
    before = [("b1", "serve", both), ("b2", "serve", both)]
    past(tmp_path, *before, ("now", "", {"a": 10, "b": None}))
    assert told(cups, tmp_path) == [("int_t.in_band: b has no number, where 5 is usual", True)]
    past(tmp_path, *before[:1], ("now", "", {"a": 10, "b": None}))
    assert ("int_t.in_band: no number any more for b", False) in told(cups, tmp_path)
    past(tmp_path, *before, ("now", "", {"a": None, "b": None}))
    assert ("int_t.in_band found no number to judge", False) in told(cups, tmp_path)


def test_a_build_that_was_gone_back_to_has_the_past_that_it_had(cups, tmp_path) -> None:
    """The accepted build was the only past that was left, though the owner had taken it back."""
    ten, forty = {"a": 10}, {"a": 40}
    before = [("b1", "serve", ten), ("b2", "serve", ten)]
    past(tmp_path, *before, ("b3", "accept_shrink", forty), ("b2", "rollback", ten),
         ("now", "", {"a": 41}), accepted=("int_t.in_band",))  # fmt: skip
    assert told(cups, tmp_path) == [("int_t.in_band: a is 41, where 10 is usual", True)]
    # What came after the build in use, and was left, is no past either, accepted or not.
    past(tmp_path, *before, ("b3", "serve", {"a": 19}), ("b2", "rollback", ten),
         ("now", "", {"a": 21}))  # fmt: skip
    assert told(cups, tmp_path, last=1, atLeast=1) == [
        ("int_t.in_band: a is 21, where 10 is usual", True)
    ]
    # And forward again.
    past(tmp_path, *before, ("b3", "accept_shrink", forty), ("b2", "rollback", ten),
         ("b3", "rollback", forty), ("now", "", {"a": 41}),
         accepted=("int_t.in_band",))  # fmt: skip
    assert told(cups, tmp_path, atLeast=1) == []


@pytest.mark.parametrize(
    ("first", "later"),
    [
        ("hold", 40),  # the build that was left in its favour stood in its past, though it is later
        ("draft", 10),  # it has no past of its own, so what was in use before it is that
    ],
)
def test_a_build_first_served_by_going_back_to_it_has_a_past(cups, tmp_path, first, later) -> None:
    ten = {"a": 10}
    past(tmp_path, ("b1", "serve", ten), ("b2", first, ten), ("b3", "serve", {"a": later}),
         ("b2", "rollback", ten), ("now", "", {"a": 41}))  # fmt: skip
    assert told(cups, tmp_path, last=2, atLeast=2) == [
        ("int_t.in_band: a is 41, where 10 is usual", True)
    ]


def test_who_serves_a_build_that_a_band_held_accepts_it(cups, tmp_path) -> None:
    ten, forty = {"a": 10}, {"a": 40}
    builds = [("b1", "serve", ten), ("b2", "serve", ten), ("b3", "hold", forty),
              ("b3", "rollback", forty), ("now", "", {"a": 41})]  # fmt: skip
    past(tmp_path, *builds)
    assert told(cups, tmp_path, atLeast=1) != []  # held for something else
    past(tmp_path, *builds, accepted=("int_t.in_band",))
    assert told(cups, tmp_path, atLeast=1) == []


def test_a_run_that_failed_takes_no_number_away(cups, tmp_path) -> None:
    """`--rebuild` builds the same again, and may run out of time."""
    ten = {"a": 10}
    past(tmp_path, ("b1", "serve", ten), ("b2", "serve", ten), ("now", "", ten))
    with (tmp_path / release.RUNS).open("a") as log:
        log.write(json.dumps({"build_id": "now", "outcome": "timed_out"}) + "\n")
    assert told(cups, tmp_path) == []


def in_use(runs: list[dict], log: list[tuple[str, str]], now: str = "now") -> list[int]:
    """The numbers that a build is held against, oldest first."""
    moves = [{"action": action, "to": build, "build_id": build} for action, build in log]
    past = bands._past(SimpleNamespace(name="n"), runs, moves, now)
    return [step["null"] for step in bands._steps(SimpleNamespace(name="n"), past, None)[0]]


def ran(build_id: str, number: int, **more) -> dict:
    measured = {"n": {"values": {"null": number}}}
    return {"build_id": build_id, "outcome": "passed", "bands": measured, **more}


def test_going_back_to_a_build_from_before_the_log_leaves_no_past() -> None:
    runs = [ran("old", 9), ran("a", 10), ran("b", 12)]
    log = [("adopt", "old"), ("serve", "a"), ("rollback", "old")]
    assert in_use(runs, log) == []
    assert in_use(runs, [*log, ("serve", "b")]) == [12]


@pytest.mark.parametrize(
    "later",
    [ran("a", 20, rebuild=True), {"build_id": "a", "outcome": "failed", "rebuild": True}],
    ids=["rebuilt", "failed"],
)
def test_what_was_measured_when_a_build_was_served_stays(later) -> None:
    assert in_use([ran("a", 10), later], [("serve", "a")]) == [10]


def test_a_build_from_before_bands_measured_nothing() -> None:
    runs = [{"build_id": "old", "outcome": "passed"}, ran("a", 10), ran("b", 12)]
    assert in_use(runs, [("serve", "old"), ("serve", "a"), ("serve", "b")], now="b") == [10]


def test_a_hold_ends_no_past_and_to_serve_again_is_no_going_back() -> None:
    log = [("serve", "a"), ("hold", "a"), ("serve", "b"), ("serve", "a")]
    assert in_use([ran("a", 10), ran("b", 12)], log) == [12, 10]


def test_only_a_band_that_was_accepted_begins_its_past_again(cups, tmp_path) -> None:
    ten = {"a": 10}
    moves = [("b1", "serve", ten), ("b2", "serve", ten), ("b3", "accept_shrink", ten)]
    past(tmp_path, *moves, ("now", "", {"a": 90}))
    assert told(cups, tmp_path) == [("int_t.in_band: a is 90, where 10 is usual", True)]
    past(tmp_path, *moves, ("now", "", {"a": 90}), accepted=("int_other.in_band",))
    assert told(cups, tmp_path) == [("int_t.in_band: a is 90, where 10 is usual", True)]
    past(tmp_path, *moves, ("now", "", {"a": 90}), accepted=("int_t.in_band",))
    assert told(cups, tmp_path) == [("int_t.in_band: 1 builds came before, and it needs 2", False)]


def test_rows_that_were_accepted_as_lost_leave_a_band_its_past(counted) -> None:
    """The mart loses a day, which the owner accepts. The band was not asked about."""
    days = ["2026-02-03", "2026-02-04"]
    for name in "ab":
        land(counted, HEADER + b"".join(row(f"{name}{i}", days[i % 2]) for i in range(10)))
        build(counted.project)
    orders(counted, 10, "c")
    with pytest.raises(BuildHeld) as held:
        build(counted.project)
    assert "in_band" not in str(held.value)
    build(counted.project, accept_id=held.value.build_id, accept_shrink="the shop was shut")
    orders(counted, 40, "d")
    with pytest.raises(BuildHeld, match="int_orders.in_band: 40, where 10 is usual"):
        build(counted.project)


def test_a_number_too_long_to_compare_exactly_is_told_and_not_rounded(cups, tmp_path) -> None:
    """Of the 38 digits of a decimal the factor takes 1, the middles 2 and a distance 1."""
    long, short = {"a": 10**34, "b": 10}, {"a": 10**33, "b": 10}
    past(tmp_path, ("b1", "serve", long), ("b2", "serve", long), ("now", "", long))
    said = "int_t.in_band: a has a number too long to compare exactly with the factor of the band"
    assert told(cups, tmp_path) == [(said, False)]
    # The other series is judged all the same.
    past(tmp_path, ("b1", "serve", long), ("b2", "serve", long), ("now", "", long | {"b": 21}))
    assert told(cups, tmp_path) == [
        (said, False),
        ("int_t.in_band: b is 21, where 10 is usual", True),
    ]
    # One digit less, and it is judged to the last of them.
    for value, off_ in ((2 * 10**33, []), (2 * 10**33 + 1, [True])):
        past(tmp_path, ("b1", "serve", short), ("b2", "serve", short),
             ("now", "", {"a": value, "b": 10}))  # fmt: skip
        assert [asked for _, asked in told(cups, tmp_path)] == off_


def test_a_long_factor_leaves_the_numbers_fewer_digits(cups, tmp_path) -> None:
    words = {"last": 1, "atLeast": 1, "times": 1.00000000001}
    past(tmp_path, ("b1", "serve", {"a": 10**25}), ("now", "", {"a": 10**25 + 1}))
    said = "int_t.in_band: a has a number too long to compare exactly with the factor of the band"
    assert told(cups, tmp_path, **words) == [(said, False)]
    # 10^22 times that is 10^22 + 10^11.
    for value, off_ in ((10**22 + 10**11, 0), (10**22 + 10**11 + 1, 1)):
        past(tmp_path, ("b1", "serve", {"a": 10**22}), ("now", "", {"a": value}))
        assert len(told(cups, tmp_path, **words)) == off_


ONCE = {"last": 1, "atLeast": 1, "times": None, "share": "0%"}


def told_of(shop, tmp_path, *numbers: dict, **words) -> list[tuple[str, bool]]:
    """What the last of these builds is told, where each before it was in use."""
    *before, now = numbers
    past(tmp_path, *((f"b{i}", "serve", one) for i, one in enumerate(before)), ("now", "", now))
    return told(shop, tmp_path, **ONCE | words)


@pytest.mark.parametrize("before", [[], [{"a": 1e12}], [{"a": 1e12}, {"a": 10**40}]])
def test_what_a_series_held_before_its_window_changes_nothing(cups, tmp_path, before) -> None:
    held, now = {"a": 10**12}, {"a": 10**12 + 1}
    assert [asked for _, asked in told_of(cups, tmp_path, *before, held, now)] == [True]
    assert told_of(cups, tmp_path, *before, held, held) == []


def test_each_series_is_compared_as_its_own_numbers_are(cups, tmp_path) -> None:
    """Of one the window holds a DOUBLE, of one a number that is too long, and one is exact."""
    before = {"a": 1e12, "b": 10**40, "c": 10**12}
    now = {"a": 10**12, "b": 10**40, "c": 10**12 + 1}
    said = "int_t.in_band: b has a number too long to compare exactly with the factor of the band"
    assert told_of(cups, tmp_path, before, now) == [
        (said, False),
        ("int_t.in_band: c is 1,000,000,000,001, where 1,000,000,000,000 is usual", True),
    ]


def test_a_series_that_left_out_builds_is_held_against_its_own_last_ones(cups, tmp_path) -> None:
    """Three builds without it are no steps of it: its last two are 10 and 12, not the DOUBLE and
    not the long one before them."""
    words = {"last": 2, "atLeast": 2, "share": None, "least": 1}
    gaps = [{"a": 1e40, "b": 1}, {"a": 10**40, "b": 1}, {"a": 10}, {"b": 1}, {"a": 12}]
    gaps += [{"b": 1}, {"b": 1}]
    assert told_of(cups, tmp_path, *gaps, {"a": 12, "b": 1}, **words) == []
    assert told_of(cups, tmp_path, *gaps, {"a": 13, "b": 1}, **words) == [
        ("int_t.in_band: a is 13, where 11 is usual", True),
    ]


def test_a_long_number_without_enough_of_a_past_is_not_judged(cups, tmp_path) -> None:
    said = told_of(cups, tmp_path, {"a": 10**40}, {"a": 10**40}, last=2, atLeast=2)
    assert said == [("int_t.in_band: 1 builds came before, and it needs 2", False)]


def test_a_column_that_was_a_double_is_held_against_what_it_was(cups, tmp_path) -> None:
    before = [("b1", "serve", {"a": 0.9}), ("b2", "serve", {"a": 0.9})]
    past(tmp_path, *before, ("now", "", {"a": "0.45"}))
    assert told(cups, tmp_path) == []
    past(tmp_path, *before, ("now", "", {"a": "0.44"}))
    assert told(cups, tmp_path) == [("int_t.in_band: a is 0.44, where 0.9 is usual", True)]


def test_a_band_keeps_its_factor_even_in_a_low_precision_application():
    with localcontext(prec=4):
        band = Band(of="n", over="week", share="12.3456789%")
    assert "0.123456789::decimal(10, 9)" in band._out
