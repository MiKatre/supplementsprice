"""Polite HTTP: identified User-Agent, robots.txt, per-host spacing, stop on refusal."""

import re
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
        self.max_requests = max_requests
        self.max_crawl_delay = max_crawl_delay
        self.max_bytes = max_bytes
        self.robots_max_bytes = robots_max_bytes
        self.requests = 0
        self._robots: dict[str, Protego | None] = {}
        self._sitemaps: dict[str, list[str]] = {}
        self._last: dict[str, float] = {}
        self.deadline = float("inf")  # set per source by the collector

    def close(self):
        self.client.close()

    def _get_with_redirects(self, url: str, *, max_bytes: int | None = None, **kw) -> httpx.Response:
        kw.pop("follow_redirects", None)
        current_url = url
        validate_url(current_url)
        for hop in range(MAX_REDIRECTS + 1):
            r = self._stream_get(current_url, max_bytes=max_bytes, **kw)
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

    def _stream_get(self, url: str, *, max_bytes: int | None, **kw) -> httpx.Response:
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
                    total += len(chunk)
                    if max_bytes is not None and total > max_bytes:
                        raise ResponseTooLarge(f"response body exceeded limit of {max_bytes} bytes for {url}")
                    chunks.append(chunk)
            r._content = b"".join(chunks)
            return r

    def _origin_base(self, url: str) -> str:
        if not is_http_url(url):
            raise UnsafeURLError(f"Disallowed or malformed URL: {url!r}")
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.netloc}"

    def robots(self, url: str) -> Protego | None:
        base = self._origin_base(url)
        if base not in self._robots:
            robots_url = base + "/robots.txt"
            validate_url(robots_url)
            try:
                r = self._get_with_redirects(robots_url, max_bytes=self.robots_max_bytes)
                self._robots[base] = Protego.parse(r.text) if r.status_code == 200 else None
            except (httpx.HTTPError, ResponseTooLarge):
                self._robots[base] = None
        return self._robots[base]

    def sitemaps(self, url: str) -> list[str]:
        base = self._origin_base(url)
        if base not in self._sitemaps:
            rp = self.robots(url)
            self._sitemaps[base] = list(rp.sitemaps) if rp else []
        return list(self._sitemaps[base])

    def allowed(self, url: str) -> bool:
        rp = self.robots(url)
        return rp is None or rp.can_fetch(url, ROBOTS_AGENT)

    def _wait(self, url: str):
        host = urlsplit(url).netloc
        rp = self.robots(url)
        crawl_delay = (rp.crawl_delay(ROBOTS_AGENT) or 0) if rp else 0
        if crawl_delay > self.max_crawl_delay:
            raise Blocked(f"robots.txt crawl-delay {crawl_delay:g}s exceeds max {self.max_crawl_delay:g}s for {host}")
        delay = max(self.delay, crawl_delay)
        now = time.monotonic()
        if now > self.deadline:
            raise Blocked("time budget for this source exhausted")
        wait = self._last.get(host, 0) + delay - now
        if wait > 0:
            if now + wait > self.deadline:
                raise Blocked("time budget for this source exhausted")
            time.sleep(wait)
        self._last[host] = time.monotonic()

    def get(self, url: str, *, max_bytes: int | None = None, **kw) -> httpx.Response:
        validate_url(url)
        if not self.allowed(url):
            raise Blocked(f"robots.txt disallows {url}")
        limit = self.max_bytes if max_bytes is None else max_bytes
        for attempt in (1, 2):
            if self.requests >= self.max_requests:
                raise Blocked("request budget for this run exhausted")
            if time.monotonic() > self.deadline:
                raise Blocked("time budget for this source exhausted")
            self._wait(url)
            self.requests += 1
            try:
                r = self._get_with_redirects(url, max_bytes=limit, **kw)
            except httpx.TransportError:
                if attempt == 2:
                    raise
                continue
            if r.status_code in (401, 403, 429) or (r.status_code == 202 and not r.text.strip()):
                raise Blocked(f"HTTP {r.status_code} for {url}")
            if r.status_code >= 500 and attempt == 1:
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
