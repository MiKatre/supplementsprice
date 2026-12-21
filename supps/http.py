"""Polite HTTP: identified User-Agent, robots.txt, per-host spacing, stop on refusal."""

import re
import time
from urllib.parse import urlsplit

import httpx
from protego import Protego

USER_AGENT = "SupplementsPrice/0.1 (+https://github.com/MiKatre/supplementsprice)"
ROBOTS_AGENT = "SupplementsPrice"
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB

BLOCK_MARKERS = re.compile(
    r"cf-chl-|challenge-platform|captcha-delivery|datadome|px-captcha|/distil/|"
    r"Access Denied</title>|Attention Required|Just a moment\.\.\.|Pardon Our Interruption",
    re.I,
)


class Blocked(Exception):
    """The shop refused us (401/403/429, challenge page, robots). Stop that source for this run."""


class ResponseTooLarge(ValueError):
    """Response body exceeded the configured maximum byte size."""


class Fetcher:
    def __init__(
        self,
        delay: float = 1.5,
        timeout: float = 25,
        max_requests: int = 5000,
        max_bytes: int | None = DEFAULT_MAX_BYTES,
    ):
        self.client = httpx.Client(
            headers={"User-Agent": USER_AGENT, "Accept-Language": "es-ES,es;q=0.9,fr;q=0.8,en;q=0.5"},
            timeout=timeout,
            follow_redirects=True,
        )
        self.delay = delay
        self.max_requests = max_requests
        self.max_bytes = max_bytes
        self.requests = 0
        self._robots: dict[str, Protego | None] = {}
        self._sitemaps: dict[str, list[str]] = {}
        self._last: dict[str, float] = {}
        self.deadline = float("inf")  # set per source by the collector

    def close(self):
        self.client.close()

    def robots(self, url: str) -> Protego | None:
        base = "{0.scheme}://{0.netloc}".format(urlsplit(url))
        if base not in self._robots:
            try:
                r = self.client.get(base + "/robots.txt")
                self._robots[base] = Protego.parse(r.text) if r.status_code == 200 else None
            except httpx.HTTPError:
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

    def get(self, url: str, *, max_bytes: int | None = None, **kw) -> httpx.Response:
        if not self.allowed(url):
            raise Blocked(f"robots.txt disallows {url}")
        if self.requests >= self.max_requests:
            raise Blocked("request budget for this run exhausted")
        if time.monotonic() > self.deadline:
            raise Blocked("time budget for this source exhausted")
        limit = self.max_bytes if max_bytes is None else max_bytes
        for attempt in (1, 2):
            self._wait(url)
            self.requests += 1
            try:
                with self.client.stream("GET", url, **kw) as resp:
                    cl = resp.headers.get("content-length")
                    if limit is not None and cl and cl.strip().isdigit() and int(cl.strip()) > limit:
                        raise ResponseTooLarge(f"response exceeds {limit} bytes for {url}")
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes():
                        total += len(chunk)
                        if limit is not None and total > limit:
                            raise ResponseTooLarge(f"response exceeds {limit} bytes for {url}")
                        chunks.append(chunk)
                    r = httpx.Response(
                        status_code=resp.status_code,
                        headers=resp.headers,
                        content=b"".join(chunks),
                        request=resp.request,
                        extensions=resp.extensions,
                    )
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
