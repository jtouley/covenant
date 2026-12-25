"""Fetching, landing, checking and accepting. Every response is synthetic; nothing is sent."""

import hashlib
import io
import json
import zipfile
from datetime import UTC, date, datetime, timedelta

import duckdb
import httpx
import pytest
from conftest import client, columns, custom

from covenant.adapters import periods
from covenant.lake import fetch, ingest, sources, store
from covenant.lake.checkpoint import Crawl, TimeUp
from covenant.lake.fetch import FetchRefused, redact_url
from covenant.lake.landing import landings
from covenant.lake.sources import Asked, Request, context, load_catalog
from covenant.lake.store import RawFetch, write_raw
from covenant.project import Crawl as CrawlConfig

KEY = "0123456789abcdef0123456789abcdef"
PATH = "/exports/orders-2026-01.csv"
SCOPE = {"period": "2026-01"}


def given(shop, source="shop-orders", **env):
    from dataclasses import replace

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
    ("asked", "waits"),
    [
        (None, 61.0),
        ("5", 61.0),  # never under our own pause
        ("120", 120.0),
        ("Wed, 21 Oct 2026 07:28:00 GMT", 61.0),
        ("3600", None),  # too long to sit through: the load ends and can go on
    ],
)
def test_a_429_waits_as_long_as_the_publisher_asks(shop, monkeypatch, asked, waits) -> None:
    slept = []
    monkeypatch.setattr(fetch, "_wait", lambda source, started: None)
    monkeypatch.setattr(fetch.time, "sleep", slept.append)
    headers = {} if asked is None else {"Retry-After": asked}
    answers = [
        httpx.Response(429, headers=headers, stream=httpx.ByteStream(b"x")),
        httpx.Response(200, stream=httpx.ByteStream(b"x")),
    ]
    busy = httpx.Client(transport=httpx.MockTransport(lambda _: answers.pop(0)))
    args = (shop.root, given(shop).source, "https://example.com/a", busy, Request())
    if waits is None:
        with pytest.raises(FetchRefused, match="asked for a wait of 3600 s") as caught:
            fetch.get(*args)
        assert caught.value.retry and slept == []
        return
    assert fetch.get(*args).content == b"x" and slept == [waits]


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


def test_a_response_over_the_size_limit_is_refused(shop, no_pause) -> None:
    source = given(shop).source.model_copy(update={"max_bytes": 3})
    with pytest.raises(FetchRefused, match="size limit"):
        fetch.get(shop.root, source, "https://example.com/a", client({"/a": b"1234"}), Request())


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


def test_a_rejected_file_gives_way_to_the_one_before_it(shop, no_pause) -> None:
    ctx = given(shop)
    first = ingest.load(ctx, SCOPE, client({PATH: shop.sample}))
    second = ingest.load(ctx, SCOPE, client({PATH: shop.sample + b"\n"}))
    with pytest.raises(ValueError, match="Say why"):
        store.decide(ctx.lake, "shop-orders", second.dataset_version, "reject", " ")
    store.decide(ctx.lake, "shop-orders", second.dataset_version, "reject", "a test file")
    assert store.newest_per_period(ctx.lake, "shop-orders") == [first]
    store.decide(ctx.lake, "shop-orders", second.dataset_version, "restore", "it was real")
    assert store.newest_per_period(ctx.lake, "shop-orders") == [second]


def test_a_file_fetched_by_hand_passes_the_same_check(shop, tmp_path) -> None:
    ctx, good, bad = given(shop), tmp_path / "good.csv", tmp_path / "bad.csv"
    good.write_bytes(shop.sample)
    bad.write_bytes(b"a,b\n1,2\n")
    with pytest.raises(ingest.Refused, match="lacks the field"):
        ingest.load_file(ctx, "2026-01", bad)
    assert ingest.load_file(ctx, "2026-01", good).records == 73
    assert [d["scope"]["by_hand"] for _, d in landings(ctx.lake, "shop-orders")] == [
        "bad.csv",
        "good.csv",
    ]


# ------------------------------------------------------------------- the formats


def zipped(name, content):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(name, content)
    return out.getvalue()


def as_format(shop, member="file", **settings):
    shop.edit("catalog/shop-orders.yaml", lambda d: d["source"].update(settings))
    entry = {"property": "member", "value": member}
    shop.edit("contracts/orders.odcs.yaml", lambda d: d["customProperties"].__setitem__(1, entry))
    return shop


@pytest.mark.parametrize("kind", ["tsv", "zip", "jsonl", "parquet"])
def test_every_format_gives_the_same_rows(shop, no_pause, tmp_path, kind) -> None:
    sample = shop.sample
    if kind == "tsv":
        as_format(shop, format="tsv")
        raw = sample.replace(b",", b"\t")
    elif kind == "zip":
        as_format(shop, member="orders.csv", zip=True)
        raw = zipped("export/orders.csv", sample)
    else:
        as_format(shop, format=kind)
        path, out = tmp_path / "in.csv", tmp_path / "out"
        path.write_bytes(sample)
        how = "FORMAT json" if kind == "jsonl" else "FORMAT parquet"
        duckdb.sql(f"COPY (FROM read_csv('{path}')) TO '{out}' ({how})")
        raw = out.read_bytes()
    assert ingest.load(given(shop), SCOPE, client({PATH: raw})).records == 73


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
            {f"{URL}?skip=0&top=2": page([1, 2]), f"{URL}?skip=2&top=2": page([3])},
        ),
    ],
    ids=["link", "cursor", "offset"],
)
def test_every_page_is_read_and_kept(shop, no_pause, settings, answers) -> None:
    ctx = given(api(shop, **settings))
    entry = ingest.load(ctx, {"period": "snapshot"}, client(answers))
    assert (entry.records, len(entry.pages)) == (3, 2)
    assert all((ctx.lake / "raw" / p.raw_sha256).is_file() for p in entry.pages)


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


def test_a_key_is_sent_and_never_recorded(shop, no_pause, capsys) -> None:
    """Neither ours, from the environment, nor the publisher's echo of it in a next link."""
    api(shop, next={"link": "next"}, query_env={"api_key": "SHOP_KEY"})
    with pytest.raises(ValueError, match="needs SHOP_KEY in the environment"):
        ingest.load(given(shop), {"period": "snapshot"}, client({}))
    seen: list[httpx.Request] = []
    first = page([1], next=f"{URL}?p=2&api_key={KEY}")
    answers = {f"{URL}?api_key={KEY}": first, f"{URL}?p=2&api_key={KEY}": page([2])}
    ctx = given(shop, SHOP_KEY=KEY)
    ingest.load(ctx, {"period": "snapshot"}, client(answers, seen))
    assert all(r.url.params["api_key"] == KEY for r in seen) and len(seen) == 2
    kept = ctx.lake / "raw" / hashlib.sha256(first).hexdigest()
    for path in ctx.lake.rglob("*"):
        if path.is_file() and path != kept:
            assert KEY.encode() not in path.read_bytes(), path
    printed = capsys.readouterr()
    assert KEY not in printed.out + printed.err


def test_an_index_page_lists_the_files(shop, no_pause) -> None:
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
    off = html.replace(b"/d/o-1", b"https://elsewhere.example/o-1")
    with pytest.raises(ValueError, match="off the catalog host"):
        ingest.listed(ctx, client({"/files": off}))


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
    from covenant import cli, status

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
    assert store.newest_per_period(ctx.lake, "shop-orders") == [entry]
