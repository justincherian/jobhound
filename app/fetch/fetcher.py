"""The politeness layer (SPEC §4). Every request from every adapter goes through
Fetcher.get(). This is the only module allowed to import httpx for scraping
(enforced by tests/test_p2_fetch.py::test_only_fetch_imports_http_clients).

Order per request:
  kill switch -> breaker -> fresh cache -> robots.txt -> budget -> per-domain lock
  -> jittered delay -> global semaphore -> request -> fetch_log -> block detection
  -> backoff/retry (429/503 only) -> breaker bookkeeping.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json as _json
import random
import time
import urllib.robotparser
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db import get_setting, session_scope
from app.fetch import blocks
from app.fetch import limits as L
from app.fetch.breaker import Breaker
from app.fetch.budget import Budget
from app.fetch.cache import CacheEntry, HttpCache
from app.fetch.clock import Clock, RealClock
from app.fetch.errors import (
    Blocked,
    DomainForbidden,
    FetchError,
    RobotsDisallowed,
    ScrapingDisabled,
)
from app.fetch.locks import FileLocks
from app.models import DomainState, FetchLog
from app.timeutil import to_local

MAX_REDIRECTS = 5
REQUEST_TIMEOUT_S = 30.0
KILL_SWITCH_KEY = "scraping_paused"


@dataclass
class FetchResult:
    url: str
    final_url: str
    status: int
    body: bytes
    content_type: str | None
    from_cache: bool
    headers: dict[str, str] = field(default_factory=dict)

    def text(self) -> str:
        charset = "utf-8"
        ct = self.content_type or ""
        if "charset=" in ct:
            charset = ct.split("charset=", 1)[1].split(";")[0].strip() or "utf-8"
        try:
            return self.body.decode(charset, "replace")
        except LookupError:
            return self.body.decode("utf-8", "replace")

    def json(self) -> Any:
        return _json.loads(self.body)


def domain_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


class Fetcher:
    def __init__(
        self,
        settings: Settings,
        sm: sessionmaker[Session],
        *,
        clock: Clock | None = None,
        rng: random.Random | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.sm = sm
        self.clock = clock or RealClock()
        self.rng = rng or random.Random()
        self.cache = HttpCache(settings.data_dir / "http_cache", settings.effective_cache_ttl)
        self.breaker = Breaker(sm, self.clock)
        self.budget = Budget(settings, sm, self.clock)
        self._client = httpx.AsyncClient(
            transport=transport,
            headers={"User-Agent": settings.user_agent},
            timeout=REQUEST_TIMEOUT_S,
            follow_redirects=False,
        )
        self._global = asyncio.Semaphore(settings.effective_global_concurrency)
        self._domain_locks: dict[str, asyncio.Lock] = {}
        # cross-process: per-domain + global-slot lock files; last request / cooldown live in domain_state
        self._flocks = FileLocks(settings.data_dir / "locks", settings.effective_global_concurrency)
        self._robots: dict[str, tuple[dt.date, urllib.robotparser.RobotFileParser | None]] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "Fetcher":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    # ------------------------------------------------------------ policy checks
    def contact_configured(self) -> bool:
        c = (self.settings.contact_email or "").strip()
        return bool(c) and not c.startswith("<") and "@" in c

    def scraping_enabled(self) -> bool:
        if not self.settings.scraping_enabled:
            return False
        with session_scope(self.sm) as s:
            return not bool(get_setting(s, KILL_SWITCH_KEY, False))

    def _lock(self, domain: str) -> asyncio.Lock:
        lk = self._domain_locks.get(domain)
        if lk is None:
            lk = self._domain_locks[domain] = asyncio.Lock()
        return lk

    def _log(self, *, domain: str, url: str, method: str, kind: str, status: int, nbytes: int = 0,
             from_cache: bool = False, blocked: bool = False, note: str | None = None, duration_ms: int = 0) -> None:
        with session_scope(self.sm) as s:
            s.add(FetchLog(domain=domain, url=url, method=method, kind=kind, status_code=status, bytes=nbytes,
                           from_cache=from_cache, blocked=blocked, note=note, duration_ms=duration_ms,
                           ts=self.clock.now()))

    # ------------------------------------------------------------ public API
    async def get(self, url: str, *, kind: L.DomainKind, method: str = "GET", json: Any = None,
                  secret_params: dict[str, str] | None = None,
                  headers: dict[str, str] | None = None) -> FetchResult:
        return await self._fetch(url, kind=kind, method=method, json_body=json, headers=headers, hops=0,
                                 check_robots=True, secret_params=secret_params)

    async def _fetch(self, url: str, *, kind: str, method: str, json_body: Any, headers: dict[str, str] | None,
                     hops: int, check_robots: bool, secret_params: dict[str, str] | None = None) -> FetchResult:
        """secret_params (API keys) are added to the query only when the request is sent: never part of
        the logged URL, the cache key or any message; never carried across a redirect."""
        if kind not in L.BUDGET_PER_DAY:
            raise ValueError(f"unknown domain kind {kind!r}")
        domain = domain_of(url)
        if not domain:
            raise ValueError("url has no host")
        if L.is_forbidden_host(domain):  # §0 rule 2: never LinkedIn, on any hop
            raise DomainForbidden(domain)
        if urlsplit(url).scheme not in ("http", "https"):
            raise DomainForbidden(domain, "scheme")
        kind = L.effective_kind(domain, kind)  # strictest tier for the host, whatever the adapter claims
        if not self.scraping_enabled():
            raise ScrapingDisabled(domain)
        if not self.contact_configured():  # honest UA needs a real contact address
            raise ScrapingDisabled(domain, "contact_email_unset")
        self.breaker.check(domain)

        body_bytes = _json.dumps(json_body, sort_keys=True).encode() if json_body is not None else None
        key = HttpCache.key(method, url, body_bytes)
        cached = self.cache.get(key)
        if cached and self.cache.is_fresh(cached, self.clock.now()):
            self._log(domain=domain, url=url, method=method, kind=kind, status=cached.status,
                      nbytes=len(cached.body), from_cache=True)
            if cached.location and 300 <= cached.status < 400:  # cached redirect: follow without a request
                if hops >= MAX_REDIRECTS:
                    raise FetchError(domain, cached.status, "TooManyRedirects")
                next_method = method if cached.status in (307, 308) else "GET"
                return await self._fetch(cached.location, kind=kind, method=next_method,
                                         json_body=json_body if next_method == method else None,
                                         headers=headers, hops=hops + 1, check_robots=check_robots)
            return FetchResult(url=url, final_url=cached.url, status=cached.status, body=cached.body,
                               content_type=cached.content_type, from_cache=True)

        if check_robots and not self._keyed_official_api(domain, secret_params, headers):
            await self._check_robots(url, kind=kind, method=method)

        req_headers = dict(headers or {})
        if cached:  # stale: conditional request
            if cached.etag:
                req_headers["If-None-Match"] = cached.etag
            if cached.last_modified:
                req_headers["If-Modified-Since"] = cached.last_modified

        resp = await self._send_with_backoff(domain, url, kind=kind, method=method, body=body_bytes,
                                             headers=req_headers, secret_params=secret_params)

        # redirects: never follow into a login/challenge; other hosts go back through the full policy path
        if resp.is_redirect and "location" in resp.headers:
            target = urljoin(url, resp.headers["location"])
            if blocks.is_login_or_challenge_url(target):
                self._on_block(domain)
                raise Blocked(domain, resp.status_code, "login_redirect")
            if hops >= MAX_REDIRECTS:
                raise FetchError(domain, resp.status_code, "TooManyRedirects")
            # cache the redirect itself so "Run now" inside the TTL doesn't re-request it
            self.cache.put(key, CacheEntry(url=url, status=resp.status_code, content_type=None, etag=None,
                                           last_modified=None, fetched_at=self.clock.now(), body=b"",
                                           location=target))
            next_method = method if resp.status_code in (307, 308) else "GET"
            return await self._fetch(target, kind=kind, method=next_method,
                                     json_body=json_body if next_method == method else None,
                                     headers=headers, hops=hops + 1, check_robots=check_robots)

        ct = resp.headers.get("content-type")
        if resp.status_code == 304 and cached:
            refreshed = CacheEntry(url=cached.url, status=cached.status, content_type=cached.content_type,
                                   etag=resp.headers.get("etag", cached.etag),
                                   last_modified=resp.headers.get("last-modified", cached.last_modified),
                                   fetched_at=self.clock.now(), body=cached.body)
            self.cache.touch(key, refreshed)
            self.breaker.record_success(domain)
            return FetchResult(url=url, final_url=cached.url, status=cached.status, body=cached.body,
                               content_type=cached.content_type, from_cache=False)

        if blocks.has_captcha_markers(resp.content, ct):
            self._mark_last_blocked(domain)
            self._on_block(domain)
            raise Blocked(domain, resp.status_code, "captcha")

        if resp.status_code >= 400:
            raise FetchError(domain, resp.status_code, "HTTPStatus")

        self.breaker.record_success(domain)
        if resp.status_code == 200:
            self.cache.put(key, CacheEntry(url=url, status=200, content_type=ct, etag=resp.headers.get("etag"),
                                           last_modified=resp.headers.get("last-modified"),
                                           fetched_at=self.clock.now(), body=resp.content))
        return FetchResult(url=url, final_url=url, status=resp.status_code, body=resp.content, content_type=ct,
                           from_cache=False, headers={k.lower(): v for k, v in resp.headers.items()})

    # ------------------------------------------------------------ internals
    def _on_block(self, domain: str) -> None:
        self.breaker.record_block(domain)

    def _mark_last_blocked(self, domain: str) -> None:
        with session_scope(self.sm) as s:
            row = s.query(FetchLog).filter(FetchLog.domain == domain).order_by(FetchLog.id.desc()).first()
            if row:
                row.blocked = True
                row.note = "captcha"

    @staticmethod
    def _keyed_official_api(domain: str, secret_params: dict[str, str] | None,
                            headers: dict[str, str] | None) -> bool:
        """Justin, 2026-12-20: these official job APIs serve robots.txt 'Disallow: /' to keep crawlers out,
        while offering the endpoints to registered key holders under their API terms. For the fixed host
        list only, and only when the request carries the key, the API terms apply instead of robots.txt.
        Budgets, delays, cache, block detection and the breaker still apply."""
        if not L.is_job_api_host(domain):
            return False
        has_key = bool(secret_params) or any(k.lower() in ("authorization", "authorization-key")
                                             for k in (headers or {}))
        return has_key

    def _safe_headers(self, domain: str, headers: dict[str, str]) -> dict[str, str]:
        """One fixed, honest User-Agent: adapters may not change it. The single exception is an API that
        requires the registered contact email as the User-Agent (USAJobs), and then only that exact email."""
        h = {k: v for k, v in (headers or {}).items() if k.lower() != "user-agent"}
        ua = next((v for k, v in (headers or {}).items() if k.lower() == "user-agent"), None)
        if ua is not None and domain in L.UA_EMAIL_HOSTS and ua == self.settings.contact_email:
            h["User-Agent"] = ua
        return h

    def _domain_timing(self, domain: str) -> tuple[dt.datetime | None, dt.datetime | None]:
        with session_scope(self.sm) as s:
            st = s.get(DomainState, domain)
            return (st.last_request_at, st.cooldown_until) if st else (None, None)

    def _set_domain_timing(self, domain: str, *, last: dt.datetime | None = None,
                           cooldown: dt.datetime | None = None) -> None:
        with session_scope(self.sm) as s:
            st = s.get(DomainState, domain)
            if st is None:
                st = DomainState(domain=domain, consecutive_blocks=0, pause_history=[], disabled=False)
                s.add(st)
            if last is not None:
                st.last_request_at = last
            if cooldown is not None:
                st.cooldown_until = cooldown

    async def _send_once(self, domain: str, url: str, *, kind: str, method: str, body: bytes | None,
                         headers: dict[str, str], secret_params: dict[str, str] | None = None) -> httpx.Response:
        """One network request: per-domain lock (in-process + file lock across processes), cooldown,
        jittered delay since the domain's last request (from the DB), re-checks after waiting, budget,
        then a global slot (in-process semaphore + file slot)."""
        async with self._lock(domain), self._flocks.domain(domain):
            self.budget.check(domain, kind)
            last, cool = self._domain_timing(domain)
            now = self.clock.now()
            if cool is not None and cool > now:
                await self.clock.sleep((cool - now).total_seconds())
            lo, hi = L.DELAY_S[kind]
            if last is not None:
                wait = self.rng.uniform(lo, hi) - (self.clock.now() - last).total_seconds()
                if wait > 0:
                    await self.clock.sleep(wait)
            # re-check everything that may have changed while waiting
            if not self.scraping_enabled():
                raise ScrapingDisabled(domain)
            self.breaker.check(domain)
            self.budget.check(domain, kind)
            async with self._global, self._flocks.global_slot():
                t0 = time.monotonic()
                try:
                    h = self._safe_headers(domain, headers)
                    if body is not None:
                        h.setdefault("Content-Type", "application/json")
                    # secret path placeholders ("{secret:name}") and query params are filled in only here
                    real_url, qp = url, {}
                    for k, v in (secret_params or {}).items():
                        if k.startswith("{secret:"):
                            real_url = real_url.replace(k, v)
                        else:
                            qp[k] = v
                    if qp:  # append to the existing query (httpx's params= would replace it)
                        from urllib.parse import urlencode as _ue

                        real_url += ("&" if "?" in real_url else "?") + _ue(qp)
                    resp = await self._client.request(method, real_url, content=body, headers=h)
                except httpx.HTTPError as e:
                    self._set_domain_timing(domain, last=self.clock.now())
                    self._log(domain=domain, url=url, method=method, kind=kind, status=0,
                              note=type(e).__name__, duration_ms=int((time.monotonic() - t0) * 1000))
                    raise FetchError(domain, 0, type(e).__name__) from None
                self._set_domain_timing(domain, last=self.clock.now())
                blocked = blocks.is_block_status(resp.status_code)
                self._log(domain=domain, url=url, method=method, kind=kind, status=resp.status_code,
                          nbytes=len(resp.content), blocked=blocked,
                          duration_ms=int((time.monotonic() - t0) * 1000))
                return resp

    async def _send_with_backoff(self, domain: str, url: str, *, kind: str, method: str, body: bytes | None,
                                 headers: dict[str, str], secret_params: dict[str, str] | None = None) -> httpx.Response:
        """403 = block, no retry. 429/503 = honor Retry-After (else 60 s, 5 min, 30 min), max 3 retries.
        One episode that ends blocked counts as one block for the breaker."""
        attempt = 0
        while True:
            resp = await self._send_once(domain, url, kind=kind, method=method, body=body, headers=headers,
                                         secret_params=secret_params)
            status = resp.status_code
            if not blocks.is_block_status(status):
                return resp
            if status == 403 or blocks.has_captcha_markers(resp.content, resp.headers.get("content-type")):
                self._on_block(domain)
                raise Blocked(domain, status, "captcha" if status != 403 else "status")
            if attempt >= L.MAX_RETRIES:
                self._on_block(domain)
                raise Blocked(domain, status, "status")
            wait = blocks.parse_retry_after(resp.headers.get("retry-after"),
                                            self.clock.now().replace(tzinfo=dt.timezone.utc))
            if wait is None:
                wait = float(L.BACKOFF_S[attempt])
            elif wait > L.BACKOFF_S[-1]:
                # Don't park a run for longer than the longest backoff; count the block and stop.
                self._on_block(domain)
                raise Blocked(domain, status, "retry_after_too_long")
            attempt += 1
            # Stored in domain_state and enforced under the domain locks in _send_once, so no other
            # request to this domain (from this or another process) slips in.
            self._set_domain_timing(domain, cooldown=self.clock.now() + dt.timedelta(seconds=wait))

    async def _check_robots(self, url: str, *, kind: str, method: str) -> None:
        parts = urlsplit(url)
        domain = (parts.hostname or "").lower()
        today = to_local(self.clock.now(), self.settings.tz).date()
        lk = self._robots_locks.setdefault(domain, asyncio.Lock())
        async with lk:
            entry = self._robots.get(domain)
            if entry is None or entry[0] != today:
                parser = await self._load_robots(f"{parts.scheme}://{parts.netloc}/robots.txt", kind=kind)
                self._robots[domain] = (today, parser)
                entry = self._robots[domain]
        parser = entry[1]
        if parser is None:  # unreachable robots (5xx/transport): fetch less, skip the domain for today
            self._log(domain=domain, url=url, method=method, kind=kind, status=-1, note="robots_unavailable")
            raise RobotsDisallowed(domain, "robots_unavailable")
        if not parser.can_fetch(self.settings.user_agent, url):
            self._log(domain=domain, url=url, method=method, kind=kind, status=-1, note="robots_disallow")
            raise RobotsDisallowed(domain, urlsplit(url).path)

    async def _load_robots(self, robots_url: str, *, kind: str) -> urllib.robotparser.RobotFileParser | None:
        parser = urllib.robotparser.RobotFileParser()
        try:
            res = await self._fetch(robots_url, kind=kind, method="GET", json_body=None, headers=None, hops=0,
                                    check_robots=False)
        except FetchError as e:
            if 400 <= e.status < 500:  # 404/410 etc.: no robots.txt, everything allowed (RFC 9309)
                parser.parse([])
                return parser
            return None
        parser.parse(res.text().splitlines())
        return parser
