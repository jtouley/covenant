"""`adapter: file`: one file a period, from a URL template or an index page.

    source:
      format: csv                 formats.py: csv, tsv, jsonl, parquet, json; zip: true
      period: month               periods.py: snapshot, year, month, day or item
      since: 2020-01-01
      index_pattern: 'x_\\d+\\.zip'   with period: item, the endpoint is a page that links the
                                  files; a load is asked for by file name, or --new

From QuantFlux's sec_datasets.py, with the SEC's own rules left out.
"""

import re
from html import unescape
from urllib.parse import urldefrag, urljoin, urlsplit

from pydantic import model_validator

from covenant.adapters import periods
from covenant.lake.accept import accept_load
from covenant.lake.formats import Format
from covenant.lake.sources import AdapterType, Context, Get, Scope, Source, register
from covenant.lake.store import Load, RawFetch

_HREF = re.compile(r"""href\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'>]+))""", re.IGNORECASE)


class FileConfig(periods.Periodic, Format):
    # Matches the whole name of each file the index page links.
    index_pattern: str | None = None

    @model_validator(mode="after")
    def index_has_items(self) -> "FileConfig":
        if self.index_pattern is not None:
            re.compile(self.index_pattern)
            if self.period != "item":
                raise ValueError("index_pattern goes with period: item")
        return self


def links(source: Source, page: bytes) -> dict[str, str]:
    """File name to URL for every matching file the index page links, on the source's host. A page
    that links none is refused: it is an error page, or the publisher names its files otherwise."""
    found: dict[str, str] = {}
    hrefs = ["".join(ways) for ways in _HREF.findall(page.decode("utf-8", "replace"))]
    for href in hrefs:
        url = urldefrag(urljoin(source.endpoint_template, unescape(href))).url
        parts = urlsplit(url)
        name = parts.path.rsplit("/", 1)[-1]
        if not re.fullmatch(source.config.index_pattern, name):
            continue
        if parts.scheme != "https" or parts.hostname != source.host:
            raise ValueError(f"the index links {name} off the catalog host {source.host}")
        if found.setdefault(name, url) != url:
            raise ValueError(f"the index links {name} twice with different URLs")
    if not found:
        raise ValueError(
            f"the index page of {source.id} has {len(hrefs)} links and none to a file that "
            f"index_pattern matches ({source.config.index_pattern})"
        )
    return found


def _listing(context: Context, get: Get) -> list[str]:
    if context.config.index_pattern is None:
        raise ValueError(f"{context.source.id} has no index to list")
    return sorted(links(context.source, get(context.source.endpoint_template).content))


def _pages(context: Context, scope: Scope, get: Get) -> list[RawFetch]:
    source, period = context.source, scope["period"]
    if context.config.index_pattern is None:
        return [get(periods.fill(source.endpoint_template, context.config.period, period))]
    index = get(source.endpoint_template)
    found = links(source, index.content)
    if period not in found:
        raise ValueError(f"{period} is not listed on the index page")
    return [index, get(found[period])]


def _accept(context: Context, scope: Scope, fetches: list[RawFetch]) -> Load:
    return accept_load(context, scope, fetches[-1:], context.config)


register(
    AdapterType(
        name="file",
        config_model=FileConfig,
        request=periods.request,
        jobs=periods.jobs,
        pages=_pages,
        accept=_accept,
        expected=lambda source: 1 if source.config.index_pattern is None else 2,
        missing=periods.missing,
        check_period=periods.check_period,
        listing=_listing,
    )
)
