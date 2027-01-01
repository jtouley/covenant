"""Every promise of a value, of every type and in every place, asked at its limit and one step to
either side, and held against an answer that neither covenant nor DuckDB gave (judge.py)."""

import datetime as dt
import json
import math
import os
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import duckdb
import judge
import pytest
import yaml
from hypothesis import example, given, settings
from hypothesis import strategies as st
from judge import Moment, Pairs, Single

from covenant import promises, quality

# Daily CI samples new cases. A pull request repeats the same short run.
DAILY = os.getenv("GITHUB_EVENT_NAME") == "schedule"
GENERATE = settings(max_examples=50 if DAILY else 12, deadline=None, derandomize=not DAILY)
BOUNDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum")
WHOLE = {
    **{"TINYINT": 2**7, "SMALLINT": 2**15, "INTEGER": 2**31, "BIGINT": 2**63, "HUGEINT": 2**127},
    **{"UTINYINT": 2**8, "USMALLINT": 2**16, "UINTEGER": 2**32, "UBIGINT": 2**64},
    "UHUGEINT": 2**128,
}
DECIMALS = [(4, 1), (9, 2), (18, 2), (19, 2), (38, 0), (38, 2), (38, 10), (38, 37)]
MOMENTS = {
    "DATE": ("date", "2026-01-02", 86400),
    "TIMESTAMP": ("timestamp", "2026-01-02 00:00:00.5", 0.000001),
    "TIMESTAMP_S": ("timestamp", "2026-01-02 00:00:01", 1),
    "TIMESTAMP_MS": ("timestamp", "2026-01-02 00:00:00.5", 0.001),
    "TIMESTAMP_NS": ("timestamp", "2026-01-02 00:00:00.5", 0.000000001),
    "TIMESTAMP WITH TIME ZONE": ("timestamp", "2026-01-02T00:00:00.5+02:00", 0.000001),
    "TIME": ("time", "10:00:00.5", 0.000001),
}
Case = tuple[dict[str, Any], str, list[tuple[str, Any]]]  # its document, its type, its values


Limited = tuple[str, str, Any, list[tuple[str, Any]]]


def _numbers() -> Iterator[Limited]:
    """A type, a limit, and values at it and beside it, each as SQL and as Python has it."""
    yield from _whole()
    yield from _decimals()
    yield from _floating()


def _whole() -> Iterator[Limited]:
    for kind, most in WHOLE.items():
        for limit in {0, 1, most // 3, 2**53 + 1 if most > 2**60 else 7}:
            if len(str(limit)) <= 38:
                near = [n for n in (limit - 1, limit, limit + 1) if n >= 0 or kind[0] != "U"]
                yield kind, "integer", limit, [(str(n), n) for n in near]


def _decimals() -> Iterator[Limited]:
    for size, places in DECIMALS:
        step = Decimal(1).scaleb(-places)
        for limit in (Decimal(0), step * 7, step * (10 ** min(size, 17) // 3)):
            near = [limit - step, limit, limit + step]
            said = float(limit) if limit % 1 else int(limit)
            yield f"DECIMAL({size},{places})", "number", said, [(f"{n:f}", n) for n in near]


def _floating() -> Iterator[Limited]:
    for limit in (0, 0.1, -1.5, 1e-7, 1234567.891, 1e16):
        near = [math.nextafter(limit, -math.inf), float(limit), math.nextafter(limit, math.inf)]
        far = [("nan", math.nan), ("inf", math.inf), ("-inf", -math.inf)]
        yield "DOUBLE", "number", limit, [*((repr(n), n) for n in near), *far]
    for limit in (0, 0.5, 0.1, 1e-5, 16777216):
        held = float(judge.single(judge.said(limit)))
        near = [Single(judge.single(judge.said(n))) for n in (held - 1.5, held, held + 2)]
        yield (
            "FLOAT",
            "number",
            limit,
            [*((repr(float(n)), n) for n in near), ("nan", Single("nan"))],
        )


def _single(kind: str, logical: str, limit: Any, values: list[tuple[str, Any]]) -> Iterator[Case]:
    for option in BOUNDS:
        yield {"logicalType": logical, "logicalTypeOptions": {option: limit}}, kind, values
    yield {"logicalType": logical, "enum": [{"value": limit}]}, kind, values
    if logical == "integer" and kind not in ("HUGEINT", "UHUGEINT"):
        yield {"logicalType": logical, "logicalTypeOptions": {"multipleOf": 7}}, kind, values


def _moments() -> Iterator[Case]:
    for kind, (_, limit, _) in MOMENTS.items():
        yield from _single(*_moment(kind, limit))


def _moment(kind, limit) -> Limited:
    logical, _, step = MOMENTS[kind]
    at = judge.moment(limit, logical, kind.endswith("ZONE"))
    near = [Moment(at + round(n * step * 10**9)) for n in (-1, 0, 1)]
    return kind, logical, limit, [(_said(kind, n), n) for n in near]


def _said(kind: str, at: Moment) -> str:
    """The moment of so many nanoseconds, as DuckDB's own integers make it."""
    if kind == "DATE":
        return f"(date '1970-01-01' + {at // (86400 * 10**9)})::varchar"
    if kind == "TIME":
        return f"(time '00:00:00' + to_microseconds({at // 1000}))::varchar"
    return f"make_timestamp_ns({at})::varchar{" || '+00'" if kind.endswith('ZONE') else ''}"


def _texts() -> Iterator[Case]:
    texts = [("", ""), ("a", "a"), ("ab", "ab"), ("é!", "é!"), ("abc", "abc"), ("A'b", "A'b")]
    for options in ({"minLength": 2}, {"maxLength": 2}, {"pattern": "^[a-z]+$"}, {"pattern": "b"}):
        yield {"logicalType": "string", "logicalTypeOptions": options}, "VARCHAR", texts
    yield {"logicalType": "string", "enum": [{"value": "A'b"}, {"value": "a"}]}, "VARCHAR", texts
    flags = [("true", True), ("false", False)]
    yield {"logicalType": "boolean", "enum": [{"value": True}]}, "BOOLEAN", flags


def _cases() -> list[Case]:
    found = [case for one in _numbers() for case in _single(*one)]
    return [*found, *_moments(), *_texts()]


def _as_sql(text: str, kind: str) -> str:
    """A value of the type. A moment is SQL already, any other a text to cast."""
    if kind in MOMENTS:
        return f"cast({text} as {kind})"
    return f"cast('{text.replace("'", "''")}' as {kind})"


# Where a value may stand: the document and the type of what holds it, the SQL and the value.
PLACES = {
    "alone": lambda doc, kind: (doc, kind, "{0}", lambda v: v),
    "in a list": lambda doc, kind: (
        {"logicalType": "array", "items": doc | {"physicalType": kind}},
        f"{kind}[]",
        "[null, {0}]",
        lambda v: [None, v],
    ),
    "in a struct": lambda doc, kind: (
        {"logicalType": "object", "properties": [doc | {"physicalType": kind, "name": "a b"}]},
        f'STRUCT("a b" {kind})',
        "{{'a b': {0}}}",
        lambda v: {"a b": v},
    ),
    "in a map": lambda doc, kind: (
        {
            "logicalType": "map",
            "map": {
                "key": {"logicalType": "string", "physicalType": "VARCHAR"},
                "value": doc | {"physicalType": kind},
            },
        },
        f"MAP(VARCHAR, {kind})",
        "map {{'k': {0}}}",
        lambda v: Pairs([("k", v)]),
    ),
}


def _broken(shop, cases: list[Case], is_json: bool = False) -> list[tuple[set[int], set[int]]]:
    """Of each case, the rows that covenant's checks name, and those that the judge does. The last
    row has no value."""
    names = [f"c{n}" for n in range(len(cases))]
    columns = [
        {"name": name, "physicalType": kind, "description": "d", **doc}
        for name, (doc, kind, _) in zip(names, cases, strict=True)
    ]
    key = {"name": "id", "physicalType": "INTEGER", "logicalType": "integer", "description": "d"}
    document = {
        "apiVersion": "v3.2.0", "kind": "DataContract", "id": "int_judged", "version": "1.0.0",
        "status": "active", "customProperties": [{"property": "layer", "value": "intermediate"}],
        "schema": [{"name": "int_judged", "physicalType": "table", "description": "d", "properties":
                    [key | {"primaryKey": True, "primaryKeyPosition": 1}, *columns]}],
    }  # fmt: skip
    shop.write("contracts/models/int_judged.odcs.yaml", yaml.safe_dump(document, sort_keys=False))
    tables = shop.tables
    found: dict[str, set[int]] = {name: set() for name in names}
    with duckdb.connect() as con:
        con.execute("SET TimeZone = 'UTC'")
        most = max(len(values) for _, _, values in cases) + 1
        for name, (_, kind, values) in zip(names, cases, strict=True):
            given = [sql for sql, _ in values] + ["null"] * (most - len(values))
            made = " union all ".join(f"select {n} as id, {v} as v" for n, v in enumerate(given))
            con.execute(
                f"create table t_{name} as select id, cast(v as {kind}) as {name} from ({made})"
            )
        for check in quality.checks(tables["int_judged"], tables, promises=True):
            if check.column in found:
                rows = con.execute(check.rows_sql({quality.TABLE: f"t_{check.column}"})).fetchall()
                found[check.column] |= {row for (row,) in rows}
                ((count,),) = con.execute(
                    check.sql({quality.TABLE: f"t_{check.column}"})
                ).fetchall()
                assert count == len(rows), check.query
                assert (check.judged(count) == "pass") == (not rows), check.name
                sql = check.broken_sql().replace(quality.TABLE, f"t_{check.column}")
                assert bool(con.execute(sql).fetchall()) == bool(rows), check.name
    judged = []
    for column, (_, kind, values) in zip(columns, cases, strict=True):
        says = [
            judge.broken(column, is_json, "ZONE" in kind, value)
            for value in [*(v for _, v in values), *[None] * (most - len(values))]
        ]
        judged.append(
            {n for n, one in enumerate(says) if any(any(p.values()) for p in one.values())}
        )
    return list(zip(found.values(), judged, strict=True))


def _placed(place: str, case: Case) -> Case:
    doc, kind, values = case
    held, of, sql, value = PLACES[place](doc, kind)
    return held, of, [(sql.format(_as_sql(s, kind)), value(v)) for s, v in values]


@pytest.mark.parametrize("kind", WHOLE)
def test_whole_bounds_agree_with_the_judge(shop, kind) -> None:
    """Each example replaces the contract and opens a fresh database in _broken."""
    most = WHOLE[kind]
    low, high = (0 if kind.startswith("U") else -most), most - 1
    # Limits may have 38 digits. A neighbouring value can have 39.
    edge = 10**38 - 1
    first, last = max(low, -edge), min(high, edge)

    @GENERATE
    @example(first, "in a list")
    @example(last, "in a struct")
    @example(0, "alone")
    @example(last // 2, "in a map")
    @given(st.integers(first, last), st.sampled_from(tuple(PLACES)))
    def check(limit, place):
        near = [(str(n), n) for n in (limit - 1, limit, limit + 1) if low <= n <= high]
        _check_bounds(shop, place, (kind, "integer", limit, near))

    check()


def _check_bounds(shop, place, *limits: Limited) -> None:
    cases = []
    for kind, logical, limit, near in limits:
        for option in BOUNDS:
            doc = {"logicalType": logical, "logicalTypeOptions": {option: limit}}
            cases.append(_placed(place, (doc, kind, near)))
    for case, (ours, expected) in zip(cases, _broken(shop, cases), strict=True):
        assert ours == expected, case


def _price(size, scale, units) -> Limited:
    # Construct each neighbour separately. Adding a step can round a wide Decimal.
    near = []
    for n in (units - 1, units, units + 1):
        value = Decimal(f"{n}e-{scale}")
        near.append((f"{value:f}", value))
    return f"DECIMAL({size},{scale})", "number", float(near[1][1]), near


def _real(kind, limit) -> Limited:
    if kind == "FLOAT":
        # A 24-bit significand in [1, 2) has this spacing, also at negative values.
        step = 2**-23
        values = [Single(limit + i * step) for i in (-1, 0, 1)]
    else:
        values = [math.nextafter(limit, -math.inf), limit, math.nextafter(limit, math.inf)]
    return kind, "number", limit, [(repr(float(n)), n) for n in values]


def test_generated_numeric_limits(shop) -> None:
    @GENERATE
    @given(st.data(), st.sampled_from(tuple(PLACES)))
    def check(data, place):
        size, scale = data.draw(st.sampled_from(DECIMALS))
        # Keep the contract's float spelling exact in decimal, even at scale 37.
        cap = 10 ** min(15, size) - 2
        units = data.draw(st.integers(-cap, cap))
        mantissa = data.draw(st.integers(2**23 + 1, 2**24 - 2))
        sign = data.draw(st.sampled_from([-1, 1]))
        limit = data.draw(st.floats(-1e25, 1e25, allow_subnormal=False))
        _check_bounds(
            shop,
            place,
            _price(size, scale, units),
            _real("FLOAT", sign * mantissa / 2**23),
            _real("DOUBLE", limit),
        )

    check()


def test_generated_moments(shop) -> None:
    @GENERATE
    @given(
        st.dates(dt.date(1900, 1, 1), dt.date(2100, 12, 31)),
        st.integers(1, 86398),
        st.sampled_from(tuple(PLACES)),
    )
    def check(day, second, place):
        when = dt.datetime.combine(day, dt.time()) + dt.timedelta(seconds=second)
        limits = []
        for kind, (logical, _, _) in MOMENTS.items():
            text = {"date": str(day), "time": str(when.time()), "timestamp": str(when)}[logical]
            zoned = kind.endswith("ZONE")
            limit = text + ("+00:00" if zoned else "")
            limits.append(_moment(kind, limit))
        _check_bounds(shop, place, *limits)

    check()


def _options(n, text):
    """Other options, with a value and its neighbours or a field present and absent."""
    items = list(range(n))
    lists = [items[:-1], items, items + [0]]
    objects = [{str(i): i for i in range(size)} for size in (n - 1, n, n + 1)]
    return [
        ("integer", "INTEGER", {"multipleOf": n}, [n - 1, n, n + 1]),
        ("number", "DECIMAL(9,2)", {"multipleOf": n}, [n - 1, n, n + 1]),
        ("string", "VARCHAR", {"minLength": n, "maxLength": n, "pattern": "^a"}, [text]),
        ("array", "INTEGER[]", {"minItems": n, "maxItems": n, "uniqueItems": True}, lists),
        ("vector", "FLOAT[]", {"dimensions": n}, lists),
        ("object", "JSON", {"minProperties": n, "maxProperties": n, "required": ["0"]}, objects),
    ]


def test_every_checked_option_has_examples():
    generated = {logical: set(options) for logical, _, options, _ in _options(1, "a")}
    for logical in ("integer", "number", "date", "timestamp", "time"):
        generated.setdefault(logical, set()).update(BOUNDS)
    assert generated == promises._HOLDS


@GENERATE
@given(st.integers(1, 8), st.text("abcé' ", max_size=10))
def test_generated_options(n, text):
    with duckdb.connect() as con:
        for logical, kind, options, values in _options(n, text):
            doc = {"logicalType": logical, "logicalTypeOptions": options}
            checks = promises.limits(doc, "v", kind)
            assert {check.option for check in checks} == set(options)
            conditions = ", ".join(check.broken for check in checks)
            sql = f"select {conditions} from (select cast(? as {kind}) as v)"
            for value in values:
                held = json.dumps(value) if kind == "JSON" else value
                actual = con.execute(sql, [held]).fetchone()
                expected = tuple(
                    not judge.option(c.option, options[c.option], value, logical, False)
                    for c in checks
                )
                assert actual == expected, (kind, options, value)


@GENERATE
@given(st.integers(38, 76), st.sampled_from(BOUNDS), st.sampled_from([-1, 1]))
def test_a_whole_limit_is_refused_only_when_the_judge_cannot_take_it(digits, option, sign):
    given = sign * 10 ** (digits - 1)
    doc = {"logicalType": "integer", "logicalTypeOptions": {option: given}}
    if judge.supported(doc, "HUGEINT"):
        assert promises.limits(doc, "x", "HUGEINT")
    else:
        with pytest.raises(ValueError, match=f"takes {digits} digits"):
            promises.limits(doc, "x", "HUGEINT")


@pytest.mark.parametrize("place", PLACES)
def test_each_promise_is_judged_as_python_judges_it(shop, place) -> None:
    cases = [_placed(place, case) for case in _cases()]
    said = _broken(shop, cases)
    wrong = [
        f"{cases[n][:2]}: covenant {sorted(ours)}, the judge {sorted(judged)}"
        for n, (ours, judged) in enumerate(said)
        if ours != judged
    ]
    assert not wrong, "\n".join(wrong[:20])
    assert all(judged for _, judged in said if judged) and len(cases) > 200


JSON_VALUES = [
    *(True, False, 0, 1, 7, 8, -1, Decimal("1.5"), Decimal("7.0"), "7", "true", "", "ab", "abc"),
    *("nan", "epoch", "24-01-01", "2026-01-02", "2026-01-03", "2026-01-02T23:30:00-05:00"),
    *("2026-01-02 10:00:00", "10:00:00", "10:00:01", "1_000", [], [1], {}, {"x": 1}),
]
JSON_DOCS = [
    *({"logicalType": one} for one in judge.IN_A_JSON if one != "map"),
    {"logicalType": "integer", "logicalTypeOptions": {"minimum": 1, "exclusiveMaximum": 8}},
    {"logicalType": "number", "logicalTypeOptions": {"exclusiveMinimum": 1, "maximum": 1.5}},
    {"logicalType": "string", "logicalTypeOptions": {"minLength": 1, "maxLength": 2}},
    {"logicalType": "date", "logicalTypeOptions": {"maximum": "2026-01-02"}},
    {"logicalType": "timestamp", "logicalTypeOptions": {"maximum": "2026-01-03T00:00:00Z"}},
    {"logicalType": "time", "logicalTypeOptions": {"maximum": "10:00:00"}},
    {"logicalType": "integer", "enum": [{"value": 7}]},
    {"logicalType": "boolean", "enum": [{"value": True}]},
    {"logicalType": "string", "enum": [{"value": "ab"}, {"value": "true"}]},
    {"logicalType": "date", "enum": [{"value": "2026-01-02"}]},
]


@pytest.mark.parametrize("required", [False, True])
def test_a_value_in_a_json_is_judged_as_python_judges_it(shop, required) -> None:
    more = {"required": True} if required else {}
    held = [
        (lambda doc: {"logicalType": "array", "items": doc}, lambda v: [v]),
        (
            lambda doc: {"logicalType": "object", "properties": [doc | {"name": "a"}]},
            lambda v: {"a": v},
        ),
        (
            lambda doc: {
                "logicalType": "map",
                "map": {"key": {"logicalType": "string"}, "value": doc},
            },
            lambda v: {"k": v},
        ),
    ]
    cases = [
        (made(doc | more), "JSON", [(_json(holds(v)), holds(v)) for v in [None, *JSON_VALUES]])
        for doc in JSON_DOCS
        for made, holds in held
    ]
    wrong = [
        f"{cases[n][0]}: covenant {[cases[n][2][i][0] for i in sorted(ours - judged)]} alone, "
        f"the judge {[cases[n][2][i][0] for i in sorted(judged - ours)]} alone"
        for n, (ours, judged) in enumerate(_broken(shop, cases, is_json=True))
        if ours != judged
    ]
    assert not wrong, "\n".join(wrong[:20])


def _json(value: Any) -> str:
    return "'" + json.dumps(value, default=float).replace("'", "''") + "'"


def test_a_json_that_is_no_array_is_none(shop) -> None:
    doc = {"logicalType": "array", "items": {"logicalType": "integer"}, "required": True}
    values = [[1], {"a": 1}, "text", 5, None, []]
    ((ours, judged),) = _broken(shop, [(doc, "JSON", [(_json(v), v) for v in values])], True)
    assert ours == judged == {1, 2, 3, 4, 6}  # the last row has no JSON at all


def test_generated_nested_json(shop):
    """Keep the original token in the SQL so 7, 7.0, 7e0 and "7" take distinct paths."""

    @GENERATE
    @example(7, "integer", True, "minimum")
    @example(-1, "number", False, "exclusiveMaximum")
    @given(
        st.integers(-10000, 10000),
        st.sampled_from(["integer", "number"]),
        st.booleans(),
        st.sampled_from(BOUNDS),
    )
    def check(n, logical, required, option):
        leaf = {
            "name": "x",
            "logicalType": logical,
            "required": required,
            "logicalTypeOptions": {option: n},
        }
        obj = {"logicalType": "object", "properties": [leaf]}
        tokens = [
            str(n - 1),
            str(n + 1),
            str(n),
            f"{n}.0",
            f"{n}e0",
            f"{n}.5",
            f'"{n}"',
            "null",
            "true",
            "[]",
        ]
        cases = []
        for doc, pattern in [
            ({"logicalType": "array", "items": obj}, '[{"x": TOKEN}]'),
            (
                {"logicalType": "map", "map": {"key": {"logicalType": "string"}, "value": obj}},
                '{"a":{"x":TOKEN}}',
            ),
        ]:
            texts = [pattern.replace("TOKEN", token) for token in tokens]
            rows = [(f"'{text}'", json.loads(text, parse_float=Decimal)) for text in texts]
            cases.append((doc, "JSON", rows))
        for ours, expected in _broken(shop, cases, is_json=True):
            assert ours == expected, [tokens[i] for i in ours ^ expected]

    check()


@pytest.mark.parametrize("logical", ["integer", "number", "object", "array", "string"])
def test_json_uniqueness_follows_the_judge(logical):
    doc = {
        "logicalType": "array",
        "logicalTypeOptions": {"uniqueItems": True},
        "items": {"logicalType": logical},
    }
    if judge.supported(doc, "JSON"):
        assert promises.limits(doc, "v", "JSON")
    else:
        with pytest.raises(ValueError, match="uniqueItems"):
            promises.limits(doc, "v", "JSON")


@pytest.mark.parametrize("kind", [k for k in MOMENTS if k.startswith("TIMESTAMP")])
@pytest.mark.parametrize("option", BOUNDS)
def test_a_timestamp_bound_follows_the_judge(kind, option):
    day = {"logicalType": "date", "logicalTypeOptions": {option: "2026-01-01"}}
    timed = {"logicalType": "timestamp", "logicalTypeOptions": {option: "2026-01-01T00:00:00"}}
    assert not judge.supported(day, kind)
    with pytest.raises(ValueError, match="midnight"):
        promises.limits(day, "v", kind)
    assert judge.supported(timed, kind)
    assert promises.limits(timed, "v", kind)


@pytest.mark.parametrize("digits", [6, 15, 16, 18, 19, 37, 38, 39, 76])
@GENERATE
@given(st.integers(1, 9), st.sampled_from([-1, 1]))
def test_same_rule_limit_in_each_spelling(digits, leading, sign):
    from covenant.contracts import ContractError, Rule

    whole = sign * (leading * 10 ** (digits - 1) + 1)
    for limit in (whole, str(whole), f"{whole}.0", f"{whole}00e-2"):
        rule = Rule(
            {
                "name": "amount",
                "type": "sql",
                "query": "select count(*) from {object}",
                "mustBe": limit,
            }
        )
        if digits > 38:
            with pytest.raises(ContractError, match=f"takes {digits} digits"):
                rule.check()
        else:
            rule.check()
            assert rule.comparison.values == (whole,)
