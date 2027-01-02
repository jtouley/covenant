"""The words in which a contract says what a row is and what a column holds.

Each has one meaning and one form of SQL, and names columns and models, never SQL. What one model
says in two steps is two models, so nothing written here selects from a query of its own.

    source: [{model, columns, values}, ...]   rows of several models (stacked.py)
    matching: [{model, on, rows}]             rows kept or dropped by whether a row matches
    elements: {of, element, position}         one row for each element of a list
    capture: {of, pattern, group}             what a named pattern finds in a text, or empty
    found: {of, pattern}                      whether it finds anything
    elements: {of, read: lines, ...}          or for each line of a text; read: matches, with
                                              pattern and group, for each match of a named pattern
    elements: {of, read: json or yaml, at}    or for each item that `at` names; ** for every one
    key: {of, at}                             what a column of JSON holds under a name, as text
    latest: {key, order}                      one row for each key (latest.py)
    measure                                   one figure of a group
    previous, next                            the value of the row before or after
    mapped                                    a value for each value
    matching                                  on a column: whether a row matches
    default                                   what stands where there is no value
    rounded                                   with how many decimals a DOUBLE is given

A form that depends on how rows happen to lie is refused, naming the column that would decide.
"""

import datetime as dt
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from functools import cache
from typing import Any

import duckdb

from covenant.column_types import is_number, places
from covenant.contracts import Column, ContractError, Table, one_row_per_key
from covenant.joined import every as read_of_joins
from covenant.settings import Settings, as_type, named
from covenant.sqlread import parsed
from covenant.sqltext import DIGITS, UnsupportedPrecision, check_digits, literal, number, quote
from covenant.written import is_a_moment
from covenant.yaml_json import NAME as YAML_JSON

PLAIN = ("count_distinct", "sum", "min", "max", "average", "median", "any", "every")
FIGURES = ("count", *PLAIN, "quantile", "last", "first")
_CALLS = {"count_distinct": "count", "average": "avg", "any": "bool_or", "every": "bool_and"}
# Between two values, where DuckDB gives a DOUBLE, or cuts off what the column's own decimals lack.
MADE_EXACT = ("average", "median", "quantile")
ROWS = "rows"  # in {count: rows}
HAS = "has "  # before a column in `where`: it is not empty
_ASKED = re.compile(f"(not |{HAS})?(.*)", re.DOTALL)
Model = Callable[[str], Table]


def src(name: str) -> str:
    return f"src.{quote(name)}"


def _names(given: Any) -> bool:
    return isinstance(given, list) and bool(given) and all(isinstance(n, str) for n in given)


def _shape(given: Any, needs: Collection[str], may: Collection[str] = ()) -> bool:
    return isinstance(given, dict) and set(needs) <= set(given) <= {*needs, *may}


# ----------------------------------------------------------------- fixed values


@cache
def _cast(text: str, kind: str) -> str | None:
    try:
        ((found,),) = duckdb.execute(f"SELECT CAST(CAST({text} AS {kind}) AS VARCHAR)").fetchall()
    except duckdb.Error:
        return None
    return str(found)


def fixed(value: Any, kind: str, what: str, settings: Settings) -> str:
    """A fixed value or a setting as SQL of that type, or a refusal if it is no such value."""
    if name := named(value):
        try:
            return as_type(name, kind, settings)
        except ContractError as exc:
            raise ContractError(f"{what}: {exc}") from exc
    if kind.endswith("[]"):
        if value != []:
            raise ContractError(f"{what}: the only fixed list is an empty one, []")
        return f"CAST([] AS {kind})"
    asked = {"VARCHAR": str, "BOOLEAN": bool}.get(kind)
    if asked is not None and isinstance(value, asked):
        return literal(value)
    if asked is None and _is_one(value, kind):
        text = _said(value) if isinstance(value, int | float) else literal(value)
        return f"CAST({text} AS {kind})"
    quotes = "; put it in quotes" if kind == "VARCHAR" else ""
    raise ContractError(f"{what}: {value!r} is no {kind}{quotes}")


def _is_one(value: Any, kind: str) -> bool:
    """Whether a value is one of a type of numbers or of times, with nothing lost."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        held = _cast(_said(value), kind) if is_number(kind) else None
        return held is not None and _same(held, value)
    if not isinstance(value, str | dt.date):
        return False
    if is_number(kind) or not is_a_moment(str(value), kind):
        return False
    return _cast(literal(value), kind) is not None


def _said(value: float) -> str:
    """A number of a contract with every digit: DuckDB makes a DOUBLE of 1e+23, which is less."""
    try:
        return number(value) if isinstance(value, float) else repr(value)
    except ValueError:  # it has more digits than a DECIMAL, as a DOUBLE of 1e300 has
        return repr(value)


def _same(held: str, value: float) -> bool:
    try:
        # What a DOUBLE holds is written another way: 1e+23 comes back as 9.999999999999999e+22.
        same = float(held) == value if isinstance(value, float) and "e" in held.lower() else False
        return Decimal(held) == Decimal(repr(value)) or same
    except InvalidOperation:
        return False


# ------------------------------------------------------------ what a column holds


def text(column: Column) -> str | None:
    """The SQL of a column that is worked out from its source alone, and not only handed on."""
    if expression := column.custom("expression"):
        return str(expression)
    if (given := column.custom("measure")) is not None:
        return _measure(column.name, given)
    for word, call in (("previous", "lag"), ("next", "lead")):
        if (given := column.custom(word)) is not None:
            return _neighbour(f"{column.name}: {word}", given, call)
    if (given := column.custom("carry")) is not None:
        return _carry(column.name, given)
    if (given := column.custom("span")) is not None:
        return _span(column.name, given)
    if given := column.custom("capture") or column.custom("found") or column.custom("key"):
        # Which column it reads, and no more: the pattern is covenant.yaml's, which `value` has.
        return f"regexp_matches({src(str(given['of']))}, '')"
    return None


def _read(column: Column, source: Table, table: Table) -> str | None:
    """The SQL of `capture` or `found`, or None if the column has neither."""
    if column.custom("key") is not None:
        return _held(column, source)
    word = next((w for w in ("capture", "found") if column.custom(w) is not None), None)
    if word is None:
        return None
    given, capture = column.custom(word), word == "capture"
    if not _shape(given, {"of", "pattern"}, {"group"} if capture else ()):
        more = ", group" if capture else ""
        raise ContractError(f"{column.name}: {word} is {{of: <a column>, pattern: <name>{more}}}")
    of = source.column(str(given["of"]))
    if of.kind != "VARCHAR":
        raise ContractError(
            f"{column.name}: {word}: {source.id}.{of.name} is {of.kind}, and {word} reads a text"
        )
    if column.kind != (kind := "VARCHAR" if capture else "BOOLEAN"):
        raise ContractError(f"{column.name}: {word} gives a {kind}, not a {column.kind}")
    found, group = pattern(table, str(given["pattern"]), given.get("group", 0))
    if not capture:
        return f"regexp_matches({src(of.name)}, {found})"
    # regexp_extract gives '' where nothing matches, and for a group that the match leaves out; the
    # list of all matches holds nothing for both.
    return f"regexp_extract_all({src(of.name)}, {found}, {group})[1]"


def _held(column: Column, source: Table) -> str:
    """What a column of JSON text holds under `key`, as a text: its own value without `at`."""
    given = column.custom("key")
    if not _shape(given, {"of"}, {"at"}) or not _STEP_NAME.fullmatch(str(given.get("at", "a"))):
        raise ContractError(f"{column.name}: key is {{of: <a column of JSON>, at: <a name>}}")
    of = source.column(str(given["of"]))
    if of.kind != "VARCHAR" or column.kind != "VARCHAR":
        raise ContractError(f"{column.name}: key reads a text (VARCHAR) and gives one")
    path = "$" + "".join(f'."{given["at"]}"' if "at" in given else "")
    doc = document(src(of.name), "json")
    return f"json_extract_string({doc}, {literal(path)})"


def _measure(name: str, given: Any) -> str:
    asked = [figure for figure in FIGURES if isinstance(given, dict) and figure in given]
    more = {"quantile": {"at"}, "last": {"by"}, "first": {"by"}}.get("".join(asked[:1]), set())
    if len(asked) != 1 or not _shape(given, {asked[0], *more}, {"where"}):
        raise ContractError(
            f"{name}: measure is one of {{count: rows}}, {{<figure>: <column>}} with "
            f"{', '.join(PLAIN)}, {{quantile: <column>, at: 0.9}}, and {{last: <column>, by: "
            "[columns]} or first, each with where: [names of true or false columns] if it is of "
            "some rows only, [has <column>] for those where that one is not empty, or {<column>: "
            "<value>} for those that hold that value"
        )
    (figure,) = asked
    of = given[figure]
    if not isinstance(of, str):
        raise ContractError(f"{name}: measure: {figure} names one column")
    return _figure(figure, of, given, src(of)) + _only(name, given)


def _figure(figure: str, of: str, given: Mapping[str, Any], taken: str) -> str:
    """The aggregate. `taken` is the SQL of the values it is of."""
    if figure == "count" and of == ROWS:
        return "count(*)"
    if figure in ("last", "first"):
        # The value of that row, empty or not, where arg_max passes over an empty one. DuckDB works
        # it out as arg_max_null, over a key that costs a third less than a struct. Where `by` ties
        # the value itself decides, an empty one as the greatest, so there is one answer.
        by = ", ".join(f"{src(name)} asc" for name in [*given["by"], of])
        return f"{figure}({src(of)} order by {by})"
    if figure == "quantile":
        at = given["at"]
        return f"quantile_cont({taken}, {at if named(at) else repr(at)})"
    distinct = "distinct " if figure == "count_distinct" else ""
    return f"{_CALLS.get(figure, figure)}({distinct}{taken})"


def rules(given: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The columns that `where` names, each with what it asks: `not `, `has ` or nothing."""
    named = given.get("where") or []
    if isinstance(named, dict):
        return []  # equals() reads those
    found = [_ASKED.fullmatch(name) for name in ([named] if isinstance(named, str) else named)]
    return [(one[1] or "", one[2]) for one in found if one]


def equals(given: Mapping[str, Any]) -> dict[str, Any]:
    """The columns that the `where` of a measure gives a value for, each with that value."""
    named = given.get("where")
    return {str(of): held for of, held in named.items()} if isinstance(named, dict) else {}


def _only(name: str, given: Mapping[str, Any]) -> str:
    where = given.get("where")
    if where is None:
        return ""
    equal = equals(given)
    if not equal and not isinstance(where, str) and not _names(where):
        raise ContractError(
            f"{name}: measure: where lists columns, [is_ok, not is_partial, has price], or gives "
            "each its value, {kind: small}"
        )
    asked = [_asked(how, _rule(of)) for how, of in rules(given)]
    asked += [f"{_rule(of)} = {_one(name, of, held)}" for of, held in equal.items()]
    return f" filter (where {' and '.join(asked)})"


def _one(name: str, of: str, held: Any) -> str:
    """The one value of a column that `where` asks for. check_equal knows the column's type."""
    if held is None or isinstance(held, dict | list):
        said = "an empty value equals none" if held is None else "that is not one value"
        raise ContractError(
            f"{name}: measure: where asks that {of} is {held!r}, and {said}. Say that rule as a "
            "BOOLEAN column in the model before, and name it: where: [is_so]"
        )
    if isinstance(held, float):  # 1e+16 would have DuckDB compare a DECIMAL as a DOUBLE
        try:
            return number(held)
        except ValueError as exc:
            raise ContractError(f"{name}: measure: where: {of}: {exc}") from None
    return str(held) if named(held) else literal(held)


def _asked(how: str, of_sql: str) -> str:
    return f"{of_sql} is not null" if how == HAS else f"{how}{of_sql}"


def _rule(name: str) -> str:
    """A column of the source, or `join.column`, for which joined.py puts the join's own name."""
    return ".".join(map(quote, name.split("."))) if "." in name else src(name)


def _neighbour(where: str, given: Any, call: str) -> str:
    steps = given.get("steps", 1) if isinstance(given, dict) else 0
    if (
        not _shape(given, {"column", "by"}, {"per", "steps"})
        or not isinstance(given["column"], str)
        or not all(_names(given[part]) for part in ("by", "per") if part in given)
        or type(steps) is not int
        or steps < 1
    ):
        raise ContractError(
            f"{where} is {{column: <the source's column>, per: [columns], by: [columns]}}, with "
            "steps: 2 for the row after next"
        )
    per = f"partition by {', '.join(map(src, given['per']))} " if "per" in given else ""
    far = "" if steps == 1 else f", {steps}"
    by = ", ".join(f"{src(name)} asc" for name in given["by"])
    return f"{call}({src(given['column'])}{far}) over ({per}order by {by})"


def _carry(name: str, given: Any) -> str:
    if (
        not _shape(given, {"column", "by"}, {"per"})
        or not isinstance(given["column"], str)
        or not all(_names(given[part]) for part in ("by", "per") if part in given)
    ):
        raise ContractError(
            f"{name}: carry is {{column: <the source's column>, per: [columns], by: [columns]}}"
        )
    per = f"partition by {', '.join(map(src, given['per']))} " if "per" in given else ""
    by = ", ".join(f"{src(column)} asc" for column in given["by"])
    return (
        f"last_value({src(given['column'])} ignore nulls) over ({per}order by {by} "
        "rows between unbounded preceding and current row)"
    )


# A heading's level: the six of Markdown and of HTML.
_LEVELS = range(1, 7)


def _span(name: str, given: Any) -> str:
    if (
        not _shape(given, {"level", "position"}, {"per"})
        or not all(isinstance(given[part], str) for part in ("level", "position"))
        or not ("per" not in given or _names(given["per"]))
    ):
        raise ContractError(
            f"{name}: span is {{level: <a column>, position: <a column>, per: [columns]}}"
        )
    level, at = src(given["level"]), src(given["position"])
    per = f"partition by {', '.join(map(src, given['per']))}" if "per" in given else ""
    after = f"over ({per} order by {at} rows between 1 following and unbounded following)"
    cases = " ".join(
        f"when {n} then min(case when {level} <= {n} then {at} end) {after}" for n in _LEVELS
    )
    last = f"max({at}) over ({per})"
    held = f"{level} between {_LEVELS[0]} and {_LEVELS[-1]}"
    return f"case when {held} then coalesce(case {level} {cases} end - 1, {last}) end"


def value(column: Column, source: Table, table: Table | None = None) -> str | None:
    """The checked SQL of a word that needs nothing but the row, or None if the column has none
    of them. `table` is the column's own."""
    if (given := column.custom("measure")) is not None:
        made = _measure(column.name, given)
        _check_measure(column, given, source)
        return _between(column, given, source) or made
    for word in ("previous", "next"):
        if (given := column.custom(word)) is not None:
            _check_neighbour(column, word, source)
            return text(column)
    for word, judged in (("carry", _check_carry), ("span", _check_span)):
        if column.custom(word) is not None:
            held = text(column)  # refuses a shape that the judge could not read
            judged(column, source)
            return held
    if table is not None and (read := _read(column, source, table)):
        return read
    return _mapped(column, source, table) if column.custom("mapped") is not None else None


def _between(column: Column, given: Mapping[str, Any], source: Table) -> str | None:
    """An average, a median or a quantile with every digit that decides how it is rounded, where
    the plain aggregate lacks some (docs/contracts.md, Rounding)."""
    figure = next((word for word in MADE_EXACT if word in given), None)
    if figure is None:
        return None
    of, only = source.column(given[figure]), _only(column.name, given)
    into, held = column.kind.startswith("DECIMAL"), _exact_places(of.kind)
    if into and held is None:
        # As covenant_round does: written out, a DOUBLE is the number that it stands for.
        wide = min(DIGITS, (_exact_places(column.kind) or 0) + 6)
        made = _figure(figure, of.name, given, src(of.name))
        return f"CAST(CAST({made}{only} AS VARCHAR) AS DECIMAL({DIGITS}, {wide}))"
    if held is None or not (into or (of.kind.startswith("DECIMAL") and figure != "average")):
        return None
    if figure == "average":
        return _mean(column, of, held, only)
    # TODO(jtouley/covenant#90): the wider type goes once DuckDB doesn't cut off a median at the
    # decimals of its column (duckdb/duckdb#30602).
    # A quantile lies between two values by the decimals of `at`, a median by a half. DuckDB can
    # end one step below a quantile, so that has a decimal more, which is then rounded away.
    lies = held + (_places_of(given["at"]) if figure == "quantile" else 1)
    wide = _fits(column, of, lies + (figure == "quantile"))
    taken = f"CAST({src(of.name)} AS DECIMAL({DIGITS}, {wide}))"
    made = f"{_figure(figure, of.name, given, taken)}{only}"
    return made if wide == lies else f"CAST({made} AS DECIMAL({DIGITS}, {lies}))"


def _exact_places(kind: str) -> int | None:
    """The decimals of a type that a DECIMAL can hold: a UHUGEINT has a digit too many."""
    return None if kind == "UHUGEINT" else places(kind)


def _mean(column: Column, of: Column, held: int, only: str) -> str:
    """The sum is exact, and so is a division of whole numbers. What it cuts off stands behind the
    digit by which the column rounds, and never turns that one."""
    wide = _fits(column, of, max(held, (_exact_places(column.kind) or 0) + 1))
    total = f"CAST(sum({src(of.name)}){only} AS DECIMAL({DIGITS}, {wide}))"
    whole = f"CAST(replace(CAST({total} AS VARCHAR), '.', '') AS HUGEINT)"
    return f"{whole} // count({src(of.name)}){only} * {Decimal(1).scaleb(-wide):f}"


def _places_of(at: Any) -> int:
    """The decimals of an `at`: of a setting, which only the build knows, the first six count."""
    return 6 if named(at) else -int(Decimal(repr(at)).as_tuple().exponent)


def _fits(column: Column, of: Column, wide: int) -> int:
    try:
        check_digits(wide, f"to round this figure of {of.name}, a {of.kind},")
    except UnsupportedPrecision as exc:
        told = f"{exc}. Give {of.name}, {column.name} or at fewer decimals"
        raise ContractError(f"{column.name}: measure: {told}") from None
    return wide


def _check_measure(column: Column, given: Mapping[str, Any], source: Table) -> None:
    where = f"{column.name}: measure"
    (figure,) = {*given} & {*FIGURES}
    of = str(given[figure])
    if figure == "count" and of == ROWS:
        if any(c.name == ROWS for c in source.columns):
            raise ContractError(
                f"{where}: {source.id} has a column {ROWS}, so {{count: {ROWS}}} says two things. "
                "Rename that column in the model before"
            )
    else:
        _check_figure(where, figure, source.column(of))
    if figure == "quantile":
        at = given["at"]
        if name := named(at):
            as_type(name, "DOUBLE", source.project.config.settings)
        elif not (type(at) is float and 0 < at < 1):
            raise ContractError(f"{where}: at is a number between 0 and 1, such as 0.9")
    if "by" in given:
        _check_by(where, given["by"], source)
    _check_where(where, given, source)


def _check_where(where: str, given: Mapping[str, Any], source: Table) -> None:
    for how, rule in rules(given):
        # joins.py knows one of a join.
        if "." not in rule and source.column(rule).kind != "BOOLEAN" and how != HAS:
            raise ContractError(
                f"{where}: where names columns that are true or false, and {source.id}.{rule} is "
                f"a {source.column(rule).kind}. Say the rule once, as a BOOLEAN column of "
                f"{source.id}, `has {rule}` for the rows where it is not empty, or "
                f"{{{rule}: <value>}} for those that hold one value"
            )
    for name, held in equals(given).items():
        if "." not in name:
            known = source.project.config.settings
            check_equal(f"{where}: where", source.column(name), held, known)


def check_equal(where: str, of: Column, held: Any, settings: Settings) -> None:
    """Refuse a value that no row of the column can hold, or that a list of names says."""
    if of.kind == "BOOLEAN":
        raise ContractError(
            f"{where}: {of.name} is true or false, so its name says it: [{of.name}] or "
            f"[not {of.name}]"
        )
    fixed(held, of.kind, f"{where}: {of.name}", settings)
    if name := named(held):
        if (kept := settings.get(name)) and kept.may_be_empty:
            raise ContractError(
                f"{where}: ${name} may be empty by covenant.yaml, and then no row has that "
                f"{of.name}. Name a setting that always has a value"
            )
    elif of.enum:
        check_values(where, of, {held: None}, closed=False)


def _check_figure(where: str, figure: str, of: Column) -> None:
    asked = {"any": "BOOLEAN", "every": "BOOLEAN"}
    if figure in asked and of.kind != asked[figure]:
        raise ContractError(f"{where}: {figure} is of a BOOLEAN column, and {of.name} is {of.kind}")
    if figure in ("sum", "average", "median", "quantile") and not is_number(of.kind):
        raise ContractError(f"{where}: {figure} is of a number, and {of.name} is {of.kind}")


def _check_by(where: str, by: Any, source: Table) -> None:
    if not _names(by):
        raise ContractError(f"{where}: by lists the columns that say which row comes last")
    if empty := [name for name in by if not source.column(name).never_empty]:
        raise ContractError(
            f"{where}: {', '.join(empty)} may be empty in {source.id}, and then nothing says "
            "whether that row is the last. Order by a column that is required there"
        )


def _check_neighbour(column: Column, word: str, source: Table) -> None:
    given = column.custom(word)
    where = f"{column.name}: {word}"
    named = [*given.get("per", []), *given["by"]]
    for name in (given["column"], *named):
        source.column(name)
    if len(set(named)) != len(named):
        raise ContractError(f"{where}: per and by name a column twice")
    decides(where, "by", named, source)


def _check_carry(column: Column, source: Table) -> None:
    given = column.custom("carry")
    where, named = f"{column.name}: carry", [*given.get("per", []), *given["by"]]
    of = source.column(given["column"])
    for name in named:
        source.column(name)
    if column.kind != of.kind:
        raise ContractError(f"{where} gives a {of.kind}, not a {column.kind}")
    decides(where, "by", named, source)


def _check_span(column: Column, source: Table) -> None:
    given = column.custom("span")
    where, per = f"{column.name}: span", given.get("per", [])
    level, at = source.column(given["level"]), source.column(given["position"])
    if not all(is_number(c.kind) for c in (level, at)) or column.kind != at.kind:
        raise ContractError(
            f"{where}: level and position are whole numbers, and it gives the type of position"
        )
    decides(where, "per", [*(source.column(name).name for name in per), at.name], source)


def decides(where: str, into: str, named: Collection[str], source: Table) -> None:
    """Refuse an order in which two rows can tie."""
    if not source.key:
        raise ContractError(
            f"{where}: {source.id} has no primary key, so nothing says that two rows never tie. "
            "Declare its key"
        )
    if missing := [c.name for c in source.key if c.name not in named]:
        raise ContractError(
            f"{where}: two rows of {source.id} can tie, and either could be taken. Add "
            f"{', '.join(missing)} to {into}, which completes its primary key"
        )
    one_row_per_key(source)


def mapped_of(column: Column, source: Table, table: Table | None) -> tuple[Column, str]:
    """The column whose values `mapped` replaces, and its SQL: the source's, or else one that this
    table works out above it, as an `expression` reads them."""
    name = column.source_field
    if table is None or name.lower() in {c.name.lower() for c in source.columns}:
        of = source.column(name)
        return of, src(of.name)
    listed = [c.name for c in table.columns]
    if name not in listed or name == column.name:
        raise ContractError(
            f"{column.name}: mapped takes the values of {name}, and neither {source.id} nor this "
            "table has another column of that name. Name it in sourceField"
        )
    if listed.index(name) > listed.index(column.name):
        raise ContractError(
            f"{column.name}: mapped reads {name}, which this table works out further down. Put "
            f"{name} above {column.name}"
        )
    return table.column(name), quote(name)


def _mapped(column: Column, source: Table, table: Table | None) -> str:
    given = column.custom("mapped")
    where = f"{column.name}: mapped"
    pairs = given.get("map") if _shape(given, {"map"}, {"otherwise"}) else None
    if not isinstance(pairs, dict) or not pairs:
        raise ContractError(
            f"{where} is {{map: {{<value>: <value or null>, ...}}}}, with otherwise: <value or "
            "null> where other values may come"
        )
    (of, of_sql), known = mapped_of(column, source, table), source.project.config.settings
    asked = [(fixed(k, of.kind, where, known), _target(column, v, known)) for k, v in pairs.items()]
    if of.enum:
        check_values(where, of, pairs, closed="otherwise" not in given)
    if "otherwise" in given:
        # A `case` without `else` gives null.
        empty = given["otherwise"] is None
        rest = "" if empty else f" else {_target(column, given['otherwise'], known)}"
    else:
        unknown = literal(f"{column.name}: a value of {of.name} is not in mapped")
        rest = f" else error({unknown})"
    cases = " ".join(f"when {of_sql} = {theirs} then {own}" for theirs, own in asked)
    return f"case when {of_sql} is null then null {cases}{rest} end"


def _target(column: Column, given: Any, known: Settings) -> str:
    if given is None:
        if column.never_empty and column.custom("default") is None:
            raise ContractError(
                f"{column.name}: mapped makes a value null, and the column is required. Give it a "
                "value there, or a default, or take required out"
            )
        return "null"
    if column.enum and given not in [e.value for e in column.enum]:
        raise ContractError(f"{column.name}: mapped gives {given!r}, which its enum does not list")
    return fixed(given, column.kind, f"{column.name}: mapped", known)


def check_values(where: str, of: Column, pairs: Mapping[Any, Any], closed: bool) -> None:
    listed = [e.value for e in of.enum]
    if never := [k for k in pairs if k not in listed]:
        raise ContractError(f"{where}: {never[0]!r} is no value of {of.name}, by its enum")
    if closed and (left := [v for v in listed if v not in pairs]):
        raise ContractError(
            f"{where}: {of.name} may be {left[0]!r}, by its enum, and nothing says what that "
            "becomes. Add it, or otherwise"
        )


def rounding(made: str, places: int) -> str:
    """A value with so many decimals, half away from zero, as macros/round.sql does it. A DOUBLE
    is written out first, and so is the number that it stands for."""
    return f"round(CAST(CAST({made} AS VARCHAR) AS DECIMAL({DIGITS}, {places + 6})), {places})"


def with_default(
    column: Column, made: str, source: Table, taken: Callable[[str, str | None], str]
) -> str:
    """What the column holds, of its own type, or else what `default` names, with the decimals that
    `rounded` gives. `taken` gives a column of a model that is joined."""
    held = made
    if column.custom("default") is not None:
        held = _or_default(column, made, source, taken)
    if (places := column.custom("rounded")) is not None:
        held = rounding(held, places)
    elif held is not made:
        return held  # each part has the type
    return f"CAST({held} AS {column.type})"


def _or_default(
    column: Column, made: str, source: Table, taken: Callable[[str, str | None], str]
) -> str:
    given = column.custom("default")
    typed = f"CAST({made} AS {column.type})"
    where = f"{column.name}: default"
    parts = given if isinstance(given, list) and given else [given]
    found = []
    for at, part in enumerate(parts, 1):
        if not isinstance(part, dict):
            if at < len(parts):
                raise ContractError(f"{where}: a fixed value stands last, for none is behind it")
            found.append(fixed(part, column.kind, where, source.project.config.settings))
        elif _shape(part, {"column"}) and isinstance(part["column"], str):
            found.append(f"CAST({src(source.column(part['column']).name)} AS {column.type})")
        elif _shape(part, {"from"}, {"via"}):
            found.append(f"CAST({taken(str(part['from']), part.get('via'))} AS {column.type})")
        else:
            raise ContractError(
                f"{where} is a fixed value, {{column: <the source's column>}}, {{from: "
                "<model.column>}, or a list of these"
            )
    return f"coalesce({', '.join([typed, *found])})"


# ---------------------------------------------------------------- what a row is


@dataclass(frozen=True)
class Row:
    """What a key is taken from: a row of the source, and the element of its list that `elements`
    gives with it."""

    source: Table
    table: Table | None = None
    elements: Mapping[str, str] = field(default_factory=dict)  # the SQL, by this table's column

    def element(self, name: str) -> Column | None:
        """The column of this table that holds the element or its place, if that is the name."""
        if self.table is None or name not in self.elements:
            return None
        if name.lower() in {c.name.lower() for c in self.source.columns}:
            raise ContractError(
                f"{name} is a column of {self.source.id} and what elements gives here, so it is "
                "open which one is meant; give the column of this table another name"
            )
        return self.table.column(name)

    def value(self, name: str) -> tuple[str, str, str]:
        """The type of the column of that name, its SQL, and what a message calls it."""
        if self.table and (element := self.element(name)):
            return element.kind, self.elements[name], f"{self.table.id}.{name}"
        return self.source.column(name).kind, src(name), f"{self.source.id}.{name}"


def matches(given: Any, row: Row, model: Model, at: int, more: Collection[str] = ()) -> str:
    """That a row of another model has the same values."""
    if (
        not _shape(given, {"model", "on", *more}, {"where"})
        or not isinstance(given["on"], dict)
        or not given["on"]
    ):
        said = "".join(f", {name}: keep or drop" for name in more)
        raise ContractError(
            f"matching is {{model: <model>, on: {{<its column>: <own column>}}{said}}}, with "
            "where: [names of its true or false columns] if only some of its rows count"
        )
    other, alias = model(str(given["model"])), f"m{at}"
    asked = []
    ours = {c.name for c in row.source.columns} | {*row.elements}
    check_way_round("matching", given["on"], ours, other)
    for theirs, own in given["on"].items():
        (kind, value, where), right = row.value(str(own)), other.column(str(theirs))
        if kind != right.kind:
            raise ContractError(
                f"matching compares {where}, a {kind}, with {other.id}.{theirs}, a "
                f"{right.kind}; give both one type"
            )
        same = "is not distinct from" if right.may_be_empty else "="
        asked.append(f"{alias}.{quote(right.name)} {same} {value}")
    asked += that_count(given, other, f"{alias}.")
    named = f"{{{{ ref('{other.model_name}') }}}} AS {alias}"
    return f"exists (select 1 from {named} where {' and '.join(asked)})"


def check_way_round(word: str, on: Mapping[str, Any], ours: set[str], other: Table) -> None:
    """`on` has the other table's column on the left, as in `joins`."""
    theirs = {c.name for c in other.columns}
    if turned := [n for n, own in on.items() if n not in theirs and own in theirs and n in ours]:
        raise ContractError(
            f"{word}: on has the column of {other.id} on the left: write "
            f"{on[turned[0]]}: {turned[0]}"
        )


def that_count(given: Mapping[str, Any], other: Table, of: str = "") -> list[str]:
    """What the `where` of a matching asks of the other model's rows."""
    where = given.get("where")
    if where is None:
        return []
    if not isinstance(where, str) and not _names(where):
        raise ContractError("matching: where lists columns: [is_ok, not is_partial, has price]")
    asked = [(how, other.column(name)) for how, name in rules(given)]
    if odd := [column for how, column in asked if column.kind != "BOOLEAN" and how != HAS]:
        raise ContractError(
            f"matching: where names columns that are true or false, and {other.id}.{odd[0].name} "
            f"is a {odd[0].kind}. Say the rule once, as a BOOLEAN column of {other.id}"
        )
    return [_asked(how, of + quote(column.name)) for how, column in asked]


def conditions(
    kept: Any, matching: Any, row: Row, model: Model, more: Iterable[str] = ()
) -> list[str]:
    """Each condition that a row of the source has to meet, by a `filter` and a `matching`."""
    others = [*_matching(matching, row, model), *more]
    if not kept:
        return others
    return [f"({kept})", *others] if others else [str(kept)]


def _matching(given: Any, row: Row, model: Model) -> list[str]:
    if given is None:
        return []
    if not isinstance(given, list) or not given:
        raise ContractError("matching lists what rows are held to: [{model, on, rows}]")
    found = []
    for at, one in enumerate(given, 1):
        there = matches(one, row, model, at, more=["rows"])
        if one["rows"] not in ("keep", "drop"):
            raise ContractError("matching: rows is keep, for those that match, or drop")
        found.append(there if one["rows"] == "keep" else f"not {there}")
    return found


ELEMENT, PLACE = "__element", "__place"


# What `read` may bring with it, and the names under which a node of a text is taken.
TOLERATE = "tolerateUnreadable"
_READ_WITH = ("pattern", "group", "line", "lastLine", "at", "key", "path", "type", TOLERATE)
KEY, PATH, TYPE_OF = "__key", "__path", "__type"
LINE, LAST_LINE = "__line", "__last_line"
_STEP = re.compile(r"(?:(?P<name>[^.'\"\\\[\]*]+)|(?P<all>\*))?(?P<items>\[\*\])?")
_STEP_NAME = re.compile(r"[^.'\"\\\[\]*]+")


def elements(table: Table, source: Table) -> tuple[list[str], dict[str, str]]:
    """The join that gives a row for each element, and the columns that it gives."""
    given = table.custom("elements")
    if given is None:
        return [], {}
    shaped = _shape(given, {"of"}, {"element", "position", "read", *_READ_WITH})
    if not shaped or not given.keys() & {"element", "position"}:
        raise ContractError(
            "elements is {of: <a list column of the source>}, with element: <a column of this "
            "table>, position: <a column of this table>, its place from 1, or both. "
            "Of a text, read: lines, matches, json or yaml"
        )
    _check_read_with(table, source, given)
    of = source.column(str(given["of"]))
    made: dict[str, str] = {}
    if given.get("read") in ("json", "yaml") and given.get("at") == "**":
        return _nodes(table, source, of, given)
    items, listed = _items(table, source, of, given)
    if "element" not in given and not listed.endswith("[]"):
        raise ContractError(f"elements: {source.id}.{of.name} is {of.kind}, which is no list")
    _element_and_position(table, source, of, listed, given, made)
    of_item = [
        f"select unnest({items}) AS {ELEMENT}",
        f"generate_subscripts({items}, 1) AS {PLACE}",
    ]
    if "key" in given:
        made[_named_by(table, given, "key", made)] = f"item.{KEY}"
        of_item.append(f"unnest({_keys(of, given)}) AS {KEY}")
    for word, name in (("line", LINE), ("lastLine", LAST_LINE)):
        if word in given:
            column = table.column(str(given[word]))
            if not is_number(column.kind) or column.name in made:
                raise ContractError(f"elements: {word} is a column of its own, of whole numbers")
            made[column.name] = f"item.{name}"
            of_item.append(f"unnest({_lines(table, of, given, word)}) AS {name}")
    _check_filled(table, made)
    # No WITH ORDINALITY: dbt takes that WITH for the model's own, and puts what a unit test or an
    # ephemeral model brings behind it. This is also the faster of the two.
    return [f"cross join ({', '.join(of_item)}) AS item"], made


def _element_and_position(
    table: Table,
    source: Table,
    of: Column,
    listed: str,
    given: Mapping[str, Any],
    made: dict[str, str],
) -> None:
    """The columns that `element` and `position` name, of a list of the type `listed`."""
    if "element" in given:
        element = table.column(str(given["element"]))
        _check_element(of, listed, element, source)
        made[element.name] = f"item.{ELEMENT}"
    if "position" in given:
        position = table.column(str(given["position"]))
        if not is_number(position.kind) or position.name in made:
            raise ContractError("elements: position is a column of its own, of whole numbers")
        made[position.name] = f"item.{PLACE}"


def _check_read_with(table: Table, source: Table, given: Mapping[str, Any]) -> None:
    """The words that go with one way of reading and no other."""
    read = given.get("read")
    if read != "matches" and given.keys() & {"pattern", "group", "line", "lastLine"}:
        raise ContractError("elements: pattern, group, line and lastLine go with read: matches")
    if read == "yaml" and table.is_ephemeral:
        # dbt would write the call of covenant's function into each view that reads it.
        raise ContractError(
            f"{table.id}: read: yaml calls a function that only covenant has, and a view over a "
            "model that is never stored would carry the call. Put it in a layer that is stored"
        )
    if read in ("json", "yaml"):
        texts_kept(table, source)
    elif given.keys() & {"at", "key", "path", "type", TOLERATE}:
        raise ContractError(
            f"elements: at, key, path, type and {TOLERATE} go with read: json or yaml"
        )


def texts_kept(table: Table, source: Table) -> str:
    """Which rows of the source have their text read by `read: json` or `yaml`: the `filter`, or
    empty for all. The check of unreadable texts counts over the same rows as the model reads, so
    nothing else of the table may leave a row of the source out."""
    joins = [table.custom("asofJoin"), *(table.custom("joins") or {}).values()]
    dropped = any(one and one.get("unmatched") == "drop" for one in joins)
    words_of = [word for word in ("matching", "keep", "latest") if table.custom(word) is not None]
    if words_of or dropped:
        said = words_of[0] if words_of else "unmatched: drop"
        raise ContractError(
            f"{table.id}: {said} leaves out texts that the check of read: json or yaml would "
            "still count. Do that in the model before"
        )
    if not (kept := str(table.custom("filter") or "")):
        return ""
    refused = ContractError(
        f"{table.id}: the filter of a table that reads json or yaml says which texts are read: it "
        f"names columns of {source.id} and no setting. Filter the items in the model after"
    )
    rules = table.project.rules
    written = rules.expanded(kept)
    if rules.asked_of_dbt(written) != written:
        raise refused
    # Parsed, and nothing more: guard() has not judged this SQL yet, so none of it may run here.
    tree = parsed(f"select {written}")
    own = {c.name.lower() for c in source.columns} | {"current_date"}
    if "error" in tree or not _names_only(tree["select_list"], own):
        raise refused
    return written


def _names_only(tree: Any, own: set[str]) -> bool:
    """Whether a parsed condition names nothing but `own`, as they are or of `src`, and holds no
    query of its own."""
    if isinstance(tree, list):
        return all(_names_only(part, own) for part in tree)
    if not isinstance(tree, dict):
        return True
    if tree.get("class") == "SUBQUERY":
        return False
    if tree.get("class") == "COLUMN_REF":
        named = [part.lower() for part in tree["column_names"]]
        return named[1 if named[0] == "src" and len(named) > 1 else 0] in own
    # `a -> 'b'` parses as a lambda too, and DuckDB reads it as a JSON field: only the word
    # `lambda` names something of its own.
    if tree.get("class") == "LAMBDA" and tree.get("syntax_type") == "LAMBDA_KEYWORD":
        held = tree["lhs"].get("column_names") or [
            name for child in tree["lhs"].get("children", []) for name in child["column_names"]
        ]
        own = own | {name.lower() for name in held}
    return all(_names_only(part, own) for part in tree.values())


def _lines(table: Table, of: Column, given: Mapping[str, Any], word: str) -> str:
    """For each match, the number of the line on which it starts (`line`) or ends (`lastLine`):
    one more than the line ends before that place."""
    found, _ = pattern(table, str(given["pattern"]))
    if duckdb.execute(
        "SELECT regexp_matches('', ?)", [table.project.config.patterns[str(given["pattern"])]]
    ).fetchone() == (True,):
        raise ContractError(
            f"elements: {word}: pattern {given['pattern']} matches an empty text, which no place "
            "can be told of"
        )
    # The text cut at the matches: before the i-th lie the first i pieces and i - 1 matches.
    pieces = f"string_split_regex({src(of.name)}, {found})"
    matches = f"regexp_extract_all({src(of.name)}, {found})"
    breaks = "len(x) - len(replace(x, chr(10), ''))"

    def ends(part: str) -> str:
        return f"coalesce(list_sum(list_transform({part}, lambda x: {breaks})), 0)"

    number = f"1 + {ends(f'{pieces}[1:i]')} + {ends(f'{matches}[1:i - 1]')}"
    if word == "lastLine":
        number += f" + {ends(f'[{matches}[i]]')}"
    return f"list_transform(generate_series(1, len({matches})), lambda i: {number})"


def _check_filled(table: Table, made: Mapping[str, str]) -> None:
    if said := [name for name in made if table.column(name).says]:
        raise ContractError(f"elements fills {said[0]}, so no other property says what it holds")


def _named_by(table: Table, given: Mapping[str, Any], word: str, made: Collection[str]) -> str:
    """The column of text that `key`, `path` or `type` names."""
    column = table.column(str(given[word]))
    if column.kind != "VARCHAR" or column.name in made:
        raise ContractError(f"elements: {word} is a column of its own, of text (VARCHAR)")
    return column.name


def document(of: str, read: str) -> str:
    """The JSON that a text holds, in SQL: empty where it cannot be read."""
    if read == "yaml":
        return f"{YAML_JSON}({of})"
    return f"CASE WHEN json_valid({of}) THEN {of} END"


def _path(at: str) -> str:
    """`at` as DuckDB's path: names with dots between them, each a list's items with [*] or, as `*`,
    every value of a mapping."""
    steps = []
    for place, step in enumerate(str(at).split(".")):
        found = _STEP.fullmatch(step)
        if not found or not (found["name"] or found["all"] or (place == 0 and found["items"])):
            break
        steps.append(
            (f'."{found["name"]}"' if found["name"] else ".*" if found["all"] else "")
            + (found["items"] or "")
        )
    else:
        if steps[-1].endswith(("[*]", ".*")):
            return "$" + "".join(steps)
    raise ContractError(
        f"elements: at ends in [*] or .*, such as repos[*].hooks[*] or jobs.*, or is **: not {at}"
    )


def _keys(of: Column, given: Mapping[str, Any]) -> str:
    """The keys of the mapping whose values `at` gives, in their order."""
    path = _path(given["at"])
    if not path.endswith(".*") or "*" in path[:-2]:
        raise ContractError("elements: key goes with at: ** or names that end in one .*")
    return f"json_keys({document(src(of.name), given['read'])}, {literal(path[:-2])})"


def _nodes(
    table: Table, source: Table, of: Column, given: Mapping[str, Any]
) -> tuple[list[str], dict[str, str]]:
    """A row for each key and item of the whole text, in its order."""
    _check_text(source, of)
    made: dict[str, str] = {}
    _element_and_position(table, source, of, "VARCHAR[]", given, made)
    for word, name in (("path", PATH), ("key", KEY), ("type", TYPE_OF)):
        if word in given:
            made[_named_by(table, given, word, made)] = f"item.{name}"
    _check_filled(table, made)
    taken = (
        f"select CAST(node.value AS VARCHAR) AS {ELEMENT}, "
        f"row_number() OVER (ORDER BY node.id) AS {PLACE}, "
        f"node.fullkey AS {PATH}, node.key AS {KEY}, node.type AS {TYPE_OF} "
        f"from json_tree({document(src(of.name), given['read'])}) as node "
        "where node.parent is not null"
    )
    return [f"cross join ({taken}) AS item"], made


def _check_text(source: Table, of: Column) -> None:
    if of.kind != "VARCHAR":
        raise ContractError(
            f"elements: {source.id}.{of.name} is {of.kind}, and read takes a text (VARCHAR)"
        )


def _items(table: Table, source: Table, of: Column, given: Mapping[str, Any]) -> tuple[str, str]:
    """The list that is spread, in SQL, and its type: the column itself, or what `read` makes of a
    text."""
    read = given.get("read")
    if read is None:
        return src(of.name), of.kind
    if read not in ("lines", "matches", "json", "yaml"):
        raise ContractError("elements: read is lines, matches, json or yaml")
    _check_text(source, of)
    if read in ("json", "yaml"):
        if "at" not in given:
            raise ContractError(f"elements: read: {read} takes at: <where the items are>, or **")
        if given.keys() & {"path", "type"}:
            raise ContractError("elements: path and type go with at: **")
        taken = f"json_extract({document(src(of.name), read)}, {literal(_path(given['at']))})"
        return f"CAST({taken} AS VARCHAR[])", "VARCHAR[]"
    if read == "lines":
        return f"string_split({src(of.name)}, chr(10))", "VARCHAR[]"
    if "pattern" not in given:
        raise ContractError("elements: read: matches takes pattern: <a name of patterns>")
    found, group = pattern(table, str(given["pattern"]), given.get("group", 0))
    part = f", {group}" if group else ""
    return f"regexp_extract_all({src(of.name)}, {found}{part})", "VARCHAR[]"


# In RE2 a group opens with ( or (?P< or (?<name>, outside a class and not after a backslash.
_NOT_A_GROUP = re.compile(r"\\.|\[\^?\]?(?:\\.|\[:\w+:\]|[^\]\\])*\]")
_GROUP = re.compile(r"\((?!\?)|\(\?P?<")


def pattern(table: Table, name: str, group: Any = 0) -> tuple[str, int]:
    """The SQL text of a pattern that covenant.yaml names, once DuckDB has taken it, and the number
    of the group that is asked of it: 0 is the whole match."""
    text = table.project.config.patterns.get(name)
    if text is None:
        raise ContractError(f"covenant.yaml declares no pattern {name} under patterns")
    if any(opens in text for opens in ("{{", "{%", "{#")):
        raise ContractError(f"pattern {name}: dbt would read {{{{, {{% or {{# as its own")
    if not isinstance(group, int) or isinstance(group, bool) or group < 0:
        raise ContractError(f"pattern {name}: group is a whole number from 0")
    try:
        duckdb.execute("SELECT regexp_extract('', ?, ?)", [text, group]).fetchone()
    except duckdb.Error as error:
        raise ContractError(f"pattern {name}: DuckDB cannot take it: {error}") from error
    if group > len(_GROUP.findall(_NOT_A_GROUP.sub("", text))):
        raise ContractError(f"pattern {name} has no group {group}")
    return literal(text), group


def _check_element(of: Column, listed: str, element: Column, source: Table) -> None:
    if listed != f"{element.kind}[]":
        raise ContractError(
            f"elements: {element.name} is {element.kind}, and an element of {source.id}.{of.name}, "
            f"which is {of.kind}, is not"
        )


def joined(table: Table, reference: str) -> str:
    """The model that a `from` names, by itself or by a join of the table (joins.py)."""
    name = reference.partition(".")[0]
    one = table.reached.get(name)
    return str(one["model"]) if one else name


def reads_elsewhere(column: Column) -> list[str]:
    """What a column reads beside the source, by the words that name a model or a join."""
    given = column.custom("default")
    parts = [column.custom("matching"), *(given if isinstance(given, list) else [given])]
    said = [part for part in parts if isinstance(part, dict)]
    named = [part.get("model") or str(part.get("from") or "").partition(".")[0] for part in said]
    return [str(name) for name in named if name]


def _named(given: Any) -> dict[str, Any]:
    return given if isinstance(given, dict) else {}


def models(table: Table) -> Iterable[str]:
    """The models that these words name, beside the source."""
    listed = table.custom("matching")
    for one in listed if isinstance(listed, list) else []:
        if isinstance(one, dict) and "model" in one:
            yield str(one["model"])
    yield from (str(one["model"]) for one in _named(table.custom("pairs")).values())
    yield from (joined(table, name) for name in read_of_joins(table))
    for column in table.columns:
        yield from (joined(table, name) for name in reads_elsewhere(column))
        if taken := column.custom("from"):
            yield joined(table, str(taken))
