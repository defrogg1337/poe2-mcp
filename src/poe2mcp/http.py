"""The only way any module talks to the network.

Every request names a source (sources.py). The client then:
  1. refuses disabled sources and hosts that do not belong to the named source,
  2. serves from the SQLite cache when fresh (never for requests that carry credentials),
  3. refuses while the source's circuit is open (machine-wide, see ratelimit.circuit_*),
  4. waits on the source/policy limiter — at most `max_wait` seconds (default 30) for the whole
     call: one deadline covers the first send, 429 retries and redirect hops; a longer wait
     raises RateLimited and nothing more is sent. Batch crawls pass
     ratelimit.BATCH_MAX_WAIT_S (or None) to pace instead of failing,
  5. sends, following redirects only to hosts of the same source (each hop is budgeted),
  6. tightens the limiter from GGG headers; on every 429 sets a penalty (Retry-After / the
     exceeded rule's lockout) and retries at most twice, only if the penalty fits in max_wait,
  7. opens the circuit for the source after repeated 403/429/503 so we stop hammering a site
     that is blocking us or is in maintenance.
Every failure surfaces as HttpError (or a subclass: NetworkError for transport errors and
timeouts, RateLimited, RedirectBlocked), plus CircuitOpen / SourceDisabled.
"""

from __future__ import annotations

import asyncio
import email.utils
import hashlib
import http.cookiejar
import json as _json
import sqlite3
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from poe2mcp import config, db, ratelimit
from poe2mcp.ratelimit import get_limiter
from poe2mcp.sources import SOURCES, Source

_CIRCUIT_THRESHOLD = 3
_CIRCUIT_OPEN_S = 300.0
_MAX_429_RETRIES = 2
_MAX_REDIRECTS = 5
_DEFAULT_429_PENALTY_S = 60.0
_monotonic = time.monotonic          # deadline clock (tests substitute a fake one)
_CACHE_MAX_AGE_S = 8 * 86400       # longest TTL in use is 7 d; older rows are dead weight
_CACHE_CLOCK_SLACK_S = 60.0        # rows stored further in the future => clock went back
# Request headers that make a response per-account (never cached).
_CREDENTIAL_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization"})
# Response headers that must never reach the on-disk cache (session ids, credentials).
_STRIPPED_FROM_CACHE = frozenset({"set-cookie", "set-cookie2", "cookie", "authorization",
                                  "proxy-authorization", "www-authenticate",
                                  "proxy-authenticate"})
_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS http_cache (key TEXT PRIMARY KEY, url TEXT, status INTEGER,
                                       headers TEXT, body BLOB, stored_at REAL);
-- v2: rows stored before set-cookie was stripped may hold session ids.
DELETE FROM http_cache WHERE lower(headers) LIKE '%set-cookie%';
"""


class SourceDisabled(RuntimeError):
    pass


class CircuitOpen(RuntimeError):
    pass


class HttpError(RuntimeError):
    def __init__(self, status: int, url: str, body: str, message: str | None = None):
        RuntimeError.__init__(self, message or f"HTTP {status} for {url}: {body[:300]}")
        self.status = status
        self.url = url
        self.body = body


class NetworkError(HttpError):
    """Transport failure (DNS, connect, TLS, timeout, broken connection): status 0."""

    def __init__(self, url: str, exc: BaseException):
        kind = type(exc).__name__
        detail = (str(exc).strip() or kind)[:160]
        super().__init__(0, url, f"{kind}: {detail}",
                         message=f"network error for {url}: {kind}: {detail}")
        self.kind = kind


class RedirectBlocked(HttpError):
    """The site redirected to a host that does not belong to the request's source."""


class RateLimited(HttpError, ratelimit.RateLimited):
    """The source's budget is exhausted for retry_after_s more seconds — either our limiter
    refused to wait that long (nothing sent) or the site answered 429. Status 429, so callers
    that handle HttpError keep working."""

    def __init__(self, source_id: str, policy: str, retry_after_s: float, url: str,
                 detail: str = ""):
        self.source_id = source_id
        self.policy = policy
        self.retry_after_s = round(max(0.0, retry_after_s), 1)
        msg = (f"rate limited: {source_id}/{policy} — retry in {self.retry_after_s:.0f}s"
               + (f" ({detail})" if detail else ""))
        HttpError.__init__(self, 429, url, detail, message=msg)


@dataclass
class HttpResult:
    status: int
    headers: dict[str, str]
    content: bytes
    url: str
    from_cache: bool = False

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self):
        return _json.loads(self.content)


class HttpClient:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, use_cache: bool = True):
        # Cookie jar that refuses every Set-Cookie: a session cookie returned by one response
        # must never ride along on later (possibly cached, possibly other-policy) requests.
        # Credentials are attached explicitly per request instead (see `cookies` below).
        jar = http.cookiejar.CookieJar(policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[]))
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=15.0),
            # Redirects are followed by hand so every hop is checked against the source's
            # hosts and charged to its budget (see _send).
            follow_redirects=False,
            headers={"User-Agent": config.USER_AGENT, "Accept": "application/json, text/html;q=0.9, */*;q=0.5"},
            cookies=jar,
            transport=transport,
        )
        self._use_cache = use_cache
        self._loop = None
        self._cache = None

    # -- cache -----------------------------------------------------------------------------
    def _cache_conn(self):
        if self._cache is None:
            conn = db.connect(config.CACHE_DB)
            db.ensure_schema(conn, "http_cache", 2, _CACHE_DDL)
            now = time.time()
            conn.execute("DELETE FROM http_cache WHERE stored_at<? OR stored_at>?",
                         (now - _CACHE_MAX_AGE_S, now + 86400))
            conn.commit()
            self._cache = conn
        return self._cache

    @staticmethod
    def _key(method: str, url: str, params, body) -> str:
        raw = _json.dumps([method.upper(), url, params or {}, body], sort_keys=True, default=str)
        return hashlib.sha256(raw.encode()).hexdigest()

    def _cache_get(self, key: str, ttl: float) -> HttpResult | None:
        try:
            row = self._cache_conn().execute(
                "SELECT url, status, headers, body, stored_at FROM http_cache WHERE key=?", (key,)
            ).fetchone()
        except sqlite3.Error:
            return None                       # a busy/broken cache is a miss, not a failure
        if row:
            age = time.time() - row["stored_at"]
            if -_CACHE_CLOCK_SLACK_S <= age <= ttl:
                return HttpResult(row["status"], _json.loads(row["headers"]), row["body"],
                                  row["url"], True)
        return None

    def _cache_put(self, key: str, res: HttpResult) -> None:
        headers = {k: v for k, v in res.headers.items() if k.lower() not in _STRIPPED_FROM_CACHE}
        try:
            conn = self._cache_conn()
            conn.execute(
                "INSERT OR REPLACE INTO http_cache(key, url, status, headers, body, stored_at)"
                " VALUES(?,?,?,?,?,?)",
                (key, res.url, res.status, _json.dumps(headers), res.content, time.time()),
            )
            conn.commit()
        except sqlite3.Error:
            pass                              # the response is good; only the cache missed it

    # -- request ---------------------------------------------------------------------------
    async def request(
        self,
        source_id: str,
        method: str,
        url: str,
        *,
        policy: str | None = None,
        params: dict | None = None,
        json: object | None = None,
        data: object | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        cache_ttl: float | None = -1.0,
        raise_for_status: bool = True,
        max_wait: float | None = ratelimit.DEFAULT_MAX_WAIT_S,
        max_bytes: int | None = None,
    ) -> HttpResult:
        """cache_ttl: -1 => source default, None/0 => no cache, >0 => seconds.
        max_wait: longest this call may wait for the rate budget, in seconds, counted from
        the start of the call across 429 retries and redirect hops (None = unbounded; batch
        crawls pass ratelimit.BATCH_MAX_WAIT_S). A longer wait raises RateLimited without
        sending.
        max_bytes: largest (decoded) body accepted; the body is streamed and the download is
        aborted with HttpError once it is exceeded (None = no cap)."""
        src = SOURCES[source_id]
        if not src.enabled:
            raise SourceDisabled(f"source '{source_id}' is disabled: {src.terms}")
        host = urlsplit(url).hostname or ""
        if host not in src.hosts:
            raise ValueError(f"host {host!r} is not registered for source {source_id!r}")

        send_headers = dict(headers or {})
        if cookies:
            # Per-request Cookie header (httpx per-request cookies= is deprecated and would
            # also go through the client jar).
            send_headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        # Never cache credentialed requests (cookies= or a Cookie/Authorization header):
        # responses are per-account.
        credentialed = any(k.lower() in _CREDENTIAL_HEADERS for k in send_headers)
        ttl = src.cache_ttl_s if cache_ttl == -1.0 else cache_ttl
        cacheable = bool(ttl) and self._use_cache and not credentialed
        key = self._key(method, url, params, json if json is not None else data) if cacheable else ""
        if cacheable:
            hit = self._cache_get(key, ttl)
            if hit is not None:
                return hit                    # fresh cache is fine even while the circuit is open

        pname = policy or src.default_policy
        limiter = get_limiter(source_id, policy)
        deadline = None if max_wait is None else _monotonic() + max(0.0, float(max_wait))
        penalty = 0.0
        for attempt in range(_MAX_429_RETRIES + 1):
            _check_circuit(source_id)
            resp, body = await self._send(src, pname, limiter, deadline, method, url,
                                          params, json, data, send_headers, max_bytes)
            if resp.status_code != 429:
                break
            # Every 429 is a penalty, the last one included, and counts toward the circuit.
            penalty = _penalty_for_429(src, pname, resp.headers)
            limiter.penalize(penalty)
            opened = ratelimit.circuit_record(source_id, True, _CIRCUIT_THRESHOLD, _CIRCUIT_OPEN_S)
            if opened:
                penalty = max(penalty, _CIRCUIT_OPEN_S)   # CircuitOpen refuses that long
            if opened or attempt == _MAX_429_RETRIES:
                break
            # The next acquire() waits the penalty out, or raises RateLimited when it is longer
            # than max_wait — so a POST is never resent after a long penalty.

        status = resp.status_code
        res = HttpResult(status, {k.lower(): v for k, v in resp.headers.items()},
                         body, str(resp.url))
        if status in (403, 503) and not (status == 403 and credentialed):
            # A 403 on a credentialed call is an expired session, not the site blocking us.
            ratelimit.circuit_record(source_id, True, _CIRCUIT_THRESHOLD, _CIRCUIT_OPEN_S)
        elif status < 400:
            ratelimit.circuit_record(source_id, False, _CIRCUIT_THRESHOLD, _CIRCUIT_OPEN_S)

        if raise_for_status and status == 429:
            raise RateLimited(source_id, pname, penalty, url, "site answered HTTP 429")
        if raise_for_status and status >= 400:
            raise HttpError(status, url, res.text)
        if cacheable and status == 200:
            self._cache_put(key, res)
        return res

    async def _acquire(self, src: Source, pname: str, limiter, deadline: float | None,
                       url: str) -> None:
        """Wait for budget, at most until the call's deadline (None = no deadline)."""
        left = None if deadline is None else max(0.0, deadline - _monotonic())
        try:
            if isinstance(limiter, ratelimit.Limiter):
                await limiter.acquire(max_wait=left)
            else:
                await limiter.acquire()       # duck-typed test doubles without max_wait
        except RateLimited:
            raise
        except ratelimit.RateLimited as e:
            budget = "no wait budget left" if left is not None and left <= 0 else (
                f"{left:.0f}s of this call's wait budget left" if left is not None else "")
            raise RateLimited(src.id, pname, e.retry_after_s, url,
                              f"not sent: budget frees up later; {budget}".rstrip("; ")) from None

    async def _fetch(self, req: httpx.Request, max_bytes: int | None) -> tuple[httpx.Response, bytes]:
        """Send one request and read its body, aborting once it exceeds max_bytes (decoded
        size, so a compressed bomb is caught too). Transport errors become NetworkError."""
        url = str(req.url)
        try:
            resp = await self._client.send(req, stream=True)
        except httpx.HTTPError as e:
            raise NetworkError(url, e) from e
        try:
            if max_bytes is not None:
                declared = _float(resp.headers.get("content-length"), -1.0)
                if declared > max_bytes:
                    raise HttpError(resp.status_code, url, "", message=(
                        f"response from {url} is {declared:.0f} bytes, over the "
                        f"{max_bytes}-byte limit; not downloaded"))
            chunks, size = [], 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if max_bytes is not None and size > max_bytes:
                    raise HttpError(resp.status_code, url, "", message=(
                        f"response from {url} exceeds the {max_bytes}-byte limit; aborted"))
                chunks.append(chunk)
            return resp, b"".join(chunks)
        except httpx.HTTPError as e:
            raise NetworkError(url, e) from e
        finally:
            await resp.aclose()

    async def _send(self, src: Source, pname: str, limiter, deadline, method: str, url: str,
                    params, json, data, headers: dict[str, str],
                    max_bytes: int | None = None) -> tuple[httpx.Response, bytes]:
        """One budgeted request plus its redirect hops (same-source hosts only)."""
        await self._acquire(src, pname, limiter, deadline, url)
        try:
            req = self._client.build_request(method, url, params=params, json=json, data=data,
                                             headers=headers)
        except httpx.HTTPError as e:
            raise NetworkError(url, e) from e
        resp, body = await self._fetch(req, max_bytes)
        if src.adaptive_headers:
            limiter.update_from_headers(resp.headers)
        origin = urlsplit(url).hostname
        hops = 0
        while resp.next_request is not None:
            nxt = resp.next_request
            target = str(nxt.url)
            if nxt.url.host not in src.hosts:
                raise RedirectBlocked(resp.status_code, url, target, message=(
                    f"redirect from {url} to {target} blocked: host {nxt.url.host!r} is not "
                    f"registered for source {src.id!r}"))
            hops += 1
            if hops > _MAX_REDIRECTS:
                raise HttpError(resp.status_code, url, f"more than {_MAX_REDIRECTS} redirects")
            # httpx drops the Cookie header on redirects; keep it only on the very same host.
            if "Cookie" in headers and nxt.url.host == origin and nxt.url.scheme == "https":
                nxt.headers["Cookie"] = headers["Cookie"]
            await self._acquire(src, pname, limiter, deadline, target)
            resp, body = await self._fetch(nxt, max_bytes)
            if src.adaptive_headers:
                limiter.update_from_headers(resp.headers)
        return resp, body

    async def get(self, source_id: str, url: str, **kw) -> HttpResult:
        return await self.request(source_id, "GET", url, **kw)

    async def post(self, source_id: str, url: str, **kw) -> HttpResult:
        return await self.request(source_id, "POST", url, **kw)

    async def aclose(self) -> None:
        await self._client.aclose()


def _check_circuit(source_id: str) -> None:
    left = ratelimit.circuit_remaining(source_id)
    if left > 0:
        raise CircuitOpen(f"source '{source_id}' paused for {left:.0f}s after repeated "
                          f"403/429/503 answers")


def _retry_after(value: str | None) -> float | None:
    """Retry-After as seconds: delta-seconds or an HTTP date; None when absent/unparseable."""
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    return max(0.0, when.timestamp() - time.time())


def _server_lockout(headers) -> float:
    """Penalty GGG reports for a 429: an active penalty in a -state header, else the lockout
    of a rule whose hit count is over its maximum."""
    out = 0.0
    names = headers.get("x-rate-limit-rules") or ""
    for name in (n.strip().lower() for n in names.split(",") if n.strip()):
        limits = ratelimit._parse_triples(headers.get(f"x-rate-limit-{name}"))
        states = ratelimit._parse_triples(headers.get(f"x-rate-limit-{name}-state"))
        for (max_hits, _, lockout), (hits, _, active) in zip(limits, states):
            if active > 0:
                out = max(out, active)
            elif hits > max_hits:
                out = max(out, lockout)
    return out


def _penalty_for_429(src: Source, policy: str, headers) -> float:
    """Seconds to pause the policy after a 429.

    GGG (adaptive) sources: what the server says (Retry-After / -state penalty / exceeded
    rule); with no information at all, the shortest configured lockout. Other sources: the
    policy's configured lockout (e.g. poe2wiki 5 min), at least Retry-After; 60 s when the
    source configures none and the site sent no Retry-After."""
    retry_after = _retry_after(headers.get("retry-after"))
    pol = src.policies.get(policy)
    lockouts = [float(l) for (_, _, l) in (pol.rules if pol else ()) if l > 0]
    if src.adaptive_headers:
        server = _server_lockout(headers)
        if retry_after is not None or server > 0:
            return max(retry_after or 0.0, server) or _DEFAULT_429_PENALTY_S
        return min(lockouts, default=_DEFAULT_429_PENALTY_S)
    return max(retry_after or 0.0, max(lockouts, default=0.0)) or _DEFAULT_429_PENALTY_S


def _float(v: str | None, default: float) -> float:
    try:
        return float(v) if v is not None else default
    except ValueError:
        return default


_CLIENT: HttpClient | None = None


def client() -> HttpClient:
    """Process-wide client. httpx connection pools are bound to the event loop that created
    them, so a different running loop (separate asyncio.run in CLI/tests) gets a new client."""
    global _CLIENT
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _CLIENT is None or (loop is not None and _CLIENT._loop is not None and _CLIENT._loop is not loop):
        _CLIENT = HttpClient()
    if _CLIENT._loop is None and loop is not None:
        _CLIENT._loop = loop          # also adopts clients injected by tests
    return _CLIENT


def run(coro):
    """Run a coroutine from sync code (ingest CLI, scripts)."""
    return asyncio.run(coro)
