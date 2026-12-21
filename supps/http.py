"""Polite HTTP: identified User-Agent, robots.txt, per-host spacing, redirect/SSRF guards, stop on refusal."""

import math
import re
import threading
import time
import zlib
from urllib.parse import urlsplit

import httpx
from protego import Protego

from .netsec import UnsafeURLError, is_http_url, safe_urljoin, validate_url

MAX_REDIRECTS = 5
REDIRECT_STATUSES = (301, 302, 303, 307, 308)

USER_AGENT = "SupplementsPrice/0.1 (+https://github.com/MiKatre/supplementsprice)"
ROBOTS_AGENT = "SupplementsPrice"

DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB
DEFAULT_ROBOTS_MAX_BYTES = 512 * 1024  # 512 KiB
_CHUNK_SIZE = 65536

BLOCK_MARKERS = re.compile(
    r"cf-chl-|challenge-platform|captcha-delivery|datadome|px-captcha|/distil/|"
    r"Access Denied</title>|Attention Required|Just a moment\.\.\.|Pardon Our Interruption",
    re.I,
)


class Blocked(Exception):
    """The shop refused us (401/403/429, challenge page, robots). Stop that source for this run."""


class ResponseTooLarge(ValueError):
    """The response exceeded the configured decompressed byte limit."""


class _ScopedFetcher:
    """Per-source view over a shared Fetcher with an isolated deadline."""

    def __init__(self, parent: "Fetcher", deadline: float):
        self._parent = parent
        self.deadline = deadline

    def close(self):
        pass

    def _resolve_deadline(self, deadline: float | None) -> float:
        return self.deadline if deadline is None else min(self.deadline, deadline)

    def robots(self, url: str, *, deadline: float | None = None) -> Protego | None:
        return self._parent.robots(url, deadline=self._resolve_deadline(deadline))

    def sitemaps(self, url: str, *, deadline: float | None = None) -> list[str]:
        return self._parent.sitemaps(url, deadline=self._resolve_deadline(deadline))

    def allowed(self, url: str, *, deadline: float | None = None) -> bool:
        return self._parent.allowed(url, deadline=self._resolve_deadline(deadline))

    def get(
        self,
        url: str,
        *,
        deadline: float | None = None,
        max_bytes: int | None = None,
        **kw,
    ) -> httpx.Response:
        return self._parent.get(url, deadline=self._resolve_deadline(deadline), max_bytes=max_bytes, **kw)

    def json(self, url: str, **kw):
        r = self.get(url, **kw)
        r.raise_for_status()
        return r.json()

    def text(self, url: str, **kw) -> str:
        r = self.get(url, **kw)
        r.raise_for_status()
        return r.text

    def __getattr__(self, name: str):
        return getattr(self._parent, name)


class Fetcher:
    def __init__(
        self,
        delay: float = 1.5,
        timeout: float = 25,
        max_requests: int = 5000,
        max_crawl_delay: float = 30.0,
        max_bytes: int | None = DEFAULT_MAX_BYTES,
        robots_max_bytes: int = DEFAULT_ROBOTS_MAX_BYTES,
    ):
        self.client = httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept-Language": "es-ES,es;q=0.9,fr;q=0.8,en;q=0.5"},
            timeout=timeout,
            follow_redirects=False,
        )
        self.delay = delay
        self.timeout = timeout
        self.max_requests = max_requests
        self.max_crawl_delay = max_crawl_delay
        self.max_bytes = max_bytes
        self.robots_max_bytes = robots_max_bytes
        self.requests = 0
        self._lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._robots: dict[str, Protego | None] = {}
        self._sitemaps: dict[str, list[str]] = {}
        self._last: dict[str, float] = {}
        self.deadline = float("inf")  # fallback deadline when used directly without for_source()

    def for_source(self, deadline: float) -> _ScopedFetcher:
        return _ScopedFetcher(self, deadline)

    def close(self):
        self.client.close()

    def _host_lock(self, host: str) -> threading.Lock:
        key = host.lower()
        with self._lock:
            lock = self._host_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._host_locks[key] = lock
            return lock

    def _effective_timeout(self, deadline: float, kw: dict) -> dict:
        if not math.isfinite(deadline):
            return kw
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Blocked("time budget for this source exhausted")
        out = dict(kw)
        base = out.get("timeout", self.timeout)
        if isinstance(base, (int, float)):
            out["timeout"] = min(base, remaining)
        return out

    def _get_with_redirects(
        self,
        url: str,
        *,
        max_bytes: int | None = None,
        deadline: float | None = None,
        **kw,
    ) -> httpx.Response:
        kw.pop("follow_redirects", None)
        eff_deadline = self.deadline if deadline is None else deadline
        current_url = url
        validate_url(current_url)
        for hop in range(MAX_REDIRECTS + 1):
            call_kw = self._effective_timeout(eff_deadline, kw)
            r = self._stream_get(current_url, max_bytes=max_bytes, deadline=eff_deadline, **call_kw)
            if r.status_code in REDIRECT_STATUSES:
                location = (r.headers.get("location") or "").strip()
                if not location:
                    return r
                if hop >= MAX_REDIRECTS:
                    raise httpx.TooManyRedirects(f"Exceeded {MAX_REDIRECTS} redirects for {url}")
                next_url = safe_urljoin(current_url, location)
                if not next_url:
                    raise UnsafeURLError(f"Malformed redirect Location {location!r} from {current_url}")
                validate_url(next_url)
                current_url = next_url
                continue
            return r
        raise httpx.TooManyRedirects(f"Exceeded {MAX_REDIRECTS} redirects for {url}")

    def _stream_get(
        self,
        url: str,
        *,
        max_bytes: int | None,
        deadline: float = float("inf"),
        **kw,
    ) -> httpx.Response:
        with self.client.stream("GET", url, **kw) as r:
            if r.status_code in REDIRECT_STATUSES:
                r._content = b""
                return r
            if max_bytes is not None:
                raw_len = r.headers.get("content-length")
                if raw_len is not None:
                    try:
                        content_length = int(raw_len.strip())
                    except ValueError:
                        content_length = None
                    if content_length is not None and content_length > max_bytes:
                        raise ResponseTooLarge(
                            f"response Content-Length {content_length} exceeds limit of {max_bytes} bytes for {url}"
                        )
            chunks: list[bytes] = []
            total = 0
            enc = (r.headers.get("content-encoding") or "").strip().lower()
            if max_bytes is not None and enc in ("gzip", "x-gzip"):
                dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                for raw_chunk in r.iter_raw(chunk_size=16384):
                    if time.monotonic() >= deadline:
                        raise Blocked("time budget for this source exhausted")
                    data = raw_chunk
                    while data:
                        out = dec.decompress(data, max_bytes - total + 1)
                        total += len(out)
                        if total > max_bytes:
                            raise ResponseTooLarge(f"response body exceeded limit of {max_bytes} bytes for {url}")
                        if out:
                            chunks.append(out)
                        data = dec.unconsumed_tail
                tail = dec.flush(max_bytes - total + 1)
                total += len(tail)
                if total > max_bytes:
                    raise ResponseTooLarge(f"response body exceeded limit of {max_bytes} bytes for {url}")
                if tail:
                    chunks.append(tail)
            else:
                for chunk in r.iter_bytes(chunk_size=_CHUNK_SIZE):
                    if time.monotonic() >= deadline:
                        raise Blocked("time budget for this source exhausted")
                    total += len(chunk)
                    if max_bytes is not None and total > max_bytes:
                        raise ResponseTooLarge(f"response body exceeded limit of {max_bytes} bytes for {url}")
                    chunks.append(chunk)
            r._content = b"".join(chunks)
            return r

    def _origin_base(self, url: str) -> tuple[str, str]:
        if not is_http_url(url):
            raise UnsafeURLError(f"Disallowed or malformed URL: {url!r}")
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}", parts.netloc

    def robots(self, url: str, *, deadline: float | None = None) -> Protego | None:
        eff_deadline = self.deadline if deadline is None else deadline
        base, netloc = self._origin_base(url)
        with self._lock:
            if base in self._robots:
                return self._robots[base]
        with self._host_lock(netloc):
            with self._lock:
                if base in self._robots:
                    return self._robots[base]
            robots_url = base + "/robots.txt"
            validate_url(robots_url)
            try:
                r = self._get_with_redirects(robots_url, max_bytes=self.robots_max_bytes, deadline=eff_deadline)
                rp = Protego.parse(r.text) if r.status_code == 200 else None
            except httpx.TimeoutException:
                if time.monotonic() >= eff_deadline:
                    raise Blocked("time budget for this source exhausted") from None
                rp = None
            except (httpx.HTTPError, ResponseTooLarge):
                rp = None
            with self._lock:
                self._robots[base] = rp
            return rp

    def sitemaps(self, url: str, *, deadline: float | None = None) -> list[str]:
        base, _ = self._origin_base(url)
        with self._lock:
            cached = self._sitemaps.get(base)
            if cached is not None:
                return list(cached)
        rp = self.robots(url, deadline=deadline)
        found = list(rp.sitemaps) if rp else []
        with self._lock:
            self._sitemaps.setdefault(base, found)
            return list(self._sitemaps[base])

    def allowed(self, url: str, *, deadline: float | None = None) -> bool:
        rp = self.robots(url, deadline=deadline)
        return rp is None or rp.can_fetch(url, ROBOTS_AGENT)

    def _host_delay(self, url: str, *, deadline: float) -> tuple[str, float]:
        host = urlsplit(url).netloc.lower()
        rp = self.robots(url, deadline=deadline)
        crawl_delay = (rp.crawl_delay(ROBOTS_AGENT) or 0) if rp else 0
        if crawl_delay > self.max_crawl_delay:
            raise Blocked(f"robots.txt crawl-delay {crawl_delay:g}s exceeds max {self.max_crawl_delay:g}s for {host}")
        return host, max(self.delay, crawl_delay)

    def _wait_locked(self, host: str, delay: float, deadline: float):
        now_m = time.monotonic()
        if now_m > deadline:
            raise Blocked("time budget for this source exhausted")
        with self._lock:
            last = self._last.get(host, 0.0)
        wait = last + delay - now_m
        if wait > 0:
            if now_m + wait > deadline:
                raise Blocked("time budget for this source exhausted")
            time.sleep(wait)
        if time.monotonic() > deadline:
            raise Blocked("time budget for this source exhausted")

    def _wait(self, url: str, *, deadline: float | None = None):
        eff_deadline = self.deadline if deadline is None else deadline
        host, delay = self._host_delay(url, deadline=eff_deadline)
        with self._host_lock(host):
            self._wait_locked(host, delay, eff_deadline)
            with self._lock:
                self._last[host] = time.monotonic()

    def get(
        self,
        url: str,
        *,
        deadline: float | None = None,
        max_bytes: int | None = None,
        **kw,
    ) -> httpx.Response:
        validate_url(url)
        eff_deadline = self.deadline if deadline is None else deadline
        if time.monotonic() > eff_deadline:
            raise Blocked("time budget for this source exhausted")
        if not self.allowed(url, deadline=eff_deadline):
            raise Blocked(f"robots.txt disallows {url}")
        host, delay = self._host_delay(url, deadline=eff_deadline)
        limit = self.max_bytes if max_bytes is None else max_bytes
        host_lock = self._host_lock(host)
        for attempt in (1, 2):
            with host_lock:
                with self._lock:
                    if self.requests >= self.max_requests:
                        raise Blocked("request budget for this run exhausted")
                self._wait_locked(host, delay, eff_deadline)
                with self._lock:
                    if self.requests >= self.max_requests:
                        raise Blocked("request budget for this run exhausted")
                    self.requests += 1
                try:
                    r = self._get_with_redirects(url, max_bytes=limit, deadline=eff_deadline, **kw)
                except httpx.TimeoutException:
                    if time.monotonic() >= eff_deadline:
                        raise Blocked("time budget for this source exhausted") from None
                    if attempt == 2:
                        raise
                    continue
                except httpx.TransportError:
                    if time.monotonic() >= eff_deadline:
                        raise Blocked("time budget for this source exhausted") from None
                    if attempt == 2:
                        raise
                    continue
                finally:
                    with self._lock:
                        self._last[host] = time.monotonic()
            if r.status_code in (401, 403, 429) or (r.status_code == 202 and not r.text.strip()):
                raise Blocked(f"HTTP {r.status_code} for {url}")
            if r.status_code >= 500 and attempt == 1:
                if time.monotonic() >= eff_deadline:
                    raise Blocked("time budget for this source exhausted")
                continue
            if r.status_code < 400 and len(r.text) < 30000 and BLOCK_MARKERS.search(r.text):
                raise Blocked(f"challenge page for {url}")
            return r
        return r

    def json(self, url: str, **kw):
        r = self.get(url, **kw)
        r.raise_for_status()
        return r.json()

    def text(self, url: str, **kw) -> str:
        r = self.get(url, **kw)
        r.raise_for_status()
        return r.text
