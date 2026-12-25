"""The one fetcher: a catalogued host over HTTPS, bounded, paced and key-free.

Every adapter sends its requests through `get`. It refuses any URL that is not https on the
source's own catalog host, follows no redirect, caps the size and time of a response, and paces
requests per site across every local worker that shares the lake (a lock file per site, so two
hosts of one publisher share its limit). A 429, or a 503 that says when to come back, pauses for as
long as the publisher asks within MAX_RETRY_AFTER, and tries again a few times. A longer wait ends
the load, and until it is over no run asks that host again (crawl_state/quiet/<host>).

A credential in a URL never leaves this module: a URL is requested as `requested_url(url)` and
recorded as `redact_url(url)`, and an adapter's own key is added to the request only. Errors name
the host and path, never a query string.

From QuantFlux's fetch.py; redact_url and SECRET_PARAMS are health-data-registry's.
"""

import fcntl
import hashlib
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from covenant.lake.sources import Request, Source, barred
from covenant.lake.store import RawFetch, atomic_write

RETRIES_WHEN_BUSY = 3
RATE_LIMIT_PAUSE = 61.0
MAX_RETRY_AFTER = 300.0  # a longer wait asked for ends the load; it can go on later
MAX_REQUESTS_PER_SECOND = 10  # whatever a catalog entry says

# Query parameters that carry a credential. Names are compared folded (lower
# case, without "$", "-" and "_"), so api-key, apiKey and API_KEY are one name;
# a name that starts with one of SECRET_PREFIXES (pre-signed URLs) is one too.
# These can only be a key of ours, which a publisher may repeat in a link.
OUR_KEYS: Final = frozenset(
    {"apikey", "apptoken", "accesstoken", "auth", "authorization", "password", "passwd", "pwd",
     "secret", "clientsecret", "subscriptionkey", "idtoken", "refreshtoken", "bearer", "jwt"}
)  # fmt: skip
# These may also name a file or a place in a list, or sign a link the publisher made.
SECRET_PARAMS: Final = OUR_KEYS | {
    "key", "token", "signature", "sig", "credential", "sessiontoken", "securitytoken"
}  # fmt: skip
SECRET_PREFIXES: Final = ("xamz", "xgoog", "xms", "awsaccesskey")


class FetchRefused(ValueError):
    """A request was refused or failed. `retry` says a later try may succeed, and `wait` after how
    many seconds the publisher allows one; `status` is its answer, where there was one."""

    def __init__(
        self, message: str, *, retry: bool = False, status: int | None = None, wait: float = 0
    ) -> None:
        super().__init__(message)
        self.retry, self.status, self.wait = retry, status, wait


class _Busy(Exception):
    """The answer of a busy publisher, and how long to wait before asking again."""

    def __init__(self, status: int, wait: float) -> None:
        super().__init__(status, wait)
        self.status, self.wait = status, wait


def _moment(header: str | None) -> datetime | None:
    """The time a header gives, or None where it gives none that can be read."""
    try:
        moment = parsedate_to_datetime(header or "")
    except ValueError:
        return None
    return moment.astimezone(UTC) if moment.tzinfo else None


def _asked_wait(retry_after: str | None) -> float:
    """The seconds a Retry-After asks for, as a number or as a date; 0 where it asks for none."""
    said = (retry_after or "").strip()
    if said.isdecimal():
        return float(said)
    until = _moment(said)
    return max(0.0, (until - datetime.now(UTC)).total_seconds()) if until else 0.0


def _keep_quiet(note: Path) -> None:
    """Refuse to ask a host before the moment it said to come back."""
    if not note.is_file():
        return
    until = datetime.fromisoformat(note.read_text(encoding="utf-8"))
    left = (until - datetime.now(UTC)).total_seconds()
    if left > 0:
        raise FetchRefused(
            f"{note.name} asked for a wait of {left:.0f} s, until {until:%Y-%m-%d %H:%M} UTC",
            retry=True,
            wait=left,
        )


def _folded(name: str) -> str:
    return name.lower().lstrip("$").replace("-", "").replace("_", "")


def _ours(name: str) -> bool:
    return _folded(name) in OUR_KEYS


def _secret(name: str) -> bool:
    return _folded(name) in SECRET_PARAMS or _folded(name).startswith(SECRET_PREFIXES)


def requested_url(url: str) -> str:
    """`url` as it is sent: without a key of ours, which goes only where the catalog says."""
    return _without(url, _ours)


def redact_url(url: str) -> str:
    """`url` without credential-like query parameters, user name, password or
    fragment. Anything that is not a URL is returned as it is."""
    return _without(url, _secret)


def _without(url: str, dropped: Callable[[str], bool]) -> str:
    try:
        parts = urlsplit(url)
        netloc = parts.hostname or ""
        if parts.port is not None:
            netloc += f":{parts.port}"
    except ValueError:
        return url
    if not parts.netloc:
        return url
    if "@" not in parts.netloc and not parts.fragment and not parts.query:
        return url
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in pairs if not dropped(k)]
    query = parts.query if len(kept) == len(pairs) else urlencode(kept)
    host = netloc if "@" in parts.netloc else parts.netloc
    return urlunsplit((parts.scheme, host, parts.path, query, ""))


def _wait(source: Source, started: float) -> None:
    rate = min(MAX_REQUESTS_PER_SECOND, source.requests_per_second)
    interval = max(1 / rate, source.min_interval_seconds)
    time.sleep(max(0.0, interval - (time.monotonic() - started)))


def _site(host: str) -> str:
    return ".".join(host.split(".")[-2:])


def get(root: Path, source: Source, url: str, client: httpx.Client, request: Request) -> RawFetch:
    """One response from the source's host, or FetchRefused."""
    if why := barred(source):
        raise FetchRefused(why)
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != source.host
        or parts.port
        or "@" in parts.netloc
    ):
        raise FetchRefused(f"Refusing a URL off the catalog host {source.host}")
    url = requested_url(url)
    root.mkdir(parents=True, exist_ok=True)
    note = root / "crawl_state" / "quiet" / source.host
    with (root / f".{_site(source.host)}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _keep_quiet(note)
        for _ in range(RETRIES_WHEN_BUSY + 1):
            started = time.monotonic()
            try:
                raw, changed = _send(source, url, client, request, started)
                digest = hashlib.sha256(raw).hexdigest()
                return RawFetch(redact_url(url), raw, digest, datetime.now(UTC), changed)
            except _Busy as busy:
                status, wait = busy.status, busy.wait
            except httpx.HTTPError as exc:
                # httpx messages include the request URL, and with it any key.
                raise FetchRefused(
                    f"{source.host} request failed: {type(exc).__name__}", retry=True
                ) from None
            finally:
                # Failed requests count against the pace too.
                _wait(source, started)
            if wait > MAX_RETRY_AFTER:
                atomic_write(note, (datetime.now(UTC) + timedelta(seconds=wait)).isoformat())
                _keep_quiet(note)
            time.sleep(wait)
    raise FetchRefused(f"{source.host} kept refusing: busy ({status})", retry=True, status=status)


def _send(
    source: Source, url: str, client: httpx.Client, request: Request, started: float
) -> tuple[bytes, datetime | None]:
    """The body of a 200, and when the publisher says it last changed it."""
    # Passing params= to httpx would replace the catalog's query string.
    target = httpx.URL(url)
    for name, value in request.secret.items():
        # In place of the same key where the publisher repeats it in a link.
        target = target.copy_set_param(name, value)
    with client.stream("GET", target, headers=request.headers, follow_redirects=False) as res:
        asked = _asked_wait(res.headers.get("Retry-After"))
        if res.status_code == 429 or (res.status_code == 503 and asked):
            raise _Busy(res.status_code, max(asked, RATE_LIMIT_PAUSE))
        if res.status_code != 200:
            raise FetchRefused(
                f"{source.host} answered {res.status_code} for {urlsplit(url).path}",
                retry=res.status_code >= 500,
                status=res.status_code,
            )
        if res.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise FetchRefused(f"{source.host} sent an unexpected content encoding")
        raw = bytearray()
        for chunk in res.iter_raw():
            raw.extend(chunk)
            if len(raw) > source.max_bytes:
                raise FetchRefused("Response exceeded the size limit")
            if time.monotonic() - started > source.max_seconds:
                raise FetchRefused("Response exceeded the download deadline")
        return bytes(raw), _moment(res.headers.get("Last-Modified"))
