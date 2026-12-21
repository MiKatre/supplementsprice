"""A real Chromium for shops that only serve browsers. Same manners as the HTTP fetcher:
robots.txt, spacing between page loads, and stop at the first refusal or challenge page.

On CI it runs headed under xvfb (HEADED=1): a normal desktop Chrome, nothing spoofed.
"""

import json
import math
import os
import re
import time
from urllib.parse import urlsplit

from .http import Blocked, Fetcher
from .netsec import UnsafeURLError, validate_url

_FETCH_JS = """async ([u, ms]) => {
    const opts = {credentials: 'include'};
    if (ms != null && typeof AbortSignal !== 'undefined' && AbortSignal.timeout) {
        opts.signal = AbortSignal.timeout(ms);
    }
    const r = await fetch(u, opts);
    return [r.status, await r.text(), r.url || ''];
}"""


def _validate_page_urls(resp, page):
    for candidate in (getattr(resp, "url", None), getattr(page, "url", None)):
        if isinstance(candidate, str) and candidate and candidate != "about:blank":
            validate_url(candidate)

CHALLENGE = re.compile(
    r"attention required|access denied|robot check|are you a robot|captcha|"
    r"enter the characters you see|verify you are human|unusual traffic|pardon our interruption|"
    r"request unsuccessful|incapsula|perimeterx|px-captcha|datadome|waf\b|"
    r"continuer vos achats|continue shopping|seguir comprando|cliquez sur le bouton ci-dessous|"
    r"click the button below to continue",
    re.I,
)


INTERSTITIAL = re.compile(
    r"just a moment|checking your browser|^(un momento|un instant|one moment|momentito|please wait|espere)",
    re.I,
)


class Browser:
    def __init__(
        self,
        delay: float = 2.5,
        max_pages: int = 1500,
        robots: Fetcher | None = None,
        interstitial_timeout: float = 10.0,
        interstitial_poll: float = 1.0,
    ):
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.launch(
            headless=os.environ.get("HEADED") != "1",
            args=["--disable-blink-features=AutomationControlled"],
        )
        self.context = self._new_context()
        self.page = self.context.new_page()
        self.delay = delay
        self.max_pages = max_pages
        self.interstitial_timeout = interstitial_timeout
        self.interstitial_poll = interstitial_poll
        self.pages = 0
        self._owns_robots = robots is None
        self.robots = robots if robots is not None else Fetcher()
        self._last = 0.0
        self._origins: set[str] = set()
        self._canonical: dict[str, str] = {}
        self.deadline = float("inf")  # set per source by the collector

    def _handle_route(self, route):
        req_url = route.request.url
        if isinstance(req_url, str) and req_url.startswith(("blob:", "data:")):
            route.continue_()
            return
        try:
            validate_url(req_url)
        except UnsafeURLError:
            route.abort()
            return
        route.continue_()

    def _new_context(self):
        context = self.browser.new_context(
            locale="es-ES",
            timezone_id="Europe/Madrid",
            viewport={"width": 1366, "height": 900},
        )
        context.set_default_timeout(30000)
        context.set_default_navigation_timeout(45000)
        context.route("**/*", self._handle_route)
        return context

    def _remaining_ms(self, cap_ms: int) -> int:
        if not math.isfinite(self.deadline):
            return cap_ms
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise Blocked("time budget for this source exhausted")
        return max(1, min(cap_ms, int(remaining * 1000)))

    def _sleep_gap(self):
        now_m = time.monotonic()
        if now_m > self.deadline:
            raise Blocked("time budget for this source exhausted")
        gap = self._last + self.delay - now_m
        if gap > 0:
            if now_m + gap > self.deadline:
                raise Blocked("time budget for this source exhausted")
            time.sleep(gap)
        if time.monotonic() > self.deadline:
            raise Blocked("time budget for this source exhausted")

    def fresh(self):
        """New browser context (no cookies) for a second attempt at a source that challenged us."""
        self.context.close()
        self.context = self._new_context()
        self.page = self.context.new_page()
        self._origins.clear()
        self._canonical.clear()

    def close(self):
        try:
            self.context.close()
            self.browser.close()
        finally:
            self._pw.stop()
            if self._owns_robots:
                self.robots.close()

    def _robots_allowed(self, url: str) -> bool:
        try:
            return self.robots.allowed(url, deadline=self.deadline)
        except TypeError:
            return self.robots.allowed(url)

    def goto(self, url: str, wait: str = "domcontentloaded", settle: float = 1.0):
        validate_url(url)
        if time.monotonic() > self.deadline:
            raise Blocked("time budget for this source exhausted")
        if not self._robots_allowed(url):
            raise Blocked(f"robots.txt disallows {url}")
        if self.pages >= self.max_pages:
            raise Blocked("page budget for this run exhausted")
        self._sleep_gap()
        self.pages += 1
        timeout_ms = self._remaining_ms(45000)
        try:
            resp = self.page.goto(url, wait_until=wait, timeout=timeout_ms)
        except Exception:
            if time.monotonic() >= self.deadline:
                raise Blocked("time budget for this source exhausted") from None
            raise
        _validate_page_urls(resp, self.page)
        self._last = time.monotonic()
        if settle:
            self.page.wait_for_timeout(self._remaining_ms(int(settle * 1000)))
        _validate_page_urls(None, self.page)
        status = resp.status if resp else 0
        title = self.page.title()
        is_challenge = bool(CHALLENGE.search(title))
        is_interstitial = bool(INTERSTITIAL.search(title)) or (status == 503 and not title.strip())
        if not is_challenge and status != 401 and is_interstitial:
            # Auto-clearing interstitials ("checking your browser", blank 503) clear on their own.
            # Poll until interstitial_timeout or self.deadline expires; never click anything.
            poll = self.interstitial_poll if self.interstitial_poll > 0 else self.interstitial_timeout
            wait_deadline = min(time.monotonic() + self.interstitial_timeout, self.deadline)
            waited = 0.0
            while True:
                remaining = min(self.interstitial_timeout - waited, wait_deadline - time.monotonic())
                if remaining <= 0:
                    break
                step = min(poll, remaining)
                ms = int(step * 1000)
                if ms <= 0:
                    break
                self.page.wait_for_timeout(ms)
                waited += step
                title = self.page.title()
                if title.strip() and not (CHALLENGE.search(title) or INTERSTITIAL.search(title)):
                    status = 200
                    if math.isfinite(self.deadline):
                        self.page.wait_for_load_state("domcontentloaded", timeout=self._remaining_ms(30000))
                    else:
                        self.page.wait_for_load_state("domcontentloaded")
                    break
                if CHALLENGE.search(title):
                    break
        if status in (401, 403, 429, 503) or CHALLENGE.search(title) or INTERSTITIAL.search(title):
            raise Blocked(f"HTTP {status} / '{title[:60]}' for {url}")
        _validate_page_urls(None, self.page)
        head = self.page.evaluate("document.body ? document.body.innerText.slice(0, 600) : ''")
        if (CHALLENGE.search(head) or INTERSTITIAL.search(head)) and len(head) < 600:
            raise Blocked(f"challenge page at {url}: {head[:80]!r}")
        return resp

    def eval(self, js: str, arg=None):
        return self.page.evaluate(js, arg)

    def page_text(self) -> str:
        """Whole page text including collapsed tabs (nutrition tables hide in those)."""
        return self.page.evaluate("document.body ? document.body.textContent.replace(/\\s+/g, ' ') : ''")

    def _fetch(self, url: str) -> str:
        """GET from inside the page (real Chrome, same cookies). Opens the shop's home page first so any
        interstitial check runs once, like a person landing on the site."""
        validate_url(url)
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
        if origin not in self._origins:
            self.goto(origin + "/", settle=1.5)
            self._origins.add(origin)
            landed = self.page.evaluate("location.origin")
            # e.g. inshape-nutrition.com -> www.inshape-nutrition.com
            if landed and landed != "null" and landed != origin:
                validate_url(landed)
                self._canonical[origin] = landed
        if origin in self._canonical:
            url = self._canonical[origin] + url[len(origin):]
        elif self.page.evaluate("location.origin") != origin:
            self.goto(origin + "/", settle=1.0)
        validate_url(url)
        if time.monotonic() > self.deadline:
            raise Blocked("time budget for this source exhausted")
        if not self._robots_allowed(url):
            raise Blocked(f"robots.txt disallows {url}")
        if self.pages >= self.max_pages:
            raise Blocked("page budget for this run exhausted")
        self._sleep_gap()
        self.pages += 1
        timeout_ms = self._remaining_ms(45000) if math.isfinite(self.deadline) else None
        try:
            res = self.page.evaluate(_FETCH_JS, [url, timeout_ms])
        except Exception:
            if time.monotonic() >= self.deadline:
                raise Blocked("time budget for this source exhausted") from None
            raise
        self._last = time.monotonic()
        if len(res) == 2:
            status, body = res
            final_url = ""
        else:
            status, body, final_url = res
        if isinstance(final_url, str) and final_url:
            validate_url(final_url)
        if status in (401, 403, 429):
            raise Blocked(f"HTTP {status} (in-browser) for {url}")
        if status >= 400:
            raise RuntimeError(f"HTTP {status} for {url}")
        return body

    def json(self, url: str):
        return json.loads(self._fetch(url))

    def text(self, url: str) -> str:
        return self._fetch(url)

    def scroll(self, times: int = 6, pause: float = 0.7):
        for _ in range(times):
            if time.monotonic() >= self.deadline:
                raise Blocked("time budget for this source exhausted")
            self.page.mouse.wheel(0, 2500)
            self.page.wait_for_timeout(self._remaining_ms(int(pause * 1000)))
