"""Get a catalogued source into the raw lake: `covenant ingest <source>`.

One command for every source, driven by its catalog entry and adapter type (sources.py). For
each load the run asks for:

1. Every response is saved under raw/<sha256> and listed in the load's landing file before
   anything reads it (landing.py), one checkpoint unit each, so an interrupted load goes on
   from disk (checkpoint.py).
2. Only then is the load checked (accept.py). One that passes gets a manifest under
   manifests/<source>/, which is what builds read. One that fails keeps its bytes and its
   landing file, which names the problem, and gets no manifest: nothing can pin it.

`--reparse <source> <load>` checks a landed load again from disk, with no network, for when the
check and not the data was wrong. `--reject <version> --reason WHY` sets an accepted file aside:
nothing reads it again, the file of its period before it takes its place, and the decision stays
in rejected/<source>.jsonl. `--restore` takes that back.

From QuantFlux's ingest.py; the re-read and the retry loop are health-data-registry's.
"""

import hashlib
import json
import re
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

import httpx

from covenant.lake import fetch, store
from covenant.lake.checkpoint import Crawl, TimeUp, fingerprint
from covenant.lake.landing import Landing
from covenant.lake.sources import Asked, Context, Scope, adapter_type, refuse_barred
from covenant.lake.store import Accepted, Load, RawFetch, verify_raw, write_raw
from covenant.project import Crawl as CrawlConfig


class Refused(ValueError):
    """A load's check failed. Its responses are landed; it has no manifest."""


def load(
    context: Context, scope: Scope, client: httpx.Client, *, started: float | None = None
) -> Accepted:
    """Fetch one load, save it, check it, and write its manifest if it passes."""
    lake, source, crawling = context.lake, context.source, context.ingest.crawl
    kind = adapter_type(source)
    request = kind.request(context)
    landing = Landing(lake, source, scope, kind.expected(source))
    crawl = Crawl(
        lake,
        source.id,
        json.dumps(scope, sort_keys=True),
        fingerprint(source.model_dump(mode="json")),
        keep=lambda got: write_raw(lake, got),
        time_limit_s=crawling.time_limit_s,
        resume_within_s=crawling.resume_within_s,
        started=started,
    )
    if crawl.stale:
        print(f"{source.id}: starting again; {crawl.stale}", file=sys.stderr)
    saving = crawl.wrap(lambda url: fetch.get(lake, source, url, client, request))
    try:
        fetches = kind.pages(context, scope, lambda url: landing.keep(saving(url)))
        landing.save(fetched_all=True)
        manifest = _accept(context, landing, fetches)
    except (TimeUp, OSError, KeyboardInterrupt) as exc:
        _interrupted(landing, exc)
        raise
    except fetch.FetchRefused as exc:
        if exc.retry:
            _interrupted(landing, exc)
            raise
        landing.save(problem=str(exc))
        crawl.complete()
        raise
    except ValueError as exc:
        # A failed check ends the load: what was saved is kept and named, and
        # the next load reads the publisher afresh.
        landing.save(problem=str(exc))
        crawl.complete()
        raise Refused(f"{exc} (landed as load {landing.load}, no manifest)") from exc
    crawl.complete()
    return manifest


def _interrupted(landing: Landing, exc: BaseException) -> None:
    """The checkpoint stays, and the next run goes on from it."""
    landing.save(problem=f"interrupted: {str(exc) or type(exc).__name__}")


def _accept(context: Context, landing: Landing, fetches: list[RawFetch]) -> Accepted:
    expected = landing.doc["expected"]
    if expected is not None and len(fetches) != expected:
        raise ValueError(f"expected {expected} responses, got {len(fetches)}")
    manifest = adapter_type(context.source).accept(context, landing.doc["scope"], fetches)
    landing.save(problem=None, manifest=manifest.dataset_version)
    return manifest


def reparse(context: Context, name: str, accept_drop: str | None = None) -> Accepted:
    """Check a landed load again from its saved bytes and accept it if it now
    passes. No network. The manifest is dated by when the bytes were fetched,
    so an old load never becomes the newest of its period. `accept_drop` is the
    owner's reason to take a load that lost most of its period's rows."""
    refuse_barred([context.source])
    lake = context.lake
    landing = Landing.reopen(lake, context.source, name)
    doc = landing.doc
    if doc["manifest"] is not None:
        raise ValueError(f"load {name} was already accepted as {doc['manifest']}")
    if not doc["fetched_all"]:
        raise ValueError(f"load {name} did not fetch everything; run the load again")
    verify_raw(lake, [f["sha256"] for f in doc["fetches"]])
    fetches = [
        RawFetch.recorded(f, (lake / "raw" / f["sha256"]).read_bytes()) for f in doc["fetches"]
    ]
    doc["was_refused_for"] = doc["problem"]
    if accept_drop is not None:
        doc["scope"] = {**doc["scope"], "accept_drop": accept_drop}
    return _accept(context, landing, fetches)


def with_retries(
    crawling: CrawlConfig,
    run: Callable[[], Accepted],
    sleep: Callable[[float], None] = time.sleep,
) -> Accepted:
    """`run`, tried again after each configured wait when a request failed in a
    way that may pass. The load goes on from its checkpoint each time."""
    waits = list(crawling.retry_waits_s)
    while True:
        try:
            return run()
        except fetch.FetchRefused as exc:
            if not exc.retry or not waits:
                raise
            print(f"{exc}; trying again in {waits[0]:.0f} s", file=sys.stderr)
            sleep(waits.pop(0))


def listed(context: Context, client: httpx.Client) -> list[str]:
    """The files the publisher's index lists."""
    refuse_barred([context.source])
    source, kind = context.source, adapter_type(context.source)
    if kind.listing is None:
        raise ValueError(f"{source.id} has no index to list")
    request = kind.request(context)
    landing = Landing(context.lake, source, {"list": "index"}, 1)
    names = kind.listing(
        context,
        lambda url: landing.keep(fetch.get(context.lake, source, url, client, request)),
    )
    landing.save(fetched_all=True)
    return names


def not_held(context: Context, names: list[str]) -> list[str]:
    held = store.newest_per_period(context.lake, context.source.id)
    return sorted(set(names) - {entry.period for entry in held})


def run(context: Context, asked: Asked, client: httpx.Client) -> int:
    """Every load asked for. Returns how many were refused; prints one line a load."""
    refuse_barred([context.source])
    started, refused = time.monotonic(), 0
    for scope in adapter_type(context.source).jobs(context, asked):
        try:
            manifest = with_retries(
                context.ingest.crawl, partial(load, context, scope, client, started=started)
            )
        except (Refused, fetch.FetchRefused) as exc:
            if isinstance(exc, fetch.FetchRefused) and exc.status != 404:
                raise  # a refused key or a busy publisher holds for the rest
            # One bad load does not stop the others; the run still fails.
            print(f"{context.source.id} {scope}: refused: {exc}", file=sys.stderr)
            refused += 1
            continue
        print(summary(manifest))
    return refused


def summary(manifest: Accepted) -> str:
    """One line a load: what it is and how much, never the data. Lists are left out."""
    kept = manifest.model_dump(mode="json", exclude_defaults=True)
    kept = {name: value for name, value in kept.items() if not isinstance(value, list | dict)}
    if isinstance(manifest, Load):
        kept["responses"] = len(manifest.payloads)
    return json.dumps(kept, sort_keys=True)


def load_file(context: Context, period: str, path: Path) -> Accepted:
    """A file already on this machine, landed and checked as a download of its period would be:
    one fetched by hand, where the publisher has no address a program can use."""
    refuse_barred([context.source])
    source, kind = context.source, adapter_type(context.source)
    content = path.read_bytes()
    if len(content) > source.max_bytes:
        raise ValueError(f"{path.name} is over the source's max_bytes")
    # The file stands for the source's endpoint; the landing file says how it came.
    url = re.sub(r"\{\w+\}", period, source.endpoint_template)
    got = RawFetch(url, content, hashlib.sha256(content).hexdigest(), datetime.now(UTC))
    landing = Landing(context.lake, source, {"period": period, "by_hand": path.name})
    landing.keep(got)
    landing.save(fetched_all=True)
    try:
        manifest = kind.accept(context, landing.doc["scope"], [got])
    except ValueError as exc:
        landing.save(problem=str(exc))
        raise Refused(f"{exc} (landed as load {landing.load}, no manifest)") from exc
    landing.save(manifest=manifest.dataset_version)
    return manifest
