"""Get a catalogued source into the raw lake: `covenant ingest <source>`.

One command for every source, driven by its catalog entry and adapter type (sources.py). For
each load the run asks for:

1. Every response is saved under raw/<sha256> and listed in the load's landing file before
   anything reads it (landing.py), one checkpoint unit each, so an interrupted load goes on
   from disk (checkpoint.py).
2. Only then is the load checked (accept.py). One that passes gets a manifest under
   manifests/<source>/, which is what builds read. One that fails keeps its bytes and its
   landing file, which names the problem, and gets no manifest: nothing can pin it.

A load that fails its check does not stop the run's other loads, and the run ends as failed. One
the publisher sent again after the owner set it aside is not taken either, and the run does not
fail for it: the owner has decided, and a build reads the file before it.

`--reparse <source> <load>` checks a landed load again from disk, with no network, for when the
check and not the data was wrong. `--reject <version> --reason WHY` sets an accepted file aside:
nothing reads it again, the file of its period before it takes its place, the same bytes are not
taken in again, and the decision stays in rejected/<source>.jsonl. `--restore` takes that back.

From QuantFlux's ingest.py; the re-read and the retry loop are health-data-registry's.
"""

import hashlib
import json
import re
import sys
import time
from collections.abc import Callable
from dataclasses import replace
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
        request=request,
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
    except Exception as exc:
        # A failed check ends the load, and so does an answer that no check foresaw: what was
        # saved is kept and named, and the next load reads the publisher afresh.
        crawl.complete()
        raise _refused(landing, exc) from exc
    crawl.complete()
    return manifest


def _refused(landing: Landing, exc: Exception) -> Refused:
    why = str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}"
    landing.save(problem=why)
    return Refused(f"{why} (landed as load {landing.load}, no manifest)")


def _interrupted(landing: Landing, exc: BaseException) -> None:
    """The checkpoint stays, and the next run goes on from it."""
    landing.save(problem=f"interrupted: {str(exc) or type(exc).__name__}")


def _accept(
    context: Context,
    landing: Landing,
    fetches: list[RawFetch],
    accepted_at: datetime | None = None,
) -> Accepted:
    expected, scope = landing.doc["expected"], landing.doc["scope"]
    if expected is not None and len(fetches) != expected:
        raise ValueError(f"expected {expected} responses, got {len(fetches)}")
    with store.marked(by_hand=scope.get("by_hand"), accepted_at=accepted_at):
        manifest = adapter_type(context.source).accept(context, scope, fetches)
    landing.save(problem=None, manifest=manifest.dataset_version)
    return manifest


def reparse(context: Context, name: str, accept_drop: str | None = None) -> Accepted:
    """Check a landed load again from its saved bytes and accept it if it now
    passes. No network. The manifest is dated by when the bytes were fetched,
    so an old load never becomes the newest of its period, and says when it was
    accepted. `accept_drop` is the owner's reason to take a load that lost most
    of its period's rows."""
    refuse_barred([context.source])
    lake = context.lake
    landing = Landing.reopen(lake, context.source, name)
    doc = landing.doc
    if doc["manifest"] is not None:
        raise ValueError(f"load {name} was already accepted as {doc['manifest']}")
    if not doc["fetched_all"]:
        raise ValueError(f"load {name} did not fetch everything; run the load again")
    if "by_hand" in doc["scope"]:
        _refuse_by_hand(context)
    verify_raw(lake, [f["sha256"] for f in doc["fetches"]])
    fetches = [
        RawFetch.recorded(f, (lake / "raw" / f["sha256"]).read_bytes()) for f in doc["fetches"]
    ]
    doc["was_refused_for"] = doc["problem"]
    if accept_drop is not None:
        doc["scope"] = {**doc["scope"], "accept_drop": accept_drop}
    return _accept(context, landing, fetches, accepted_at=datetime.now(UTC))


def with_retries(
    crawling: CrawlConfig,
    run: Callable[[], Accepted],
    sleep: Callable[[float], None] = time.sleep,
) -> Accepted:
    """`run`, tried again after each configured wait when a request failed in a
    way that may pass. The load goes on from its checkpoint each time. A wait
    shorter than the publisher asked for is passed over, and without a longer
    one the run ends."""
    waits = list(crawling.retry_waits_s)
    while True:
        try:
            return run()
        except fetch.FetchRefused as exc:
            waits = [wait for wait in waits if wait >= exc.wait]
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


def run_new(context: Context, asked: Asked, client: httpx.Client) -> int:
    """Every file the index lists and the lake lacks. Returns how many were refused: a name no load
    can be held under is one, and stops no other file."""
    source, usable, refused = context.source, [], 0
    for name in listed(context, client):
        try:
            adapter_type(source).check_period(context, name)
            usable.append(name)
        except ValueError as exc:
            print(f"{source.id}: refused: {exc}; index_pattern can leave it out", file=sys.stderr)
            refused += 1
    if items := not_held(context, usable):
        return refused + run(context, replace(asked, items=tuple(items)), client)
    if not refused:
        print(f"{source.id}: the lake holds every file the index lists")
    return refused


def run(context: Context, asked: Asked, client: httpx.Client) -> int:
    """Every load asked for. Returns how many were refused; prints one line a load."""
    refuse_barred([context.source])
    started, refused = time.monotonic(), 0
    scopes = adapter_type(context.source).jobs(context, asked)
    if not scopes:
        why = "each period asked for is held, or not over yet"
        print(f"{context.source.id}: nothing to load; {why}", file=sys.stderr)
    for scope in scopes:
        try:
            manifest = with_retries(
                context.ingest.crawl, partial(load, context, scope, client, started=started)
            )
        except (Refused, fetch.FetchRefused) as exc:
            if isinstance(exc, fetch.FetchRefused) and exc.status != 404:
                raise  # a refused key or a busy publisher holds for the rest
            # One bad load does not stop the others; the run still fails, but for one the owner
            # has already decided about.
            print(f"{context.source.id} {scope}: refused: {exc}", file=sys.stderr)
            refused += not isinstance(exc.__cause__, store.SetAside)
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


def _refuse_by_hand(context: Context) -> None:
    if context.ingest.by_hand == "refuse":
        raise ValueError("covenant.yaml lets no file in by hand (ingest.by_hand: refuse)")


def load_file(context: Context, period: str, path: Path) -> Accepted:
    """A file already on this machine, landed and checked as a download of its period would be:
    one fetched by hand, where the publisher has no address a program can use. Its manifest says
    so (Accepted.by_hand)."""
    refuse_barred([context.source])
    _refuse_by_hand(context)
    source = context.source
    adapter_type(source).check_period(context, period)
    content = path.read_bytes()
    if len(content) > source.max_bytes:
        raise ValueError(f"{path.name} is over the source's max_bytes")
    # The file stands for the source's endpoint.
    url = fetch.redact_url(re.sub(r"\{\w+\}", period, source.endpoint_template))
    got = RawFetch(url, content, hashlib.sha256(content).hexdigest(), datetime.now(UTC))
    landing = Landing(context.lake, source, {"period": period, "by_hand": path.name})
    landing.keep(got)
    landing.save(fetched_all=True)
    try:
        return _accept(context, landing, [got])
    except Exception as exc:
        raise _refused(landing, exc) from exc
