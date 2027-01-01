"""Fetching, landing, checking and accepting. Every response is synthetic; nothing is sent."""

import gzip
import hashlib
import importlib.util
import io
import json
import logging
import re
import zipfile
import zlib
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from email.utils import format_datetime
from pathlib import Path
from urllib.parse import quote

import duckdb
import httpx
import pytest
from conftest import client, columns, custom

from covenant import cli, status
from covenant.adapters import periods
from covenant.lake import fetch, formats, ingest, sources, store
from covenant.lake.accept import wanted
from covenant.lake.checkpoint import Crawl, TimeUp
from covenant.lake.fetch import FetchRefused, redact_url
from covenant.lake.formats import Format
from covenant.lake.landing import landings
from covenant.lake.reading import batches, never_read
from covenant.lake.sources import Asked, Request, context, load_catalog
from covenant.lake.store import RawFetch, write_raw
from covenant.lake.typed import typed
from covenant.project import Crawl as CrawlConfig

KEY = "0123456789abcdef0123456789abcdef"
PATH = "/exports/orders-2026-01.csv"
SCOPE = {"period": "2026-01"}


def given(shop, source="shop-orders", **env):
    project = shop.project
    made = context(project, load_catalog(project)[source], shop.tables)
    return replace(made, env=env)


def api(shop, **settings):
    """The sample source as a paged JSON API."""

    def change(d):
        d["adapter"] = "json_api"
        d["endpoint_template"] = "https://example.com/v1/orders"
        d["source"] = {"period": "snapshot", **settings}

    shop.edit("catalog/shop-orders.yaml", change)
    member = {"property": "member", "value": "data.items"}
    shop.edit("contracts/orders.odcs.yaml", lambda d: d["customProperties"].__setitem__(1, member))
    return shop


def page(numbers, **more):
    items = [
        {"order_id": f"A{n}", "order_date": "2026-01-02", "status": "placed", "amount": 1.10,
         "updated_at": "2026-01-02 10:00:00"}
        for n in numbers
    ]  # fmt: skip
    return json.dumps({"data": {"items": items}, **more}).encode()


# ------------------------------------------------------------------- the fetcher


@pytest.mark.parametrize(
    ("url", "want"),
    [
        ("https://h.gov/a?$$app_token=SECRET&x=1", "https://h.gov/a?x=1"),
        ("https://h.gov/a?api_key=k&Token=t&y=2", "https://h.gov/a?y=2"),
        ("https://h.gov/a?x=1", "https://h.gov/a?x=1"),
        ("https://h.gov/a", "https://h.gov/a"),
        ("https://h.gov/a?api-key=S&x=1", "https://h.gov/a?x=1"),  # names folded
        ("https://h.gov/a?accessToken=S", "https://h.gov/a"),
        ("https://h.gov/a?cursor=c&apiKey=K", "https://h.gov/a?cursor=c"),
        ("https://h.gov/a?page_token=t", "https://h.gov/a?page_token=t"),
        ("https://h.gov/f?X-Amz-Signature=S&X-Amz-Credential=C&v=2", "https://h.gov/f?v=2"),
        ("https://h.gov/f?sig=S&sv=2024", "https://h.gov/f?sv=2024"),
        ("https://u:p@h.gov/a?x=1#frag", "https://h.gov/a?x=1"),
        ("not a url", "not a url"),
    ],
)
def test_a_url_is_recorded_without_its_credentials(url, want) -> None:
    assert redact_url(url) == want


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/a",
        "https://elsewhere.example/a",
        "https://example.com.elsewhere.example/a",
        "https://example.com:8443/a",
        "https://example.com@elsewhere.example/a",
    ],
)
def test_only_the_catalog_host_over_https_is_asked(shop, url) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(FetchRefused, match="off the catalog host"):
        fetch.get(shop.root, given(shop).source, url, client({}, seen), Request())
    assert seen == []


def test_a_url_is_asked_for_as_it_was_given(shop, no_pause) -> None:
    """`key` names a file here. It is recorded without it, as any other key would be. A key of ours
    that the publisher repeats in a link is not sent back."""
    seen: list[httpx.Request] = []
    url = "https://example.com/export?key=orders-2026-01.csv"
    for given_url in (url, f"{url}&apiKey={KEY}", f"{url}&access_token={KEY}"):
        got = fetch.get(
            shop.root, given(shop).source, given_url, client({url: b"x"}, seen), Request()
        )
        assert (got.content, got.url) == (b"x", "https://example.com/export")
    assert [str(request.url).replace("%2E", ".") for request in seen] == [url] * 3


@pytest.mark.parametrize(
    ("status", "retry"), [(302, False), (403, False), (503, True), (429, True)]
)
def test_only_a_failure_that_may_pass_is_tried_again(shop, no_pause, status, retry) -> None:
    url = "https://example.com/a"
    with pytest.raises(FetchRefused) as refused:
        fetch.get(shop.root, given(shop).source, url, client({"/a": status}), Request())
    assert refused.value.retry is retry


def test_a_redirect_is_refused_not_followed(shop, no_pause) -> None:
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(302, headers={"Location": "https://elsewhere.example/"})

    moved = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    with pytest.raises(FetchRefused, match="answered 302") as caught:
        fetch.get(shop.root, given(shop).source, "https://example.com/a", moved, Request())
    assert len(seen) == 1 and caught.value.retry is False


@pytest.mark.parametrize(
    ("status", "asked", "waits"),
    [
        (429, None, 61.0),
        (429, "5", 61.0),  # never under our own pause
        (503, "120", 120.0),
        (429, "Wed, 21 Oct 2015 07:28:00 GMT", 61.0),  # over already
        (429, "a while", 61.0),
        (429, "3600", None),  # too long to sit through: the load ends and can go on
        (429, timedelta(seconds=200), 200.0),
        (503, timedelta(hours=1), None),
    ],
)
def test_a_busy_publisher_is_asked_again_when_it_says(
    shop, monkeypatch, status, asked, waits
) -> None:
    if isinstance(asked, timedelta):  # as a date, which has whole seconds
        asked = format_datetime(datetime.now(UTC) + asked + timedelta(seconds=1), usegmt=True)
    slept = []
    monkeypatch.setattr(fetch, "_wait", lambda source, started: None)
    monkeypatch.setattr(fetch.time, "sleep", slept.append)
    headers = {} if asked is None else {"Retry-After": asked}
    answers = [
        httpx.Response(status, headers=headers, stream=httpx.ByteStream(b"x")),
        httpx.Response(200, stream=httpx.ByteStream(b"x")),
    ]
    busy = httpx.Client(transport=httpx.MockTransport(lambda _: answers.pop(0)))
    args = (shop.root, given(shop).source, "https://example.com/a", busy, Request())
    if waits is None:
        # The next run does not ask sooner either.
        for _ in range(2):
            with pytest.raises(FetchRefused, match=r"asked for a wait of 3(599|60.) s") as caught:
                fetch.get(*args)
            assert caught.value.retry and caught.value.wait > 3590 and slept == []
        assert len(answers) == 1
        over = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        (shop.root / "crawl_state/quiet/example.com").write_text(over)
        assert fetch.get(*args).content == b"x"
        return
    assert fetch.get(*args).content == b"x" and slept == [pytest.approx(waits, abs=2)]


def test_the_pace_is_the_slowest_of_what_the_catalog_asks(shop, monkeypatch) -> None:
    slept = []
    monkeypatch.setattr(fetch.time, "sleep", slept.append)
    monkeypatch.setattr(fetch.time, "monotonic", lambda: 100.0)
    for asks in (
        {"requests_per_second": 10, "min_interval_seconds": 12},
        {"requests_per_second": 10, "min_interval_seconds": 0},
        # never faster than the fetcher's own ceiling
        {"requests_per_second": 99, "min_interval_seconds": 0},
    ):
        fetch._wait(given(shop).source.model_copy(update=asks), 100.0)
    assert slept == [12.0, 0.1, 0.1]


def test_hosts_of_one_site_share_one_lock() -> None:
    assert fetch._site("data.sec.gov") == fetch._site("www.sec.gov") == "sec.gov"
    assert fetch._site("api.massive.com") != fetch._site("data.alpaca.markets")


def test_a_load_waits_and_goes_on_only_after_a_failure_that_may_pass() -> None:
    def failing(*outcomes):
        left = iter(outcomes)

        def attempt():
            outcome = next(left)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return attempt

    crawling, waited = CrawlConfig(retry_waits_s=[60, 300]), []
    busy, gone = fetch.FetchRefused("busy", retry=True), fetch.FetchRefused("gone", retry=False)
    assert ingest.with_retries(crawling, failing(busy, busy, "done"), waited.append) == "done"
    assert waited == [60, 300]
    for outcomes in ([gone], [busy, busy, busy]):
        with pytest.raises(fetch.FetchRefused):
            ingest.with_retries(crawling, failing(*outcomes), waited.append)
    # Never sooner than the publisher asked: the longer wait, or none and the run ends.
    waited.clear()
    soon, late = (fetch.FetchRefused("busy", retry=True, wait=wait) for wait in (200, 3600))
    assert ingest.with_retries(crawling, failing(soon, "done"), waited.append) == "done"
    with pytest.raises(fetch.FetchRefused):
        ingest.with_retries(crawling, failing(late, "done"), waited.append)
    assert waited == [300]


def test_a_response_over_the_size_limit_is_refused(shop, no_pause) -> None:
    source = given(shop).source.model_copy(update={"max_bytes": 3})
    with pytest.raises(FetchRefused, match="size limit"):
        fetch.get(shop.root, source, "https://example.com/a", client({"/a": b"1234"}), Request())


def test_a_response_that_takes_too_long_is_refused(shop, no_pause, monkeypatch) -> None:
    clock = [0.0]
    monkeypatch.setattr(fetch.time, "monotonic", lambda: clock[0])

    class Slow(httpx.SyncByteStream):
        def __iter__(self):
            for part in (b"1", b"2"):
                yield part
                clock[0] += 61

    slow = client({"/a": httpx.Response(200, stream=Slow())})
    with pytest.raises(FetchRefused, match="download deadline"):
        fetch.get(shop.root, given(shop).source, "https://example.com/a", slow, Request())


def test_a_body_sent_packed_is_refused(shop, no_pause) -> None:
    """Its bytes are not the file's, and nobody asked for them."""
    headers = {"Content-Encoding": "gzip"}
    packed = httpx.Response(200, headers=headers, stream=httpx.ByteStream(gzip.compress(b"x")))
    with pytest.raises(FetchRefused, match="unexpected content encoding"):
        fetch.get(
            shop.root,
            given(shop).source,
            "https://example.com/a",
            client({"/a": packed}),
            Request(),
        )


# ----------------------------------------------------------------- a load, whole


def test_a_load_keeps_the_bytes_and_lists_them(shop, no_pause) -> None:
    ctx = given(shop)
    entry = ingest.load(ctx, SCOPE, client({PATH: shop.sample}))
    digest = hashlib.sha256(shop.sample).hexdigest()
    assert (ctx.lake / "raw" / digest).read_bytes() == shop.sample
    assert (entry.raw_sha256, entry.records, entry.period) == (digest, 73, "2026-01")
    assert store.newest_per_period(ctx.lake, "shop-orders") == [entry]
    ((_, landed),) = landings(ctx.lake, "shop-orders")
    assert (landed["got"], landed["manifest"]) == (1, entry.dataset_version)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (lambda b: b.replace(b"amount", b"total", 1), "lacks the field amount"),
        (lambda b: b.replace(b"status", b"Amount ", 1), "names a column twice: amount"),
        (lambda b: b.replace(b"status", b"status,amount", 1), "names a column twice: amount"),
        (lambda b: b"x" * 200_000, "lacks the field"),
        (lambda b: b.splitlines()[0] + b"\n", "holds no rows"),
        (lambda b: b"<html>no</html>", "lacks the field"),
    ],
)
def test_a_load_that_fails_its_check_is_kept_and_never_listed(shop, no_pause, change, said) -> None:
    ctx, bad = given(shop), change(shop.sample)
    with pytest.raises(ingest.Refused, match=said):
        ingest.load(ctx, SCOPE, client({PATH: bad}))
    assert (ctx.lake / "raw" / hashlib.sha256(bad).hexdigest()).is_file()
    assert store.newest_per_period(ctx.lake, "shop-orders") == []
    ((name, landed),) = landings(ctx.lake, "shop-orders")
    assert said in landed["problem"] and landed["manifest"] is None
    # Checked again from disk, it fails the same way.
    with pytest.raises(ValueError, match=said):
        ingest.reparse(ctx, name)


def test_a_value_that_starts_with_a_hash_is_no_remark(shop, no_pause) -> None:
    ctx, sent = given(shop), shop.sample.replace(b"\nA", b"\n#")
    assert ingest.load(ctx, SCOPE, client({PATH: sent})).records == 73
    with pytest.raises(ingest.Refused, match="does not read as csv"):
        ingest.load(ctx, SCOPE, client({PATH: sent + b"#5,2026-0"}))


def test_bytes_that_changed_on_disk_are_never_taken(shop, no_pause) -> None:
    """Neither by a check from disk, nor for the same file fetched again."""
    ctx, bad = given(shop), shop.sample.replace(b"amount", b"total", 1)
    with pytest.raises(ingest.Refused):
        ingest.load(ctx, SCOPE, client({PATH: bad}))
    ((name, _),) = landings(ctx.lake, "shop-orders")
    (ctx.lake / "raw" / hashlib.sha256(bad).hexdigest()).write_bytes(shop.sample)
    with pytest.raises(store.RawObjectCorrupt, match="holds other bytes"):
        ingest.reparse(ctx, name)
    with pytest.raises(ingest.Refused, match="holds other bytes"):
        ingest.load(ctx, SCOPE, client({PATH: bad}))
    assert store.newest_per_period(ctx.lake, "shop-orders") == []


def test_only_a_whole_load_of_the_source_is_checked_again(shop, no_pause) -> None:
    ctx = given(api(shop, next={"link": "next"}))
    with pytest.raises(FetchRefused):
        ingest.load(
            ctx, {"period": "snapshot"}, client({URL: page([1], next="?p=2"), f"{URL}?p=2": 503})
        )
    ((name, landed),) = landings(ctx.lake, "shop-orders")
    with pytest.raises(ValueError, match="did not fetch everything"):
        ingest.reparse(ctx, name)
    (ctx.lake / "landing/other.json").write_text(json.dumps({**landed, "fetched_all": True}))
    with pytest.raises(ValueError, match="no landed load named"):
        ingest.reparse(ctx, "../other")


def test_a_check_that_was_wrong_is_put_right_without_the_network(shop, no_pause) -> None:
    renamed = shop.sample.replace(b"amount", b"total", 1)
    with pytest.raises(ingest.Refused):
        ingest.load(given(shop), SCOPE, client({PATH: renamed}))
    ((name, _),) = landings(given(shop).lake, "shop-orders")
    shop.edit(
        "contracts/orders.odcs.yaml",
        lambda d: custom(columns(d)["amount"], "sourceField", "total"),
    )
    entry = ingest.reparse(given(shop), name)
    assert entry.records == 73
    with pytest.raises(ValueError, match="already accepted"):
        ingest.reparse(given(shop), name)


def test_a_load_that_lost_most_of_its_rows_waits_for_the_owner(shop, no_pause) -> None:
    ctx = given(shop)
    ingest.load(ctx, SCOPE, client({PATH: shop.sample}))
    less = b"\n".join(shop.sample.splitlines()[:20]) + b"\n"
    with pytest.raises(ingest.Refused, match="holds 19 rows and the accepted copy 73"):
        ingest.load(ctx, SCOPE, client({PATH: less}))
    name = list(landings(ctx.lake, "shop-orders"))[-1][0]
    entry = ingest.reparse(ctx, name, accept_drop="the shop closed for the month")
    assert store.newest_per_period(ctx.lake, "shop-orders") == [entry]


@pytest.fixture
def archive(shop):
    """A month's archive of two tables: `archive(orders, customers)`, by their numbers of rows."""

    def customers(d) -> None:
        d.update(id="customers")
        del d["description"]
        d["customProperties"][1]["value"] = "customers.csv"
        (table,) = d["schema"]
        table.update(name="customers", properties=table["properties"][:1])
        table.pop("quality", None)

    as_format(shop, member="orders.csv", zip=True)
    shop.write(
        "contracts/customers.odcs.yaml", (shop.root / "contracts/orders.odcs.yaml").read_text()
    )
    shop.edit("contracts/customers.odcs.yaml", customers)
    head, first = shop.sample.splitlines()[:2]
    columns = {"orders.csv": (head, first), "customers.csv": (b"order_id", b"A")}

    def sent(*rows: int) -> bytes:
        return zipped(
            {
                name: b"\n".join([top, *[row] * n])
                for (name, (top, row)), n in zip(columns.items(), rows, strict=True)
            }
        )

    return given(shop), sent


@pytest.mark.parametrize("older", [False, True])
def test_one_table_that_lost_most_of_its_rows_stops_the_load(archive, no_pause, older) -> None:
    ctx, sent = archive
    entry = ingest.load(ctx, SCOPE, client({PATH: sent(100, 100)}))
    assert (entry.records, entry.rows) == (200, {"customers": 100, "orders": 100})
    said = "1 rows of customers and the accepted copy 100"
    if older:  # its manifest tells no rows, only how large each file of the archive was
        (path,) = (ctx.lake / "manifests/shop-orders").glob("*.json")
        doc = json.loads(path.read_text())
        path.write_text(json.dumps({k: v for k, v in doc.items() if k not in ("rows", "records")}))
        said = "10 bytes of customers and the accepted copy 208"
    with pytest.raises(ingest.Refused, match=said):
        ingest.load(ctx, SCOPE, client({PATH: sent(100, 1)}))
    assert ingest.load(ctx, SCOPE, client({PATH: sent(90, 90)})).records == 180


def test_an_archive_that_unpacks_too_large_is_refused_first(shop, no_pause, monkeypatch) -> None:
    ctx = given(as_format(shop, member="orders.csv", zip=True))
    ctx = replace(ctx, source=ctx.source.model_copy(update={"max_bytes": 1000}))
    monkeypatch.setattr(formats, "_unpack", lambda *_: pytest.fail("it was unpacked"))
    with pytest.raises(ingest.Refused, match="unpacks to 20,001 bytes.*is 20,000"):
        ingest.load(ctx, SCOPE, client({PATH: zipped({"orders.csv": b"0" * 20_001})}))


@pytest.fixture
def twice(shop, no_pause):
    """A month loaded and loaded again."""
    ctx = given(shop)
    bodies = (shop.sample, shop.sample + b"\n")
    return ctx, *(ingest.load(ctx, SCOPE, client({PATH: body})) for body in bodies)


def test_a_rejected_file_gives_way_to_the_one_before_it(twice) -> None:
    ctx, first, second = twice
    with pytest.raises(ValueError, match="Say why"):
        store.decide(ctx.lake, "shop-orders", second.dataset_version, "reject", " ")
    store.decide(ctx.lake, "shop-orders", second.dataset_version, "reject", "a test file")
    assert store.newest_per_period(ctx.lake, "shop-orders") == [first]
    store.decide(ctx.lake, "shop-orders", second.dataset_version, "restore", "it was real")
    assert store.newest_per_period(ctx.lake, "shop-orders") == [second]


def test_what_was_set_aside_is_not_taken_in_again(twice, tmp_path, capsys) -> None:
    """A nightly run says so and does not fail: the owner has decided, and builds go on with the
    file before. Somebody who brings the file by hand is refused."""
    ctx, first, second = twice
    store.decide(ctx.lake, "shop-orders", second.dataset_version, "reject", "a test file")
    sent, march = store.read_raw(ctx.lake, second.raw_sha256), "/exports/orders-2026-03.csv"
    assert ingest.run(ctx, Asked(("2026-01",)), client({PATH: sent})) == 0
    said = capsys.readouterr().err
    assert "a test file" in said and f"--restore {second.dataset_version}" in said
    assert store.newest_per_period(ctx.lake, "shop-orders") == [first]
    file = tmp_path / "again.csv"
    file.write_bytes(sent)
    with pytest.raises(ingest.Refused, match="set aside as"):
        ingest.load_file(ctx, "2026-01", file)
    # The same bytes may be right for another month, and here once they are restored.
    assert ingest.load(ctx, {"period": "2026-03"}, client({march: sent})).records == 73
    store.decide(ctx.lake, "shop-orders", second.dataset_version, "restore", "it was real")
    assert ingest.load(ctx, SCOPE, client({PATH: sent})).records == 73


def test_a_past_moment_is_answered_with_what_was_held_then(twice) -> None:
    ctx, first, second = twice
    before = second.retrieved_at
    log = ctx.lake / "rejected" / "shop-orders.jsonl"
    store.decide(ctx.lake, "shop-orders", second.dataset_version, "reject", "a test file")
    later = json.loads(log.read_text()) | {"at": (before + timedelta(hours=1)).isoformat()}
    log.write_text(json.dumps(later) + "\n")

    def held(moment):
        return store.held_at(ctx.lake, "shop-orders", moment)

    assert held(first.retrieved_at - timedelta(seconds=1)) is None
    assert held(before) == second  # nobody had set it aside yet
    assert held(before + timedelta(hours=2)) == first


CHANGED = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)


@pytest.mark.parametrize(
    ("header", "want"),
    [("Tue, 03 Feb 2026 04:05:06 GMT", CHANGED), ("soon", None), (None, None)],
)
def test_when_the_publisher_changed_a_file_is_kept_with_it(shop, no_pause, header, want) -> None:
    def add(d) -> None:
        d["schema"][0]["properties"].append(
            {"name": "file_changed", "physicalType": "TIMESTAMPTZ", "logicalType": "timestamp",
             "description": "When the shop's server says it last changed the file.",
             "customProperties": [{"property": "sourceField", "value": "file:last_modified"}]}
        )  # fmt: skip

    shop.edit("contracts/orders.odcs.yaml", add)
    ctx = given(shop)
    headers = {} if header is None else {"Last-Modified": header}
    answer = httpx.Response(200, headers=headers, stream=httpx.ByteStream(shop.sample))
    entry = ingest.load(ctx, SCOPE, client({PATH: answer}))
    assert entry.last_modified == want
    ((name, landed),) = landings(ctx.lake, "shop-orders")
    assert landed["fetches"][0].get("last_modified") == (want and want.isoformat())
    ((path),) = (ctx.lake / "manifests" / "shop-orders").glob("*.json")
    assert ("last_modified" in path.read_text()) == (want is not None)
    with typed(ctx, entry) as con:
        told = con.execute("select distinct file_changed from staging.stg_orders").fetchall()
    assert told == [(want,)]


def test_a_load_is_typed_without_fetching_code(shop, tmp_path_factory, monkeypatch) -> None:
    ctx, home = given(shop), tmp_path_factory.mktemp("home")
    entry = ingest.load(ctx, SCOPE, client({PATH: shop.sample}))
    monkeypatch.setenv("HOME", str(home))  # where DuckDB would keep an extension it downloads
    with typed(ctx, entry) as con:
        assert con.execute("select current_setting('TimeZone')").fetchall() == [("UTC",)]
    assert not list(home.iterdir())


def test_terms_that_bar_a_copy_stop_every_way_in(shop, no_pause, tmp_path, capsys) -> None:
    ctx = given(shop)
    ingest.load(ctx, SCOPE, client({PATH: shop.sample}))
    terms = {"read_on": "2026-12-01", "may_store": False, "basis": ["The page: no copies."]}
    shop.edit("catalog/shop-orders.yaml", lambda d: d.update(terms=terms))
    seen, ctx = [], given(shop)
    ((name, _),) = landings(ctx.lake, "shop-orders")
    file = tmp_path / "orders.csv"
    file.write_bytes(shop.sample)
    for way_in in (
        lambda: ingest.run(ctx, Asked(("2026-01",)), client({PATH: shop.sample}, seen)),
        lambda: ingest.load(ctx, SCOPE, client({PATH: shop.sample}, seen)),
        lambda: ingest.reparse(ctx, name),
        lambda: ingest.load_file(ctx, "2026-01", file),
        lambda: ingest.listed(ctx, client({"/exports": b""}, seen)),
    ):
        with pytest.raises((ValueError, FetchRefused), match="do not allow a stored copy"):
            way_in()
    assert seen == []
    assert any(
        "a copy is in this lake" in line for line in status.lines(shop.project, date.today())
    )


# ------------------------------------------- a source read without a build


@pytest.fixture
def index(shop):
    """The sample as an index somebody reads the moment it is published: one row a day."""

    def contract(d) -> None:
        (table,) = d["schema"]
        table["properties"] = [
            {"name": "day", "physicalType": "DATE", "logicalType": "date", "required": True,
             "primaryKey": True, "primaryKeyPosition": 1, "description": "The day."},
            {"name": "value", "physicalType": "DOUBLE", "logicalType": "number", "required": True,
             "description": "The index."},
        ]  # fmt: skip
        table["quality"] = [
            {"name": name, "type": "sql", "query": query, "mustBe": 0, "severity": severity,
             "dimension": "accuracy", "description": "As it says."}
            for name, severity, query in (
                ("no_leap", "error", "select count(*) from {object} where value > 100"),
                ("open_days_only", "error",
                 "select count(*) from {object} where day not in (select day from {calendar})"),
                ("rarely_negative", "warning", "select count(*) from {object} where value < 0"),
            )
        ]  # fmt: skip

    for model in (shop.root / "contracts/models").iterdir():
        model.unlink()  # they take columns that this file has not
    (shop.root / "products/sales.odps.yaml").unlink()
    shop.edit("contracts/orders.odcs.yaml", contract)

    def catalog(d) -> None:
        d["endpoint_template"] = "https://example.com/index.csv"
        d["source"], d["judged"] = {"format": "csv", "period": "snapshot"}, True

    shop.edit("catalog/shop-orders.yaml", catalog)
    calendar = {"model": "open_days", "schema": "calendar", "columns": {"day": "DATE"}}
    shop.edit("covenant.yaml", lambda d: d.update(references={"calendar": calendar}))
    days = "\n".join(f"2026-01-{day:02}" for day in range(1, 20))
    return shop.write("transform/seeds/open_days.csv", f"day\n{days}\n")


def test_a_judged_load_keeps_its_contract_or_is_refused(index, no_pause) -> None:
    ctx = given(index)

    def load(*rows: str):
        text = "\n".join(["day,value", *rows]) + "\n"
        answers = client({"/index.csv": text.encode()})
        return ingest.load(ctx, {"period": "snapshot"}, answers)

    good = load("2026-01-01,1.5", "2026-01-02,-3")  # a warning stops nothing
    with typed(ctx, good) as con:
        rows = con.execute("select day, value from staging.stg_orders order by 1").fetchall()
    assert rows == [(date(2026, 1, 1), 1.5), (date(2026, 1, 2), -3.0)]
    for row, broken in (
        ("2026-01-03,101", "orders.no_leap"),
        ("2026-01-25,1", "orders.open_days_only"),
        ("2026-01-02,1", "orders.unique_key"),
        ("2026-01-03,", "orders.values_are_read, orders.not_null_value"),
        ("2026-01-03,x", "orders.values_are_read, orders.not_null_value"),
    ):
        with pytest.raises(ingest.Refused, match=f"it breaks its contract: {broken} "):
            load("2026-01-01,1.5", "2026-01-02,-3", row)
    with pytest.raises(ingest.Refused, match="ends before the accepted copy does"):
        load("2026-01-01,1.5")
    name = list(landings(ctx.lake, "shop-orders"))[-1][0]
    older = ingest.reparse(ctx, name, accept_drop="the last day was withdrawn")
    assert store.newest_per_period(ctx.lake, "shop-orders") == [older]


@pytest.mark.parametrize("period", ["snapshot", "month"])
def test_a_judged_copy_that_ends_too_early_is_refused(index, no_pause, period) -> None:
    """Whatever else is in the key, and whichever period was loaded in between."""

    def contract(d) -> None:
        table = d["schema"][0]
        series = {"name": "series", "physicalType": "VARCHAR", "logicalType": "string"}
        series |= {"required": True, "primaryKey": True, "primaryKeyPosition": 2}
        table["properties"].append(series | {"description": "Which index."})
        table["quality"] = []

    index.edit("contracts/orders.odcs.yaml", contract)

    def catalog(d) -> None:
        d["endpoint_template"] = "https://example.com/index-{period}.csv"
        d["source"] = {"format": "csv", "period": period, "since": "2026-01-01"}

    index.edit("catalog/shop-orders.yaml", catalog)
    ctx, name = given(index), "snapshot" if period == "snapshot" else "2026-01"

    def load(name, month, last):
        rows = [f"2026-{month}-{day:02},1,{s}" for day in range(1, last + 1) for s in "ab"]
        body = "\n".join(["day,value,series", *rows]).encode()
        return ingest.load(ctx, {"period": name}, client({f"/index-{name}.csv": body}))

    load(name, "01", 10)
    if period == "month":
        load("2026-02", "02", 10)
    with pytest.raises(ingest.Refused, match="ends before the accepted copy does"):
        load(name, "01", 8)
    assert load(name, "01", 10).records == 20  # January is not held to where February ends


def test_a_judged_source_without_a_day_to_judge_by_is_refused(index, no_pause) -> None:
    def contract(d) -> None:
        for column in d["schema"][0]["properties"]:
            column.pop("primaryKey", None), column.pop("primaryKeyPosition", None)

    index.edit("contracts/orders.odcs.yaml", contract)
    answers = client({"/index.csv": b"day,value\n2026-01-01,1\n"})
    with pytest.raises(ingest.Refused, match="has a DATE or TIMESTAMP in its key"):
        ingest.load(given(index), {"period": "snapshot"}, answers)
    (said,) = never_read(load_catalog(index.project), index.tables)  # so `covenant check` says it
    assert said.startswith("shop-orders is judged: true")


def test_a_rule_of_a_judged_load_reads_its_tables_and_the_seeds_alone(index, no_pause) -> None:
    def contract(d) -> None:
        rule = d["schema"][0]["quality"][0]
        rule["query"] = (
            f"select count(*) from {{object}} semi join read_text('{__file__}') on false"
        )

    index.edit("contracts/orders.odcs.yaml", contract)
    answers = client({"/index.csv": b"day,value\n2026-01-01,1\n"})
    with pytest.raises(ingest.Refused, match=r"no_leap cannot be asked .*PermissionException"):
        ingest.load(given(index), {"period": "snapshot"}, answers)


def test_a_load_taken_later_was_not_held_before_that(index, no_pause) -> None:
    ctx, scope = given(index), {"period": "snapshot"}
    first = ingest.load(ctx, scope, client({"/index.csv": b"day,value\n2026-01-01,1\n"}))
    with pytest.raises(ingest.Refused, match="no_leap"):
        ingest.load(ctx, scope, client({"/index.csv": b"day,value\n2026-01-02,101\n"}))
    refused_at = datetime.now(UTC)
    index.edit("contracts/orders.odcs.yaml", lambda d: d["schema"][0].update(quality=[]))
    name = list(landings(ctx.lake, "shop-orders"))[-1][0]
    second = ingest.reparse(given(index), name)
    assert second.retrieved_at < refused_at < second.accepted_at
    assert store.held_at(ctx.lake, "shop-orders", refused_at) == first
    assert store.held_at(ctx.lake, "shop-orders", datetime.now(UTC)) == second


def test_a_judged_load_finds_its_seed_where_dbt_does(index, no_pause) -> None:
    transform = index.root / "transform"
    (transform / "seeds/open_days.csv").rename(transform / "models/open_days.csv")
    answers = client({"/index.csv": b"day,value\n2026-01-25,1\n"})
    with pytest.raises(ingest.Refused, match="open_days_only cannot be asked"):
        ingest.load(given(index), {"period": "snapshot"}, answers)
    index.edit("transform/dbt_project.yml", lambda d: d.update({"seed-paths": ["models"]}))
    with pytest.raises(ingest.Refused, match="it breaks its contract: orders.open_days_only"):
        ingest.load(given(index), {"period": "snapshot"}, answers)


def test_a_rule_one_load_cannot_answer_is_named(index, no_pause) -> None:
    elsewhere = "select count(*) from {object} where day in (select ordered_on from {int_orders})"
    index.edit(
        "contracts/orders.odcs.yaml", lambda d: d["schema"][0]["quality"][0].update(query=elsewhere)
    )
    answers = client({"/index.csv": b"day,value\n2026-01-01,1\n"})
    with pytest.raises(ingest.Refused, match="orders.no_leap cannot be asked of one load"):
        ingest.load(given(index), {"period": "snapshot"}, answers)


def test_a_file_fetched_by_hand_passes_the_same_check(shop, tmp_path) -> None:
    ctx, good, bad = given(shop), tmp_path / "good.csv", tmp_path / "bad.csv"
    good.write_bytes(shop.sample)
    bad.write_bytes(b"a,b\n1,2\n")
    with pytest.raises(ingest.Refused, match="lacks the field"):
        ingest.load_file(ctx, "2026-01", bad)
    entry = ingest.load_file(ctx, "2026-01", good)
    assert entry.records == 73
    ((name, _), (_, landed)) = landings(ctx.lake, "shop-orders")
    assert landed["scope"]["by_hand"] == "good.csv"
    # Wherever the file is named, it says that somebody loaded it: the publisher sent nothing.
    assert store.newest_per_period(ctx.lake, "shop-orders") == [entry]
    assert entry.model_dump(mode="json")["by_hand"] == "good.csv"
    assert "1 load(s) by hand" in status.lines(shop.project, date(2026, 2, 1))[0]
    # A project may want none, neither a new one nor one that was refused.
    shop.edit("covenant.yaml", lambda d: d.update(ingest={"by_hand": "refuse"}))
    for way_in in (
        lambda: ingest.load_file(given(shop), "2026-01", good),
        lambda: ingest.reparse(given(shop), name),
    ):
        with pytest.raises(ValueError, match="lets no file in by hand"):
            way_in()


@pytest.mark.parametrize(
    ("kind", "period", "said"),
    [
        ("month", "2026-1", "not a month"),
        ("month", "2026-13", "not a month"),
        ("month", "January", "not a month"),
        ("day", "2026-01", "not a day"),
        ("snapshot", "2026-01", "held as snapshot"),
        ("item", "../x", "not a period"),
    ],
)
def test_a_name_that_is_no_period_is_refused_both_ways_in(shop, tmp_path, kind, period, said):
    settings = {"format": "csv", "period": kind, "since": "2026-01-01"}
    shop.edit("catalog/shop-orders.yaml", lambda d: d.update(source=settings))
    ctx, file, seen = given(shop), tmp_path / "orders.csv", []
    file.write_bytes(shop.sample)
    with pytest.raises(ValueError, match=said):
        ingest.load_file(ctx, period, file)
    with pytest.raises(ValueError, match=said):
        ingest.run(ctx, Asked((period,)), client({}, seen))
    assert seen == [] and list(landings(ctx.lake, "shop-orders")) == []


# ------------------------------------------------------------------- the formats


def zipped(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return out.getvalue()


def as_format(shop, member="file", **settings):
    shop.edit("catalog/shop-orders.yaml", lambda d: d["source"].update(settings))
    entry = {"property": "member", "value": member}
    shop.edit("contracts/orders.odcs.yaml", lambda d: d["customProperties"].__setitem__(1, entry))
    return shop


@pytest.mark.parametrize("kind", ["tsv", "zip", "json", "jsonl", "parquet"])
def test_every_format_gives_the_same_rows(shop, no_pause, tmp_path, kind) -> None:
    sample = shop.sample
    if kind == "tsv":
        as_format(shop, format="tsv")
        raw = sample.replace(b",", b"\t")
    elif kind == "zip":
        as_format(shop, member="orders.csv", zip=True)
        raw = zipped({"export/orders.csv": sample})
    else:
        as_format(shop, member="." if kind == "json" else "file", format=kind)
        path, out = tmp_path / "in.csv", tmp_path / "out"
        path.write_bytes(sample)
        how = {"json": "FORMAT json, ARRAY true", "jsonl": "FORMAT json"}
        copy = how.get(kind, "FORMAT parquet")
        duckdb.sql(f"COPY (FROM read_csv('{path}')) TO '{out}' ({copy})")
        raw = out.read_bytes()
    ctx = given(shop)
    entry = ingest.load(ctx, SCOPE, client({PATH: raw}))
    assert entry.records == 73
    # A build and a tool read it back by the settings it was accepted with.
    with typed(ctx, entry) as con:
        (rows,) = con.execute("select count(*), sum(amount) from staging.stg_orders").fetchall()
    assert rows == (
        73,
        sum(Decimal(line.split(b",")[3].decode()) for line in sample.splitlines()[1:]),
    )


def test_a_number_inside_json_keeps_its_digits_and_stays_a_number(shop, no_pause) -> None:
    """From the page through staging: what a nested value holds is JSON, with each number as the
    publisher wrote it, and a text of digits still a text."""
    as_format(shop, member=".", format="json")
    shop.edit(
        "contracts/orders.odcs.yaml",
        lambda d: columns(d)["status"].update(logicalType="string", physicalType="VARCHAR"),
    )
    nested = (
        '{"price": 1.50, "id": 12345678901234567890, "tiny": 1e-7, "code": "007", "caf\u00e9": '
        '[2, true, null, {"b": -0.0, "a": "say \\"1\\""}], "none": {}}'
    )
    rest = '"order_date": "2026-01-02", "updated_at": "2026-01-02 10:00:00"'
    raw = f'[{{"order_id": 7, "amount": 1.10, "status": {nested}, {rest}}}]'.encode()
    ctx = given(shop)
    entry = ingest.load(ctx, SCOPE, client({PATH: raw}))
    with typed(ctx, entry) as con:
        ((order, amount, held),) = con.execute(
            "select order_id, amount, status from staging.stg_orders"
        ).fetchall()
        kinds = "select json_type(?, '$.price'), json_type(?, '$.code')"
        assert con.execute(kinds, [held, held]).fetchall() == [("DOUBLE", "VARCHAR")]
    assert (order, amount) == ("7", Decimal("1.10"))
    assert held == (
        '{"caf\u00e9": [2, true, null, {"a": "say \\"1\\"", "b": -0.0}], "code": "007", '
        '"id": 12345678901234567890, "none": {}, "price": 1.50, "tiny": 1e-7}'
    )
    assert json.loads(held) == json.loads(nested)


def test_a_number_inside_json_is_read_exactly_as_a_decimal_and_not_as_a_text() -> None:
    """What docs/sources.md says of the two ways to take it out."""
    held = '{"price": 12345678901234567.89}'
    ways = """select $1::json ->> 'price', from_json($1, '{"price": "DECIMAL(19, 2)"}').price"""
    assert duckdb.execute(ways, [held]).fetchall() == [
        ("12345678901234568.0", Decimal("12345678901234567.89"))
    ]


def test_a_file_that_is_not_quite_a_table_is_put_in_order(shop, no_pause) -> None:
    settings = {"delimiter": "|", "quoted": False, "encoding": "latin-1", "skip_lines": 1}
    settings |= {"row_count_line": "Rows ([0-9]+)?", "text_field": "status"}
    as_format(shop, member="orders.csv", zip=True, one_table=True, **settings)
    ctx = given(shop)

    def file(said=2, name="jan-2026.txt", more=()):
        lines = ["Export of the shop", "order_id|order_date|status|amount|updated_at"]
        lines += ["A1|2026-01-02|caf\u00e9 | bar|1.10|2026-01-02 10:00:00"]
        lines += ["A2\0|2026-01-02|placed|2.20|2026-01-02 11:00:00", *more]
        lines += [f"Rows {said}", "Not a row"]
        return zipped({name: "\r\n".join(lines).encode("latin-1")})

    entry = ingest.load(ctx, SCOPE, client({PATH: file()}))
    with typed(ctx, entry) as con:
        rows = con.execute("select order_id, status, amount from staging.stg_orders").fetchall()
    assert [(a, " ".join(b.split()), str(c)) for a, b, c in rows] == [
        ("A1", "caf\u00e9 bar", "1.10"),
        ("A2", "placed", "2.20"),
    ]
    assert (ctx.lake / "raw" / entry.raw_sha256).read_bytes()[:2] == b"PK"  # kept as sent
    for raw, why in (
        (file(said=3), "it has 2 rows and says it has 3"),
        (file(more=["Rows 2"]), "does not say how many rows"),
        (file(said=""), "gives no number"),
    ):
        with pytest.raises(ingest.Refused, match=why):
            ingest.load(ctx, SCOPE, client({PATH: raw}))


def test_only_the_file_being_read_is_unpacked(shop, no_pause, tmp_path) -> None:
    """Every quarter of one source, unpacked at once, took 14 GB of disk."""
    ctx = given(as_format(shop, member="orders.csv", zip=True))
    for month in ("2026-01", "2026-02", "2026-03"):
        answers = client({f"/exports/orders-{month}.csv": zipped({"orders.csv": shop.sample})})
        ingest.load(ctx, {"period": month}, answers)
    (table,), folder = ctx.tables, tmp_path / "unpacked"
    folder.mkdir()
    held = store.newest_per_period(ctx.lake, "shop-orders")
    with duckdb.connect() as con:
        read = batches(con, ctx.lake, ctx.source, held, wanted(table), folder)
        there = [(batch.num_rows, len(list(folder.iterdir()))) for batch in read]
    assert there == [(73, 1)] * 3 and list(folder.iterdir()) == []


def test_one_table_means_one(shop, no_pause) -> None:
    as_format(shop, member="orders.csv", zip=True, one_table=True)
    two = zipped({"a.csv": shop.sample, "b.csv": shop.sample})
    with pytest.raises(ingest.Refused, match="holds 2 files, not one"):
        ingest.load(given(shop), SCOPE, client({PATH: two}))


@pytest.mark.parametrize("checksum", [False, True])
def test_a_spoiled_archive_stops_nothing_else_and_is_fetched_again(
    shop, no_pause, checksum
) -> None:
    ctx = given(as_format(shop, member="orders.csv", zip=True))
    whole = zipped({"orders.csv": shop.sample})
    here = len(whole) // 2
    part = zlib.crc32(shop.sample).to_bytes(4, "little") if checksum else whole[here : here + 8]
    spoiled = whole.replace(part, bytes(byte ^ 255 for byte in part))
    answers = {PATH: spoiled, PATH.replace("01.csv", "02.csv"): whole}
    assert ingest.run(ctx, Asked(("2026-01", "2026-02")), client(answers)) == 1
    assert [e.period for e in store.newest_per_period(ctx.lake, "shop-orders")] == ["2026-02"]
    (_, landed), _ = landings(ctx.lake, "shop-orders")
    assert "orders.csv does not unpack" in landed["problem"]
    assert ingest.run(ctx, Asked(("2026-01",)), client({PATH: whole})) == 0


def test_a_moment_is_read_in_utc_on_every_machine(shop, no_pause, tmp_path) -> None:
    as_format(shop, format="parquet")
    columns = "order_id, order_date, status, amount, timestamptz '2026-01-02 02:00Z' as updated_at"
    source, out = tmp_path / "in.csv", tmp_path / "out"
    source.write_bytes(shop.sample)
    duckdb.sql(f"COPY (SELECT {columns} FROM read_csv('{source}')) TO '{out}' (FORMAT parquet)")
    ctx = given(shop)
    entry = ingest.load(ctx, SCOPE, client({PATH: out.read_bytes()}))
    (table,) = ctx.tables
    with duckdb.connect(config={"TimeZone": "America/New_York"}) as con:
        read = list(batches(con, ctx.lake, ctx.source, [entry], wanted(table), tmp_path))
    assert read[0].column("updated_at")[0].as_py() == "2026-01-02 02:00:00+00"
    with typed(ctx, entry) as con:
        assert con.execute("select current_setting('TimeZone')").fetchall() == [("UTC",)]


@pytest.mark.parametrize(
    ("settings", "said"),
    [
        ({"one_table": True}, "only for an archive"),
        ({"text_field": "status"}, "only with quoted: false"),
        ({"row_count_line": "Rows", "quoted": False}, "no group for the number"),
        ({"format": "jsonl", "text_field": "status"}, "only for csv and tsv"),
        ({"encoding": "latin-one"}, "no encoding is named latin-one"),
    ],
)
def test_settings_that_say_nothing_are_refused(settings, said) -> None:
    with pytest.raises(ValueError, match=said):
        Format(**{"format": "csv", **settings})


def test_a_json_field_no_record_has_is_missing_and_one_some_lack_is_not(shop, no_pause) -> None:
    api(shop)
    body = json.loads(page([1, 2]))
    del body["data"]["items"][0]["status"]
    scope = {"period": "snapshot"}
    answer = {"/v1/orders": json.dumps(body).encode()}
    assert ingest.load(given(shop), scope, client(answer)).records == 2
    del body["data"]["items"][1]["status"]
    answer = {"/v1/orders": json.dumps(body).encode()}
    with pytest.raises(ingest.Refused, match="no record has status"):
        ingest.load(given(shop), scope, client(answer))


# ----------------------------------------------------------------------- paging


URL = "https://example.com/v1/orders"


@pytest.mark.parametrize(
    ("settings", "answers"),
    [
        (
            {"next": {"link": "next"}},
            {URL: page([1, 2], next=f"{URL}?p=2"), f"{URL}?p=2": page([3])},
        ),
        (
            {"next": {"cursor": "token", "parameter": "after"}},
            {URL: page([1, 2], token="x y"), f"{URL}?after=x+y": page([3], token=None)},
        ),
        (
            {"next": {"offset": "skip", "limit": "top", "size": 2}},
            {f"{URL}?skip=0&top=2": page([1, 2]), f"{URL}?skip=2&top=2": page([3]),
             f"{URL}?skip=3&top=2": page([])},
        ),
        (  # the publisher gives two at most, whatever is asked, and says how many there are
            {"next": {"offset": "skip", "limit": "top", "size": 9},
             "total": "n", "total_of": "load"},
            {f"{URL}?skip=0&top=9": page([1, 2], n=3), f"{URL}?skip=2&top=9": page([3], n=3)},
        ),
        (  # a cursor by a name that keys have too
            {"next": {"cursor": "then", "parameter": "token"}},
            {URL: page([1], then="b"), f"{URL}?token=b": page([2], then="c"),
             f"{URL}?token=c": page([3])},
        ),
    ],
    ids=["link", "cursor", "offset", "offset_capped", "cursor_like_a_key"],
)  # fmt: skip
def test_every_page_is_read_and_kept(shop, no_pause, settings, answers) -> None:
    ctx = given(api(shop, **settings))
    entry = ingest.load(ctx, {"period": "snapshot"}, client(answers))
    assert (entry.records, len(entry.pages)) == (3, len(answers))
    assert all((ctx.lake / "raw" / p.raw_sha256).is_file() for p in entry.pages)


@pytest.mark.parametrize("body", [{"error": "timeout"}, {"data": {"items": None}}])
@pytest.mark.parametrize(
    ("following", "second"),
    [({"link": "next"}, "?p=2"), ({"offset": "skip", "limit": "top", "size": 1}, "?skip=1&top=1")],
    ids=["link", "offset"],
)
def test_a_page_without_its_list_is_no_last_page(shop, no_pause, body, following, second) -> None:
    api(shop, next=following)
    first = page([1], next=second)
    answers = {f"{URL}{second}": json.dumps(body).encode(), "/v1/orders": first}
    with pytest.raises(ingest.Refused, match=r"page 2 of 2 has no list at data\.items"):
        ingest.load(given(shop), {"period": "snapshot"}, client(answers))
    # Unless its source says that the last one may be so.
    api(shop, next=following, last_page_may_lack_list=True)
    assert ingest.load(given(shop), {"period": "snapshot"}, client(answers)).records == 1


@pytest.mark.parametrize(
    ("body", "member", "said"),
    [
        ([], "data.items", "not an object, so it has no data.items"),
        ("busy", "data.items", "not an object, so it has no data.items"),
        (None, "data.items", "not an object, so it has no data.items"),
        (None, ".", "not a list of objects"),
        ({}, ".", "not a list of objects"),
        ({"data": 3}, "data", "not a list of objects"),
    ],
)
def test_a_page_of_another_shape_is_not_read_as_empty(body, member, said) -> None:
    with pytest.raises(formats.Unreadable, match=said):
        formats.records(body, member)


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (b"[" * 200_000, "nested too deep"),
        (page([1], next="?p=\x00"), "InvalidURL"),
    ],
)
def test_an_answer_no_check_foresaw_is_a_load_refused(shop, no_pause, answer, said) -> None:
    ctx = given(api(shop, next={"link": "next"}))
    assert ingest.run(ctx, Asked(), client({"/v1/orders": answer})) == 1
    ((_, landed),) = landings(ctx.lake, "shop-orders")
    assert said in landed["problem"]


def test_a_next_page_already_read_ends_the_load(shop, no_pause) -> None:
    ctx = given(api(shop, next={"link": "next"}))
    with pytest.raises(ingest.Refused, match="one already read"):
        ingest.load(ctx, {"period": "snapshot"}, client({URL: page([1], next=URL)}))


@pytest.mark.parametrize(("said", "fails"), [(2, False), (3, True), (None, True)])
def test_the_publishers_own_count_is_checked(shop, no_pause, said, fails) -> None:
    ctx = given(api(shop, total="count"))
    answer = client({URL: page([1, 2], count=said)})
    if not fails:
        assert ingest.load(ctx, {"period": "snapshot"}, answer).records == 2
        return
    with pytest.raises(ingest.Refused, match="count says"):
        ingest.load(ctx, {"period": "snapshot"}, answer)


@pytest.mark.parametrize(
    ("counts", "said"),
    [((3, 3), None), ((3, None), None), ((9, 3), "says 9"), ((3, 9), "says 9"),
     ((None, None), "says nothing")],
)  # fmt: skip
def test_the_count_of_a_whole_load_is_checked_wherever_it_stands(
    shop, no_pause, counts, said
) -> None:
    ctx = given(api(shop, next={"link": "next"}, total="count", total_of="load"))
    first, last = counts
    pages = {URL: page([1, 2], count=first, next="?p=2"), f"{URL}?p=2": page([3], count=last)}
    if said is None:
        assert ingest.load(ctx, {"period": "snapshot"}, client(pages)).records == 3
        return
    with pytest.raises(ingest.Refused, match=f"count {said} and the load has 3"):
        ingest.load(ctx, {"period": "snapshot"}, client(pages))


def holds_no_key(lake, printed, echo: bytes = b"") -> None:
    """KEY is in no file of the lake but the answer that repeats it, and was not printed."""
    kept = lake / "raw" / hashlib.sha256(echo).hexdigest()
    for path in lake.rglob("*"):
        if path.is_file() and path != kept:
            assert KEY.encode() not in path.read_bytes(), path
    assert KEY not in printed.out + printed.err


@pytest.fixture
def told_all(caplog):
    """Every log line a project that sets logging to INFO gets."""
    caplog.set_level(logging.INFO)
    return caplog


@pytest.mark.parametrize("name", ["api_key", "appid", "UserID"])
def test_a_key_is_sent_and_never_recorded(shop, no_pause, capsys, told_all, name) -> None:
    """Neither ours, from the environment, nor the publisher's echo of it in a next link."""
    api(shop, next={"link": "next"}, query_env={name: "SHOP_KEY"})
    with pytest.raises(ValueError, match="needs SHOP_KEY in the environment"):
        ingest.load(given(shop), {"period": "snapshot"}, client({}))
    seen: list[httpx.Request] = []
    # The echo comes under a name of the publisher's too.
    first = page([1], next=f"{URL}?p=2&{name}={KEY}&registrationkey={KEY}")
    answers = {f"{URL}?{name}={KEY}": first, f"{URL}?p=2&{name}={KEY}": page([2])}
    ctx = given(shop, SHOP_KEY=KEY)
    ingest.load(ctx, {"period": "snapshot"}, client(answers, seen))
    assert all(r.url.params[name] == KEY for r in seen) and len(seen) == 2
    holds_no_key(ctx.lake, capsys.readouterr(), first)
    assert KEY not in told_all.text


def test_a_program_that_turns_every_logger_up_still_logs_no_key(shop, no_pause, caplog) -> None:
    api(shop, query_env={"appid": "SHOP_KEY"})
    before = {name: logging.getLogger(name).level for name in fetch.WRITE_ADDRESSES}
    try:
        for name in before:
            logging.getLogger(name).setLevel(logging.DEBUG)
        with caplog.at_level(logging.DEBUG):
            answers = {f"{URL}?appid={KEY}": page([1])}
            ingest.load(given(shop, SHOP_KEY=KEY), {"period": "snapshot"}, client(answers))
            # What the layer below says of an answer that sends the reader on.
            logging.getLogger("httpcore.http11").debug("%r", [(b"Location", f"{URL}?k={KEY}")])
    finally:
        for name, level in before.items():
            logging.getLogger(name).setLevel(level)
    assert f"GET {URL}?... " in caplog.text and f"'{URL}?...'" in caplog.text
    assert KEY not in caplog.text


def test_every_logger_that_writes_addresses_is_known() -> None:
    """A new version of these packages may name another."""
    found = set()
    for package in ("httpx", "httpcore", "httpx2", "httpcore2"):
        folder = Path(importlib.util.find_spec(package).origin).parent
        for path in folder.rglob("*.py"):
            found |= set(re.findall(r"""getLogger\(["']([\w.]+)""", path.read_text()))
    assert found and found <= set(fetch.WRITE_ADDRESSES)


@pytest.mark.parametrize(("header", "sent"), [("X-Client", KEY), ("Authorization", f"Token {KEY}")])
@pytest.mark.parametrize(
    ("link", "said"),
    [
        ("?p=2&user_key={}", "answered 500"),
        ("/{}/2", "repeats the key"),
        ("?q=a%20{}", "already read"),
    ],
)
def test_a_header_key_a_link_repeats_is_not_recorded(
    shop, no_pause, capsys, header, sent, link, said
) -> None:
    api(shop, next={"link": "next"}, headers_env={header: "SHOP_KEY"})
    first = page([1], next=f"{URL}{link.format(KEY)}")
    ctx, seen = given(shop, SHOP_KEY=sent), list[httpx.Request]()
    answers = {URL: first, f"{URL}?p=2": 500}
    with pytest.raises((FetchRefused, ingest.Refused)) as refused:
        ingest.load(ctx, {"period": "snapshot"}, client(answers, seen))
    assert said in str(refused.value)
    assert all(r.headers[header] == sent and KEY not in str(r.url) for r in seen)
    print(refused.value, *status.lines(shop.project, date(2026, 2, 1)))
    holds_no_key(ctx.lake, capsys.readouterr(), first)


@pytest.mark.parametrize("key", ["inv+ented/0123456789+ab==", "a%41b%2Bcdefgh", "abc123"])
@pytest.mark.parametrize("encoded", [0, 1, 2, 3])
@pytest.mark.parametrize("link", ["?p=2&user_key={}", "?p=2&next=v1.{}.x", "/{}/2"])
def test_a_key_is_known_however_a_link_spells_it(
    shop, no_pause, capsys, key, encoded, link
) -> None:
    api(shop, next={"link": "next"}, headers_env={"X-Client": "SHOP_KEY"})
    said = key
    for _ in range(encoded):
        said = quote(said, safe="")
    first = page([1], next=f"{URL}{link.format(said)}")
    ctx, seen = given(shop, SHOP_KEY=key), list[httpx.Request]()
    with pytest.raises((FetchRefused, ingest.Refused)) as refused:
        ingest.load(ctx, {"period": "snapshot"}, client({URL: first, f"{URL}?p=2": 500}, seen))
    printed = capsys.readouterr()
    kept = ctx.lake / "raw" / hashlib.sha256(first).hexdigest()
    texts = [p.read_text() for p in ctx.lake.rglob("*") if p.is_file() and p != kept]
    texts += [printed.out, printed.err, str(refused.value), *(str(r.url) for r in seen)]
    assert not [text for text in texts if key in text or said in text]


@pytest.mark.parametrize(
    "asked",
    [
        {"headers": {"X-Auth-Version": "2"}},
        {"headers": {"X-Author": "orders"}},
        {"headers": {"X-Auth-Version": "2026-01-01"}},
        {"headers_env": {"X-Page-Format": "SHOP_FORMAT"}},
    ],
    ids=str,
)
def test_a_header_that_is_no_key_takes_nothing_from_a_link(shop, no_pause, asked) -> None:
    api(shop, next={"link": "next"}, query_env={"appid": "SHOP_KEY"}, **asked)
    ctx = given(shop, SHOP_KEY=KEY, SHOP_FORMAT="2")
    later = "/2/orders?page=2&list=orders&since=2026-01-01"
    first = page([1], next=f"{URL}{later}")
    answers = {f"{URL}?appid={KEY}": first, f"{URL}{later}&appid={KEY}": page([2])}
    assert ingest.load(ctx, {"period": "snapshot"}, client(answers)).records == 2


def test_an_index_page_lists_the_files(shop, no_pause, capsys) -> None:
    def index(d):
        d["endpoint_template"] = "https://example.com/files"
        d["source"] = {"format": "csv", "period": "item", "index_pattern": r"o-\d+\.csv"}

    shop.edit("catalog/shop-orders.yaml", index)
    html = b'<a href="/d/o-1.csv">1</a> <a href=\'/d/o-2.csv\'>2</a> <a href="/d/x.csv">x</a>'
    answers = {"/files": html, "/d/o-1.csv": shop.sample}
    ctx = given(shop)
    names = ingest.listed(ctx, client(answers))
    assert names == ["o-1.csv", "o-2.csv"]
    ingest.load(ctx, {"period": "o-1.csv"}, client(answers))
    assert ingest.not_held(ctx, names) == ["o-2.csv"]
    # A name no load can be held under is refused, and the files beside it are not.
    odd = {**answers, "/files": html + b"<a href='/d/o-3%20.csv'>", "/d/o-2.csv": shop.sample}
    shop.edit("catalog/shop-orders.yaml", lambda d: d["source"].update(index_pattern="o-.*[.]csv"))
    ctx = given(shop)
    assert ingest.run_new(ctx, Asked(), client(odd)) == 1
    assert "'o-3%20.csv' is not a period" in capsys.readouterr().err
    assert ingest.not_held(ctx, names) == []
    assert ingest.run_new(ctx, Asked(), client(odd)) == 1
    assert ingest.run_new(ctx, Asked(), client(answers)) == 0
    assert "holds every file" in capsys.readouterr().out
    # A link may stand without quotes, twice, or with a query.
    more = b"<a href=/d/o-3.csv?v=2>3</a> <a href='/d/o-3.csv?v=2#top'>3</a>"
    assert ingest.listed(ctx, client({"/files": html + more})) == [*names, "o-3.csv"]
    off = html.replace(b"/d/o-1", b"https://elsewhere.example/o-1")
    for page_sent, said in (
        (off, "off the catalog host"),
        (html + b"<a href='/e/o-2.csv'>", "o-2.csv twice"),
        # Another layout, or a page that says the site is down, is not a list of no files.
        (html.replace(b"o-", b"orders-"), "has 3 links and none to a file"),
        (b"Back soon.", "has 0 links and none to a file"),
    ):
        with pytest.raises(ValueError, match=said):
            ingest.listed(ctx, client({"/files": page_sent}))


# ---------------------------------------------------------------------- periods


def test_periods_run_from_the_first_to_the_last_that_ended() -> None:
    assert periods.between("month", date(2025, 11, 9), date(2026, 1, 30)) == ["2025-11", "2025-12"]
    assert periods.between("year", date(2024, 5, 1), date(2025, 12, 31)) == ["2024", "2025"]
    assert periods.between("day", date(2026, 2, 28), date(2026, 3, 1)) == [
        "2026-02-28",
        "2026-03-01",
    ]
    filled = periods.fill("https://x.org/{period}?a={start}&b={end}", "month", "2026-02")
    assert filled == "https://x.org/2026-02?a=2026-02-01&b=2026-02-28"
    for kind, period in (("month", "2026-13"), ("month", "2026"), ("item", "../x")):
        with pytest.raises(ValueError, match="is not a"):
            periods.fill("https://x.org/{period}", kind, period)


def test_a_run_asks_for_what_is_missing_only(shop, no_pause) -> None:
    ctx = given(shop)
    assert periods.missing(ctx, date(2026, 3, 31)) == ["2026-01", "2026-02"]  # settles a day
    ingest.load(ctx, SCOPE, client({PATH: shop.sample}))
    assert periods.missing(ctx, date(2026, 4, 2)) == ["2026-02", "2026-03"]
    asked = Asked(start=date(2026, 1, 15), end=date(2026, 2, 3))
    assert periods.jobs(ctx, asked) == [{"period": "2026-01"}, {"period": "2026-02"}]


def test_a_period_loaded_before_it_was_over_is_asked_for_again(shop, no_pause) -> None:
    ctx = given(shop)
    entry = ingest.load(ctx, SCOPE, client({PATH: shop.sample}))
    (ctx.lake / f"manifests/shop-orders/{entry.dataset_version}.json").unlink()
    for fetched, want in (
        (datetime(2026, 1, 31, 23, 59, tzinfo=UTC), ["2026-01"]),
        # Over by UTC, whatever day it is on the machine.
        (datetime(2026, 1, 31, 20, tzinfo=timezone(timedelta(hours=-4))), []),
    ):
        moved = {"retrieved_at": fetched, "dataset_version": store.new_version(fetched)}
        store.save_manifest(ctx.lake, "shop-orders", entry.model_copy(update=moved))
        assert periods.missing(ctx, date(2026, 2, 10)) == want


def test_since_looks_no_further_back(shop, no_pause, monkeypatch, capsys) -> None:
    monkeypatch.setattr(periods, "today", lambda: date(2026, 4, 2))
    ctx, march = given(shop), {"/exports/orders-2026-03.csv": shop.sample}
    assert periods.jobs(ctx, Asked(since=date(2026, 3, 20))) == [{"period": "2026-03"}]
    ingest.run(ctx, Asked(since=date(2026, 3, 20)), client(march))
    monkeypatch.setattr(periods, "held", lambda _: {"2026-03"})
    seen: list[httpx.Request] = []
    assert ingest.run(ctx, Asked(since=date(2026, 3, 20)), client(march, seen)) == 0
    assert "shop-orders: nothing to load" in capsys.readouterr().err and seen == []


@pytest.mark.parametrize(
    ("asked", "said"),
    [
        ({"items": ("2026-01",), "start": date(2026, 3, 1)}, "a period is named"),
        ({"since": date(2026, 1, 1), "end": date(2026, 3, 1)}, "looks for what is not held"),
        ({"start": date(2026, 6, 1), "end": date(2026, 2, 1)}, "is after the last"),
    ],
)
def test_dates_nothing_would_act_on_are_refused(shop, asked, said) -> None:
    with pytest.raises(ValueError, match=said):
        periods.jobs(given(shop), Asked(**asked))


# ------------------------------------------------------------- resuming a crawl


def crawl(lake, **more):
    settings = {"source": "s", "scope": "a", "config": "c"} | more
    return Crawl(lake, keep=lambda got: write_raw(lake, got), **settings)


def response(url):
    raw = url.encode()
    at = datetime(2026, 1, 1, tzinfo=UTC)
    return RawFetch(url, raw, hashlib.sha256(raw).hexdigest(), at)


def never(url):
    raise AssertionError(f"asked for {url} again")


def test_a_saved_response_is_answered_from_disk(tmp_path) -> None:
    got = crawl(tmp_path).wrap(response)("u")
    assert crawl(tmp_path).wrap(never)("u") == got
    assert crawl(tmp_path, scope="b").saved("u") is None
    (tmp_path / "raw" / got.sha256).write_bytes(b"other")
    assert crawl(tmp_path).saved("u") is None


def test_a_stale_checkpoint_is_dropped_not_mixed_with_new_pages(tmp_path) -> None:
    crawl(tmp_path).wrap(response)("u")
    at = datetime(2026, 1, 1, tzinfo=UTC)
    soon = crawl(tmp_path, resume_within_s=3600, now=lambda: at + timedelta(hours=1))
    late = crawl(tmp_path, resume_within_s=3600, now=lambda: at + timedelta(hours=2))
    assert soon.saved("u") is not None
    assert late.saved("u") is None and "too old" in late.stale
    assert "declarations changed" in crawl(tmp_path, config="d").stale


def test_a_run_out_of_time_stops_before_a_request_and_goes_on_later(tmp_path) -> None:
    now = [0.0]
    get = crawl(tmp_path, time_limit_s=10, clock=lambda: now[0]).wrap(response)
    get("u1")
    now[0] = 10.0
    with pytest.raises(TimeUp):
        get("u2")
    assert get("u1").content == b"u1"
    assert crawl(tmp_path).wrap(response)("u2").content == b"u2"


def test_a_catalog_entry_needs_little_and_refuses_what_it_does_not_know(shop) -> None:
    minimal = """
id: shop-orders
title: Orders
endpoint_template: https://example.com/orders.csv
adapter: file
source: {format: csv}
"""
    shop.write("catalog/shop-orders.yaml", minimal)
    assert given(shop).source.host == "example.com"
    for bad, said in (
        (minimal.replace("https", "http"), "HTTPS"),
        (minimal.replace("file", "ftp"), "No adapter type"),
        (minimal + "licence: x\n", "licence"),
        (minimal.replace("csv}", "csv, query_env: {k: a-secret-value}}"), "name environment"),
    ):
        shop.write("catalog/shop-orders.yaml", bad)
        with pytest.raises(ValueError, match=said):
            load_catalog(shop.project)


class Licensed(sources.Source):
    """A project's own source: whether its data may be shown."""

    may_be_shown: bool


def test_a_project_may_give_its_sources_fields_of_its_own(shop) -> None:
    def named(value):
        return lambda d: d.update(source_model=value)

    shop.edit("covenant.yaml", named(f"{__name__}:{Licensed.__name__}"))
    with pytest.raises(ValueError, match="may_be_shown"):
        load_catalog(shop.project)
    shop.edit("catalog/shop-orders.yaml", lambda d: d.update(may_be_shown=False))
    assert load_catalog(shop.project)["shop-orders"].may_be_shown is False
    shop.edit("covenant.yaml", named(f"{__name__}:KEY"))
    with pytest.raises(ValueError, match="not a subclass"):
        load_catalog(shop.project)


def test_a_project_may_name_its_lake_in_its_own_variable(shop, tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("COVENANT_LAKE", raising=False)
    shop.edit("covenant.yaml", lambda d: d.update(lake_env="SHOP_LAKE"))
    assert shop.project.lake() == shop.root / "lake"
    monkeypatch.setenv("SHOP_LAKE", "lake")
    with pytest.raises(ValueError, match="SHOP_LAKE must be a full path"):
        shop.project.lake()
    monkeypatch.setenv("SHOP_LAKE", str(tmp_path / "own"))
    assert shop.project.lake() == tmp_path / "own"
    monkeypatch.setenv("COVENANT_LAKE", str(tmp_path / "given"))
    assert shop.project.lake() == tmp_path / "given"


# ------------------------------------------ a source the project reads by itself


class Letter(store.Accepted):
    """A manifest of the project's own: a letter has a writer and no period."""

    writer: str
    copies: tuple[str, ...] = ()


@pytest.fixture
def letters(shop, monkeypatch):
    """A second source, read by no contract, of an adapter type the project registers."""
    from covenant.lake import sources
    from covenant.project import Strict

    def accept(ctx, scope, fetches):
        if not fetches[0].content.startswith(b"Dear"):
            raise ValueError("not a letter")
        entry = Letter(
            source_url=fetches[0].url,
            retrieved_at=fetches[0].retrieved_at,
            raw_sha256=fetches[0].sha256,
            dataset_version=store.new_version(fetches[0].retrieved_at),
            **scope,
        )
        return store.save_manifest(ctx.lake, ctx.source.id, entry)

    kind = sources.AdapterType(
        name="letter",
        config_model=Strict,
        jobs=lambda ctx, asked: [{"writer": name} for name in asked.items],
        pages=lambda ctx, scope, get: [get(f"https://example.com/{scope['writer']}")],
        accept=accept,
        request=lambda ctx: Request(headers={}),
        expected=lambda source: 1,
        manifest=Letter,
    )
    monkeypatch.setitem(sources.TYPES, "letter", kind)
    entry = "{id: letters, title: Letters, adapter: letter, endpoint_template: https://example.com}"
    shop.write("catalog/letters.yaml", entry)
    return shop


def test_a_projects_own_manifest_is_saved_read_and_set_aside(letters, no_pause) -> None:
    ctx = given(letters, "letters")
    entry = ingest.load(ctx, {"writer": "ann"}, client({"/ann": b"Dear Bob"}))
    assert isinstance(entry, Letter)
    assert list(store.manifests(ctx.lake, "letters", Letter)) == [entry]
    assert store.manifest_by_version(ctx.lake, "letters", entry.dataset_version, Letter) == entry
    with pytest.raises(ingest.Refused, match="not a letter"):
        ingest.load(ctx, {"writer": "eve"}, client({"/eve": b"<html>"}))
    said = "\n".join(status.lines(letters.project, date(2026, 2, 1)))
    assert "letters: 1 load(s) held" in said and "eve: not a letter" in said
    # No contract reads it and none could, so the check does not ask for one.
    assert cli.main(["--root", str(letters.root), "check"]) == 0
    why = ["--reason", "a forgery"]
    argv = ["--root", str(letters.root), "ingest", "letters", "--reject", entry.dataset_version]
    assert cli.main([*argv, *why]) == 0
    assert list(store.manifests(ctx.lake, "letters", Letter)) == []


def test_a_manifest_says_nothing_its_load_does_not(shop, no_pause) -> None:
    ctx = given(shop)
    entry = ingest.load(ctx, SCOPE, client({PATH: shop.sample}))
    (path,) = (ctx.lake / "manifests/shop-orders").glob("*.json")
    assert "members" not in json.loads(path.read_text())
    assert not {"members", "by_hand", "accepted_at"} & set(entry.model_dump(mode="json"))
    assert store.newest_per_period(ctx.lake, "shop-orders") == [entry]
