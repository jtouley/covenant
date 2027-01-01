"""The limits that decide what is served or taken: covenant's defaults (limits.yaml), and the
values that a project publishes for those it opened.

A value comes from a revision, a file that the project keeps wherever it likes and hands to
`covenant build --limits`. A revision is taken whole or not at all. Which values a build used, and
whose, is written into builds/serving_log.jsonl and builds/runs.jsonl, and that record is also how
the next build knows the last published values: where the file is missing or refused they stay. A
default never replaces them.
"""

import copy
import datetime as dt
import hashlib
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError, model_validator

from covenant import limit_cases
from covenant.column_types import holds_every
from covenant.files import read_records
from covenant.project import (
    Config,
    Opened,
    Project,
    Setting,
    Strict,
    _said,
    read_yaml,
)

SHIPPED = Path(__file__).with_name("limits.yaml")
# covenant's limits that a project can open, each by where it stands in covenant.yaml.
OPENABLE = (
    "build.shrink_limit",
    "build.fill_limit",
    "build.fewest_missing",
    "build.time_limit_s",
    "ingest.row_drop_refuse_fraction",
    "ingest.crawl.time_limit_s",
    "ingest.crawl.resume_within_s",
)


def _no_key_twice(given: Iterable[str]) -> None:
    keys = list(given)
    if twice := sorted({key for key in keys if keys.count(key) > 1}):
        raise ValueError(f"{', '.join(twice)} is given twice")


class Limit(Strict):
    key: str
    # None: there is no limit until a repository sets one.
    value: float | None
    unit: str
    from_: float = Field(alias="from")
    to: float
    # What the value rests on, or "not measured".
    evidence: str = Field(min_length=3)

    @model_validator(mode="after")
    def within(self) -> "Limit":
        if self.value is not None and not self.from_ <= self.value <= self.to:
            raise ValueError(f"{self.key}: {self.value} is outside {self.from_} to {self.to}")
        return self


class Defaults(Strict):
    schema_: Literal[1] = Field(alias="schema")
    limits: list[Limit]

    @model_validator(mode="after")
    def each_once(self) -> "Defaults":
        _no_key_twice(one.key for one in self.limits)
        return self


def read_defaults(path: Path) -> dict[str, Limit]:
    try:
        held = Defaults.model_validate(read_yaml(path))
    except ValidationError as exc:
        raise ValueError(f"{path.name}: {_said(exc)}") from None
    return {one.key: one for one in held.limits}


def default(key: str) -> float | None:
    return read_defaults(SHIPPED)[key].value


def check_opened(config: Config) -> None:
    """What `limits:` of covenant.yaml may open, and how wide."""
    for key, one in config.limits.items():
        if one.from_ > one.to:
            raise ValueError(f"limits: {key}: from {one.from_:g} is over to {one.to:g}")
        if "." in key:
            _check_covenants(key, one, config)
        elif one.default is not None and not one.from_ <= one.default <= one.to:
            raise ValueError(f"limits: {key}: the default {one.default:g} is outside its range")
        elif key in config.settings:
            _check_setting(key, one, config.settings[key])


def _whole(setting: Setting) -> bool:
    return holds_every(setting.type, "BIGINT")


def _check_setting(key: str, one: Opened, setting: Setting) -> None:
    """A setting that is opened: its value is what dbt gets, so it has to be a number."""
    if not holds_every(setting.type, "DOUBLE") and not _whole(setting):
        raise ValueError(f"limits: {key}: the setting is a {setting.type}, which holds no number")
    if "." in (setting.var or key):
        raise ValueError(f"limits: {key}: an opened setting has a dbt variable of its own")
    if one.default is None:
        raise ValueError(f"limits: {key} is a setting, so it needs a default:")
    if _whole(setting) and not one.default.is_integer():
        raise ValueError(f"limits: {key}: the setting takes a whole number")


def _number(config: Config, key: str, value: float) -> int | float:
    return int(value) if key in config.settings and _whole(config.settings[key]) else value


def given_to_dbt(project: Project, already: Mapping[str, Any]) -> dict[str, int | float]:
    """The dbt variables of the opened settings, which a build is given. `already` are the
    variables that the project or the build itself gives: a setting has one value only."""
    if project.used_limits is None:
        return {}
    found = {}
    for key, value in project.used_limits.values.items():
        if key not in project.config.settings or value is None:
            continue
        var = project.config.settings[key].var or key
        if var in already:
            raise ValueError(
                f"{key}: its value is published (limits:), so take {var} out of the dbt variables"
            )
        found[var] = _number(project.config, key, value)
    return found


def _set(config: Config, key: str) -> tuple[float | None, bool]:
    """covenant's limit as covenant.yaml has it, and whether the file says it."""
    *path, name = key.split(".")
    held: Any = config
    for part in path:
        held = getattr(held, part)
    return getattr(held, name), name in held.model_fields_set


def _with(held: Any, path: list[str], value: float | None) -> Any:
    """A copy of a part of the config with the value at `path` in it."""
    head, *rest = path
    new = _with(getattr(held, head), rest, value) if rest else value
    return held.model_copy(update={head: new})


def _check_covenants(key: str, one: Opened, config: Config) -> None:
    if key not in OPENABLE:
        raise ValueError(f"limits: {key} can't be opened; {', '.join(OPENABLE)} can")
    widest = read_defaults(SHIPPED)[key]
    share = widest.unit == "share"
    inside = widest.from_ <= one.from_ and one.to <= widest.to
    if one.unit != widest.unit or not inside or (share and not 0 < one.from_ <= one.to < 1):
        raise ValueError(
            f"limits: {key} is a {widest.unit} between {widest.from_:g} and {widest.to:g}"
            + (", neither end included" if share else "")
        )
    if one.default is not None:
        raise ValueError(f"limits: {key} has its default in {key.replace('.', ': ')} above")
    value, _ = _set(config, key)
    if value is not None and not one.from_ <= value <= one.to:
        raise ValueError(f"limits: {key} is {value:g}, outside {one.from_:g} to {one.to:g}")


class Entry(Strict):
    """One limit in a revision: a value with its unit and what it rests on, or the default."""

    key: str
    value: float | None = None
    unit: str | None = None
    evidence: str | None = Field(default=None, min_length=3)
    default: bool = False

    @model_validator(mode="after")
    def one_of_two(self) -> "Entry":
        said = (self.value, self.unit, self.evidence)
        if any(x is not None for x in said) if self.default else None in said:
            raise ValueError(f"{self.key}: give value, unit and evidence, or default: true alone")
        return self


class Revision(Strict):
    schema_: Literal[1] = Field(alias="schema")
    number: int = Field(ge=1)
    by: str = Field(min_length=1)
    at: dt.datetime
    reason: str = Field(min_length=3)
    limits: list[Entry]

    @model_validator(mode="after")
    def each_once(self) -> "Revision":
        _no_key_twice(one.key for one in self.limits)
        return self


@dataclass(frozen=True)
class Used:
    """Each limit's value, whose it is (`default`, `covenant.yaml` or `revision`), and the revision
    that the published ones are of."""

    values: Mapping[str, float | None]
    origin: Mapping[str, str]
    revision: Mapping[str, Any] | None = None
    # The cases that judged the values, by limit and name.
    cases: tuple[str, ...] = ()

    def record(self) -> dict[str, Any]:
        found = {"values": dict(self.values), "from": dict(self.origin)}
        found |= {"cases": list(self.cases)} if self.cases else {}
        return found | ({"revision": dict(self.revision)} if self.revision else {})

    def told(self) -> str:
        def one(key: str) -> str:
            value = self.values[key]
            held = "none" if value is None else f"{value:g}"
            whose = self.origin[key]
            if whose == "revision" and self.revision:
                whose = f"revision {self.revision['number']} by {self.revision['by']}"
            return f"{key} {held} ({whose})"

        return "Limits: " + ", ".join(map(one, self.values))


def declared(project: Project) -> Used:
    """The values while nothing is published."""
    values: dict[str, float | None] = {}
    origin = {}
    for key in OPENABLE:
        values[key], said = _set(project.config, key)
        origin[key] = "covenant.yaml" if said else "default"
    for key, one in project.config.limits.items():
        if "." not in key:
            values[key], origin[key] = one.default, "default"
    return Used(values, origin)


def published(builds: Path, loads: Iterable[Mapping[str, Any]] = ()) -> Mapping[str, Any] | None:
    """The record of the newest revision that any build of this lake was judged by, or that took
    one of `loads`."""
    from covenant.build import release

    lines = [*read_records(builds / release.RUNS), *release.serving_log(builds)]
    records = [*(line.get("limits", {}) for line in lines), *loads]
    found = [record for record in records if "revision" in record]
    return max(found, key=lambda one: one["revision"]["number"], default=None)


def _outside(opened: Mapping[str, Opened], key: str, value: float | None) -> str:
    one = opened[key]
    if value is None or one.from_ <= value <= one.to:
        return ""
    return f"{key}: {value:g} is outside {one.from_:g} to {one.to:g}, which covenant.yaml allows"


def recorded(project: Project, record: Mapping[str, Any]) -> Used:
    """The published values of a record, over what the project declares now."""
    base, opened = declared(project), project.config.limits
    kept = [k for k, whose in record["from"].items() if whose == "revision" and k in opened]
    for key in kept:
        if why := _outside(opened, key, record["values"][key]):
            raise ValueError(f"revision {record['revision']['number']}: {why}. Publish another")
    return Used(
        {**base.values, **{k: record["values"][k] for k in kept}},
        {**base.origin, **dict.fromkeys(kept, "revision")},
        record.get("revision"),
    )


def read_revision(project: Project, path: Path, last: Mapping[str, Any] | None) -> Used:
    """A revision that may be used after `last`, the record of the one in use; else why not."""
    try:
        held = Revision.model_validate(read_yaml(path))
        sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    except ValidationError as exc:
        raise ValueError(f"{path.name}: {_said(exc)}") from None
    except OSError as exc:
        raise ValueError(f"{path.name} can't be read: {exc.strerror}") from None
    _follows(held, sha256, last, project.config.limits)
    for one in held.limits:
        _fits_setting(path.name, one, project.config)
    opened, base = project.config.limits, declared(project)
    values, origin = dict(base.values), dict(base.origin)
    for one in held.limits:
        _fits(path.name, one, opened)
        if not one.default:
            values[one.key], origin[one.key] = one.value, "revision"
    about = {"number": held.number, "sha256": sha256, "by": held.by}
    about |= {"at": held.at.isoformat(), "reason": held.reason}
    used = judged(project, Used(values, origin, about))
    published_now = [one.key for one in held.limits if not one.default]
    if bare := limit_cases.lacking(published_now, limit_cases.load(project)):
        raise ValueError(
            f"{path.name}: {', '.join(bare)} lacks a case that must pass and one that must be "
            f"held, in {limit_cases.FILE}"
        )
    return used


def judged(project: Project, used: Used) -> Used:
    """The values, once every case of the project agrees with them."""
    cases = limit_cases.load(project)
    if found := limit_cases.wrong(project, used.values, cases):
        raise ValueError("; ".join(found))
    return replace(used, cases=tuple(sorted(f"{one.limit}/{one.name}" for one in cases)))


def gone(project: Project, last: Mapping[str, Any] | None) -> list[str]:
    """Cases that judged the last published values and are no longer in the file, not even as
    withdrawn ones."""
    path = project.root / limit_cases.FILE
    still = limit_cases.parse(path) if path.is_file() else []
    return sorted({*(last or {}).get("cases", ())} - {f"{one.limit}/{one.name}" for one in still})


def _follows(
    held: Revision, sha256: str, last: Mapping[str, Any] | None, opened: Mapping[str, Opened]
) -> None:
    if not last:
        return
    number = last["revision"]["number"]
    if held.number < number:
        raise ValueError(f"revision {held.number} is older than {number}, which is in use")
    if held.number == number and sha256 != last["revision"]["sha256"]:
        raise ValueError(f"revision {number} was published with other content; give a new number")
    had = {k for k, whose in last["from"].items() if whose == "revision" and k in opened}
    if gone := sorted(had - {one.key for one in held.limits}):
        raise ValueError(
            f"revision {held.number} lacks {', '.join(gone)}, which had a published value. To go "
            "back to the default, say default: true"
        )


def _fits(file: str, one: Entry, opened: Mapping[str, Opened]) -> None:
    if one.key not in opened:
        raise ValueError(f"{file}: {one.key} is not opened under limits: in covenant.yaml")
    if one.default:
        return
    if one.unit != opened[one.key].unit:
        raise ValueError(f"{file}: {one.key} is in {opened[one.key].unit}, not {one.unit}")
    if why := _outside(opened, one.key, one.value):
        raise ValueError(f"{file}: {why}")


def _fits_setting(file: str, one: Entry, config: Config) -> None:
    setting = config.settings.get(one.key)
    if setting and _whole(setting) and one.value is not None and not one.value.is_integer():
        raise ValueError(f"{file}: {one.key} takes a whole number, not {one.value:g}")


def resolve(
    project: Project,
    builds: Path,
    file: Path | None = None,
    loads: Iterable[Mapping[str, Any]] = (),
) -> tuple[Used, str]:
    """What a build or a load is to use, and why not what `file` says, if it was refused."""
    last = published(builds, loads)
    why = ""
    if file is not None:
        try:
            return read_revision(project, file, last), ""
        except ValueError as exc:
            if not last:
                raise ValueError(
                    f"{exc}. No value was published before, so nothing stays"
                ) from None
            why = str(exc)
    return judged(project, recorded(project, last) if last else declared(project)), why


def applied(project: Project, used: Used) -> Project:
    """The project with these values where its build and its loads read them."""
    found = copy.copy(project)
    for key in OPENABLE:
        found.config = _with(found.config, key.split("."), used.values[key])
    found.used_limits = used
    return found


def for_loads(project: Project, lake: Path, source: str, file: Path | None = None) -> Project:
    """The project with the values that a load of `source` is to be judged by, which are told. The
    loads that were taken remember them, as builds do."""
    from covenant.lake import store

    taken = [load.limits for load in store.manifests(lake, source) if load.limits]
    used, refused = resolve(project, lake / "builds", file, taken)
    if refused:
        print(f"WARN {refused}. The last published values stay", file=sys.stderr)
    if file is not None and not refused:
        print(used.told(), file=sys.stderr)
    return applied(project, used)
