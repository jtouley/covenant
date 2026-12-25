"""`adapter: json_api`: a JSON API read page by page, every page kept as sent.

    source:
      period: month               periods.py; the endpoint may use {period}, {start}, {end}
      since: 2020-01-01
      headers_env: {X-Api-Key: MY_KEY}      names of environment variables, never a key
      next: {link: next_url}      the page's field that holds the next page's URL, or
            {cursor: next_page_token, parameter: page_token}    that holds a token, or
            {offset: offset, limit: limit, size: 1000}          count pages by offset
      total: count                a field that says how many records one page (or, with
                                  total_of: load, the whole load) holds; checked

From QuantFlux's vendor_json.py, with each vendor's own rules left out.
"""

from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from pydantic import Field, model_validator

from covenant.adapters import periods
from covenant.lake.accept import accept_load
from covenant.lake.formats import Format, dig, found, parse_json, records
from covenant.lake.sources import AdapterType, Context, Get, Scope, register
from covenant.lake.store import Load, RawFetch
from covenant.project import Strict

FORMAT = Format(format="json")


class Next(Strict):
    """How a page leads to the next: one of link, cursor and offset."""

    link: str | None = None
    cursor: str | None = None
    parameter: str | None = None
    offset: str | None = None
    limit: str | None = None
    size: int | None = Field(default=None, gt=0, le=100_000)

    @model_validator(mode="after")
    def one_way(self) -> "Next":
        given = {name for name in type(self).model_fields if getattr(self, name) is not None}
        if given not in ({"link"}, {"cursor", "parameter"}, {"offset", "limit", "size"}):
            raise ValueError("next gives link; or cursor and parameter; or offset, limit and size")
        return self


class JsonApiConfig(periods.Periodic):
    next: Next | None = None
    max_pages: int = Field(default=500, gt=0, le=10_000)
    total: str | None = None
    total_of: Literal["page", "load"] = "page"


def with_query(url: str, **values: Any) -> str:
    """The URL with query parameters set, the others as they were."""
    parts = urlsplit(url)
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in values]
    query = urlencode([*kept, *((k, str(v)) for k, v in values.items())])
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _member(context: Context) -> str:
    members = {str(t.custom("member")) for t in context.tables}
    if len(members) != 1:
        raise ValueError(f"{context.source.id}: paging by offset needs one member to count")
    return members.pop()


def _following(context: Context, first: str, url: str, body: Any, pages: int) -> str | None:
    """The next page's URL, or None after the last."""
    step = context.config.next
    if step is None:
        return None
    if step.offset:
        if len(records(body, _member(context))) < step.size:
            return None
        return with_query(first, **{step.offset: pages * step.size, step.limit: step.size})
    value = dig(body, step.link or step.cursor)
    if not found(value) or not value:
        return None
    if not isinstance(value, str):
        raise ValueError("the next page's address is not text")
    return urljoin(url, value) if step.link else with_query(first, **{step.parameter: value})


def _pages(context: Context, scope: Scope, get: Get) -> list[RawFetch]:
    """Every page from the first on. Each is saved before it is read for its next."""
    config = context.config
    first = periods.fill(context.source.endpoint_template, config.period, scope["period"])
    url: str | None = first
    if config.next and config.next.offset:
        url = with_query(first, **{config.next.offset: 0, config.next.limit: config.next.size})
    fetched: list[RawFetch] = []
    seen: set[str] = set()
    while url:
        if len(fetched) >= config.max_pages:
            raise ValueError(f"more than {config.max_pages} pages; narrow the period")
        if url in seen:
            raise ValueError("the publisher's next page is one already read")
        seen.add(url)
        fetched.append(get(url))
        url = _following(context, first, url, parse_json(fetched[-1].content), len(fetched))
    return fetched


def _check_totals(context: Context, fetches: list[RawFetch]) -> None:
    """The publisher's own count, where it gives one, is what it sent."""
    config = context.config
    if config.total is None:
        return
    member, got = _member(context), 0
    for number, fetch in enumerate(fetches, 1):
        body = parse_json(fetch.content)
        here = len(records(body, member))
        got += here
        said = dig(body, config.total)
        if config.total_of == "load" and number < len(fetches):
            continue
        have = here if config.total_of == "page" else got
        if not found(said) or said != str(have):
            told = said if found(said) else "nothing"
            raise ValueError(f"{config.total} says {told} and the {config.total_of} has {have}")


def _accept(context: Context, scope: Scope, fetches: list[RawFetch]) -> Load:
    _check_totals(context, fetches)
    return accept_load(context, scope, fetches, FORMAT)


register(
    AdapterType(
        name="json_api",
        config_model=JsonApiConfig,
        request=periods.request,
        jobs=periods.jobs,
        pages=_pages,
        accept=_accept,
        expected=lambda source: 1 if source.config.next is None else None,
        missing=periods.missing,
    )
)
