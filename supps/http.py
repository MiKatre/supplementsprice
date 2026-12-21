"""Polite HTTP: identified User-Agent, robots.txt, per-host spacing, stop on refusal."""

import re
import time
from urllib.parse import urlsplit

import httpx
from protego import Protego

USER_AGENT = "SupplementsPrice/0.1 (+https://github.com/MiKatre/supplementsprice)"
ROBOTS_AGENT = "SupplementsPrice"

DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_ROBOTS_MAX_BYTES = 512 * 1024
_CHUNK_SIZE = 65536

BLOCK_MARKERS = re.compile(
    r"cf-chl-|challenge-platform|captcha-delivery|datadome|px-captcha|/distil/|"
    r"Access Denied</title>|Attention Required|Just a moment\.\.\.|Pardon Our Interruption",
    re.I,
)


class Blocked(Exception):
    """The shop refused us (401/403/429, challenge page, robots). Stop that source for this run."""


class ResponseTooLarge(Exception):
    """The response exceeded the configured decompressed byte limit."""


class Fetcher:
    def __init__(
        self,
        delay: float = 1.5,
        timeout: float = 25,
        max_requests: int = 5000,
        max_bytes: int = DEFAULT_MAX_BYTES,
        robots_max_bytes: int = DEFAULT_ROBOTS_MAX_BYTES,
    ):
        self.client = httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept-Language": "es-ES,es;q=0.9,fr;q=0.8,en;q=0.5"},
            timeout=timeout,
            follow_redirects=True,
        )
        self.delay = delay
        self.max_requests = max_requests
        self.max_bytes = max_bytes
        self.robots_max_bytes = robots_max_bytes
        self.requests = 0
        self._robots: dict[str, Protego | None] = {}
        self._sitemaps: dict[str, list[str]] = {}
        self._last: dict[str, float] = {}
        self.deadline = float("inf")  # set per source by the collector

    def close(self):
        self.client.close()

    def _stream_get(self, url: str, *, max_bytes: int, **kw) -> httpx.Response:
        with self.client.stream("GET", url, **kw) as r:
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
            for chunk in r.iter_bytes(chunk_size=_CHUNK_SIZE):
                total += len(chunk)
                if total > max_bytes:
                    raise ResponseTooLarge(f"response body exceeded limit of {max_bytes} bytes for {url}")
                chunks.append(chunk)
            r._content = b"".join(chunks)
            return r

    def robots(self, url: str) -> Protego | None:
        base = "{0.scheme}://{0.netloc}".format(urlsplit(url))
        if base not in self._robots:
            try:
                r = self._stream_get(base + "/robots.txt", max_bytes=self.robots_max_bytes)
                self._robots[base] = Protego.parse(r.text) if r.status_code == 200 else None
            except (httpx.HTTPError, ResponseTooLarge):
                self._robots[base] = None
        return self._robots[base]

    def sitemaps(self, url: str) -> list[str]:
        base = "{0.scheme}://{0.netloc}".format(urlsplit(url))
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
        delay = max(self.delay, (rp.crawl_delay(ROBOTS_AGENT) or 0) if rp else 0)
        wait = self._last.get(host, 0) + delay - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._last[host] = time.monotonic()

    def get(self, url: str, **kw) -> httpx.Response:
        if not self.allowed(url):
            raise Blocked(f"robots.txt disallows {url}")
        if self.requests >= self.max_requests:
            raise Blocked("request budget for this run exhausted")
        if time.monotonic() > self.deadline:
            raise Blocked("time budget for this source exhausted")
        for attempt in (1, 2):
            self._wait(url)
            self.requests += 1
            try:
                r = self._stream_get(url, max_bytes=self.max_bytes, **kw)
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
