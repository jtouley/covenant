"""`adapter: json_api`: a JSON API read page by page, every page kept as sent.

    source:
      period: month               periods.py; the endpoint may use {period}, {start}, {end}
      since: 2020-01-01
      headers_env: {X-Api-Key: MY_KEY}      names of environment variables, never a key
      next: {link: next_url}      the page's field that holds the next page's URL, or
            {cursor: next_page_token, parameter: page_token}    that holds a token, or
            {offset: offset, limit: limit, size: 1000}          go on by the records received,
                                  until a page has none or total_of: load is reached
      total: count                a field that says how many records one page (or, with
                                  total_of: load, the whole load) holds; checked
      last_page_may_lack_list: true     the publisher leaves the list out of an empty last page.
                                  Any other page without one is an error message, and refused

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
    last_page_may_lack_list: bool = False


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


def _following(context: Context, first: str, url: str, body: Any) -> str | None:
    """The next page's URL, or None after the last."""
    step = context.config.next
    if step is None:
        return None
    if step.offset:
        # From what was received, not from what was asked for: a publisher may give smaller pages.
        here = len(records(body, _member(context)))
        got = int(dict(parse_qsl(urlsplit(url).query))[step.offset]) + here
        whole = context.config.total_of == "load" and _said(context, body) == str(got)
        if whole or not here:
            return None
        return with_query(first, **{step.offset: got, step.limit: step.size})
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
        url = _following(context, first, url, parse_json(fetched[-1].content))
    return fetched


def _said(context: Context, body: Any) -> str | None:
    """The publisher's own count on a page, or None."""
    said = dig(body, context.config.total) if context.config.total else None
    return said if found(said) else None


def _check_lists(context: Context, fetches: list[RawFetch]) -> None:
    """Every page holds a list that a contract reads. One that holds none is an error message sent
    as an answer, and the load is short of what should have been there."""
    members = sorted({str(t.custom("member")) for t in context.tables} - {"."})
    last_may = context.config.last_page_may_lack_list and len(fetches) > 1
    for number, fetch in enumerate(fetches[:-1] if last_may else fetches, 1):
        body = parse_json(fetch.content)
        if members and not any(found(v) and v is not None for v in (dig(body, m) for m in members)):
            raise ValueError(
                f"page {number} of {len(fetches)} has no list at {', '.join(members)}. If the "
                "publisher leaves it out of an empty last page, say last_page_may_lack_list: true"
            )


def _check_totals(context: Context, fetches: list[RawFetch]) -> None:
    """The publisher's own count, where it gives one, is what it sent. The count of a load stands
    on some page, and wherever it stands it is the same: the list may change while it is read."""
    config = context.config
    if config.total is None:
        return
    member, counted = _member(context), []
    for fetch in fetches:
        body = parse_json(fetch.content)
        counted.append((_said(context, body), len(records(body, member))))
    if config.total_of == "load":
        got = sum(here for _, here in counted)
        counted = [(said, got) for said, _ in counted if said is not None] or [(None, got)]
    for said, have in counted:
        if said != str(have):
            told = "nothing" if said is None else said
            raise ValueError(f"{config.total} says {told} and the {config.total_of} has {have}")


def _accept(context: Context, scope: Scope, fetches: list[RawFetch]) -> Load:
    _check_lists(context, fetches)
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
        check_period=periods.check_period,
    )
)
