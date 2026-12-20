"""Polite HTTP: Chrome TLS impersonation, robots.txt, per-host spacing, stop on refusal."""

import re
import time
from urllib.parse import urlsplit

from curl_cffi import requests as cr
from protego import Protego

ROBOTS_AGENT = "SupplementsPrice"
DEFAULT_HEADERS = {"Accept-Language": "es-ES,es;q=0.9,fr;q=0.8,en;q=0.7"}

BLOCK_MARKERS = re.compile(
    r"cf-chl-|challenge-platform|captcha-delivery|datadome|px-captcha|/distil/|"
    r"Access Denied</title>|Attention Required|Just a moment\.\.\.|Pardon Our Interruption",
    re.I,
)


class Blocked(Exception):
    """The shop refused us (401/403/429, challenge page, robots). Stop that source for this run."""


class Fetcher:
    def __init__(self, delay: float = 1.5, timeout: float = 25, max_requests: int = 5000, impersonate: str = "chrome"):
        self.delay = delay
        self.timeout = timeout
        self.max_requests = max_requests
        self.impersonate = impersonate
        self.requests = 0
        self._sessions: dict[str, cr.Session] = {}
        self._robots: dict[str, Protego | None] = {}
        self._last: dict[str, float] = {}
        self.deadline = float("inf")  # set per source by the collector

    def _session(self, url: str) -> cr.Session:
        host = urlsplit(url).netloc
        if host not in self._sessions:
            self._sessions[host] = cr.Session(impersonate=self.impersonate)
        return self._sessions[host]

    def close(self):
        for session in self._sessions.values():
            try:
                session.close()
            except Exception:  # noqa: BLE001 - ensure all remaining sessions are still closed
                pass
        self._sessions.clear()

    def robots(self, url: str) -> Protego | None:
        base = "{0.scheme}://{0.netloc}".format(urlsplit(url))
        if base not in self._robots:
            try:
                r = self._session(base).get(
                    base + "/robots.txt",
                    headers=dict(DEFAULT_HEADERS),
                    timeout=self.timeout,
                    allow_redirects=True,
                )
                self._robots[base] = Protego.parse(r.text) if r.status_code == 200 else None
            except cr.RequestsError:
                self._robots[base] = None
        return self._robots[base]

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

    def get(self, url: str, **kw) -> cr.Response:
        if not self.allowed(url):
            raise Blocked(f"robots.txt disallows {url}")
        if self.requests >= self.max_requests:
            raise Blocked("request budget for this run exhausted")
        if time.monotonic() > self.deadline:
            raise Blocked("time budget for this source exhausted")
        headers = {**DEFAULT_HEADERS, **(kw.pop("headers", None) or {})}
        kw.setdefault("timeout", self.timeout)
        kw.setdefault("allow_redirects", True)
        session = self._session(url)
        for attempt in (1, 2):
            self._wait(url)
            self.requests += 1
            try:
                r = session.get(url, headers=headers, **kw)
            except cr.RequestsError:
                if attempt == 2:
                    raise
                continue
            if r.status_code in (401, 403, 429):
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
