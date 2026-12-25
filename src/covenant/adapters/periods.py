"""The periods a source is published in, and which of them a run loads."""

import re
from collections.abc import Mapping
from datetime import date, timedelta
from typing import Literal

from pydantic import Field, model_validator

from covenant.lake import store
from covenant.lake.sources import Asked, Context, Request, Scope
from covenant.project import Strict

Period = Literal["snapshot", "year", "month", "day", "item"]
ENV_NAME = r"^[A-Z][A-Z0-9_]*$"
FIELDS = ("period", "start", "end")


class Periodic(Strict):
    """Settings the built-in types share: how often a source is published, and its keys.

    snapshot    one file, replaced in place
    year, month, day   one file each; `since` is the first
    item        files with names of their own, asked for by name or found on an index page
    """

    period: Period = "snapshot"
    since: date | None = None
    # Days after a period ends before it is loaded, since a publisher may still revise it.
    settles_days: int = Field(default=1, ge=0, le=400)
    # Header or query parameter -> the environment variable that holds its value. Names only:
    # a key never stands in a catalog file.
    headers_env: dict[str, str] = {}
    query_env: dict[str, str] = {}
    # Header values that are no secret, such as Accept.
    headers: dict[str, str] = {}

    @model_validator(mode="after")
    def names_only(self) -> "Periodic":

        for name in [*self.headers_env.values(), *self.query_env.values()]:
            if not re.fullmatch(ENV_NAME, name):
                raise ValueError("headers_env and query_env name environment variables (MY_KEY)")
        if self.period in ("year", "month", "day") and self.since is None:
            raise ValueError(f"a source published by {self.period} says since when")
        return self


def request(context: Context) -> Request:
    """The configured headers and keys. A key whose variable is unset is refused, by name."""

    def filled(names: Mapping[str, str]) -> dict[str, str]:
        if unset := [env for env in names.values() if not context.env.get(env)]:
            raise ValueError(f"{context.source.id} needs {', '.join(unset)} in the environment")
        return {key: context.env[env] for key, env in names.items()}

    config = context.config
    headers = context.headers() | config.headers | filled(config.headers_env)
    return Request(headers=headers, secret=filled(config.query_env))


def bounds(kind: str, day: date) -> tuple[date, date]:
    """The first and last day of the period a day falls in."""
    if kind == "day":
        return day, day
    if kind == "month":
        first = day.replace(day=1)
        return first, (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return date(day.year, 1, 1), date(day.year, 12, 31)


def label(kind: str, first: date) -> str:
    return first.isoformat()[: {"year": 4, "month": 7, "day": 10}[kind]]


def between(kind: str, start: date, end: date) -> list[str]:
    """Every period from the one that holds `start` to the last that has ended by `end`."""
    found, first = [], bounds(kind, start)[0]
    while (last := bounds(kind, first)[1]) <= end:
        found.append(label(kind, first))
        first = last + timedelta(days=1)
    return found


def held(context: Context) -> set[str]:
    return {e.period for e in store.newest_per_period(context.lake, context.source.id)}


def missing(context: Context, until: date) -> list[str]:
    config = context.config
    if config.period == "item":
        return []
    if config.period == "snapshot":
        return [] if held(context) else ["snapshot"]
    settled = until - timedelta(days=config.settles_days)
    have = held(context)
    return [p for p in between(config.period, config.since, settled) if p not in have]


def jobs(context: Context, asked: Asked) -> list[Scope]:
    """The periods named, or those between --start and --end, or every one not yet held."""
    config = context.config
    if asked.items:
        return [{"period": item} for item in asked.items]
    if config.period == "item":
        raise ValueError(f"{context.source.id} needs file names; --list shows them")
    if config.period == "snapshot":
        return [{"period": "snapshot"}]
    until = date.today() - timedelta(days=config.settles_days)
    if asked.start or asked.end:
        end = min(asked.end or until, until)
        # The period that holds the last day asked for, once it is over.
        end = min(bounds(config.period, end)[1], until)
        found = between(config.period, asked.start or config.since, end)
    else:
        found = missing(context, date.today())
    return [{"period": p} for p in found]


def fill(template: str, kind: str, period: str) -> str:
    """The URL of one period: {period}, or its first and last day as {start} and {end}."""

    if not re.fullmatch(r"[0-9A-Za-z._-]{1,64}", period):
        raise ValueError(f"{period!r} is not a period")
    values = {"period": period}
    if kind in ("year", "month", "day"):
        try:
            first = date.fromisoformat((period + "-01-01")[:10])
        except ValueError:
            raise ValueError(f"{period!r} is not a {kind}") from None
        if label(kind, first) != period:
            raise ValueError(f"{period!r} is not a {kind}")
        start, end = bounds(kind, first)
        values |= {"start": start.isoformat(), "end": end.isoformat()}
    for name in FIELDS:
        if f"{{{name}}}" in template:
            if name not in values:
                raise ValueError(f"the endpoint's {{{name}}} needs a source by day, month or year")
            template = template.replace(f"{{{name}}}", values[name])
    if "{" in template:
        raise ValueError("the endpoint has a field no period can fill")
    return template
