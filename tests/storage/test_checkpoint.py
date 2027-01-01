"""checkpoint.py: what counts as the same request, the same load, a stale
checkpoint and a spent run. Fakes only.

From QuantFlux's test_checkpoint.py, ported from health-data-registry's.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from covenant.lake import checkpoint
from covenant.lake.fetch import FetchRefused
from covenant.lake.store import RawFetch, write_raw

SAVED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def response(url: str) -> RawFetch:
    body = url.encode()
    digest = hashlib.sha256(body).hexdigest()
    return RawFetch(url, body, digest, SAVED_AT)


class Recording:
    """A getter that notes each address it answers, with `answer`'s response.
    Given an `error`, it raises it once, in place of answering after `after`
    responses."""

    def __init__(
        self,
        answer: Callable[[str], RawFetch] = response,
        *,
        error: BaseException | None = None,
        after: int = 0,
    ) -> None:
        self.answer, self.error, self.after = answer, error, after
        self.urls: list[str] = []

    def __call__(self, url: str) -> RawFetch:
        if self.error is not None and len(self.urls) == self.after:
            error, self.error = self.error, None
            raise error
        self.urls.append(url)
        return self.answer(url)


def crawl(lake: Path, config: str = "a", scope: str = "latest", **over: Any) -> checkpoint.Crawl:
    def keep(fetched: RawFetch) -> None:
        write_raw(lake, fetched)

    return checkpoint.Crawl(lake, "one", scope, config, keep, **over)


def test_a_saved_response_is_answered_from_disk_not_asked_again(tmp_path: Path) -> None:
    first, again = Recording(), Recording()
    get = crawl(tmp_path).wrap(first)
    got = [get(url).content for url in ("u1", "u2")]
    resumed = crawl(tmp_path).wrap(again)
    assert [resumed(url).content for url in ("u1", "u2", "u3")] == [*got, b"u3"]
    assert (first.urls, again.urls) == (["u1", "u2"], ["u3"])


def test_a_saved_response_comes_back_as_it_was(tmp_path: Path) -> None:
    sent = replace(response("u"), last_modified=SAVED_AT)
    crawl(tmp_path).wrap(Recording(lambda _url: sent))("u")
    assert crawl(tmp_path).saved("u") == sent


def test_the_bytes_are_saved_before_the_checkpoint_names_them(tmp_path: Path) -> None:
    c = crawl(tmp_path)
    order: list[str] = []
    keep, write = c.keep, c._write
    c.keep = lambda got: (order.append("bytes"), keep(got))[1]
    c._write = lambda complete=False: (order.append("checkpoint"), write(complete))[1]
    c.wrap(response)("u")
    assert order == ["bytes", "checkpoint"]


def test_a_saved_response_whose_bytes_changed_is_asked_again(tmp_path: Path) -> None:
    got = crawl(tmp_path).wrap(response)("u")
    path = tmp_path / "raw" / got.sha256
    path.chmod(0o644)
    path.write_bytes(b"other")
    assert crawl(tmp_path).saved("u") is None


def test_another_scope_is_another_crawl(tmp_path: Path) -> None:
    crawl(tmp_path, scope="2024").wrap(response)("u")
    assert crawl(tmp_path, scope="2025").saved("u") is None
    assert crawl(tmp_path, scope="2024").saved("u") is not None
    assert checkpoint.fingerprint({"page_size": 1}) != checkpoint.fingerprint({"page_size": 2})


def refuse(url: str) -> RawFetch:
    raise FetchRefused("Run it again later.", retry=True)


def saved_then_refused(tmp_path: Path) -> checkpoint.Crawl:
    """A crawl with one response saved, at "saved", and one refused, at "u"."""
    c = crawl(tmp_path)
    c.wrap(response)("saved")
    with pytest.raises(FetchRefused):
        c.wrap(refuse)("u")
    return c


def test_an_error_stays_until_its_request_succeeds(tmp_path: Path) -> None:
    saved_then_refused(tmp_path)
    assert crawl(tmp_path).errors == {"u": "Run it again later."}
    resumed = crawl(tmp_path)
    resumed.wrap(response)("u")
    assert resumed.errors == {} and crawl(tmp_path).errors == {}


def test_an_error_never_names_a_key(tmp_path: Path) -> None:
    c = crawl(tmp_path)
    with pytest.raises(FetchRefused):
        c.wrap(refuse)("https://h.example/a?apiKey=SECRET&x=1")
    assert "SECRET" not in c.path.read_text()
    assert list(crawl(tmp_path).errors) == ["https://h.example/a?x=1"]


def test_two_addresses_that_differ_in_a_key_are_two_responses(tmp_path: Path) -> None:
    """What looks like a key may be the publisher's place in a list."""
    pages = [f"https://h.example/a?token={place}" for place in ("p2", "p3")]
    first, again = Recording(lambda url: replace(response(url), url="as shown")), Recording()
    get = crawl(tmp_path).wrap(first)
    got = [get(url).content for url in pages]
    resumed = crawl(tmp_path)
    assert [resumed.wrap(again)(url).content for url in pages] == got == [p.encode() for p in pages]
    assert first.urls == pages and again.urls == []
    assert "p2" not in resumed.path.read_text()


def test_a_finished_crawl_forgets_its_responses_and_errors(tmp_path: Path) -> None:
    c = saved_then_refused(tmp_path)
    c.complete()
    held = json.loads(c.path.read_text(encoding="utf-8"))
    assert (held["complete"], held["units"], held["errors"]) == (True, {}, {})
    assert crawl(tmp_path).saved("saved") is None


def test_the_time_limit_counts_from_the_start_of_the_run(tmp_path: Path) -> None:
    now = [100.0]
    get = crawl(tmp_path, time_limit_s=10, clock=lambda: now[0]).wrap(response)
    now[0] = 109.0
    get("u1")
    now[0] = 110.0
    with pytest.raises(checkpoint.TimeUp):
        get("u2")
    # A later load of the same run shares its start, so it stops at once.
    later = crawl(tmp_path, time_limit_s=10, clock=lambda: now[0], started=100.0)
    with pytest.raises(checkpoint.TimeUp):
        later.wrap(response)("u2")
    assert later.wrap(response)("u1").content == b"u1"  # what is saved needs no time


def test_an_old_checkpoint_is_dropped_not_mixed_with_new_pages(tmp_path: Path) -> None:
    crawl(tmp_path).wrap(response)("page-1")
    soon = crawl(tmp_path, resume_within_s=3600, now=lambda: SAVED_AT + timedelta(hours=1))
    assert soon.stale is None and soon.saved("page-1") is not None
    late = crawl(
        tmp_path,
        resume_within_s=3600,
        now=lambda: SAVED_AT + timedelta(hours=1, seconds=1),
    )
    assert late.saved("page-1") is None and "too old" in (late.stale or "")
    asked = Recording()
    late.wrap(asked)("page-1")
    assert asked.urls == ["page-1"]  # read again from the first request


def test_changed_declarations_start_a_new_crawl(tmp_path: Path) -> None:
    saved_then_refused(tmp_path)
    changed = crawl(tmp_path, config="b")
    assert changed.errors == {} and changed.saved("saved") is None
    assert "declarations changed" in (changed.stale or "")
