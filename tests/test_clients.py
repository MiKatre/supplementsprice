from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from supps import browser as browser_mod
from supps import http as http_mod
from supps.adapters import jsonld
from supps.http import Blocked, Fetcher


def _response(status_code: int = 200, text: str = "<html><body>ok</body></html>"):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.raise_for_status = MagicMock()
    resp.json = MagicMock(return_value={"ok": True})
    return resp


def test_fetcher_uses_per_host_chrome_sessions_and_closes_all(monkeypatch):
    created: list[MagicMock] = []

    def fake_session(*, impersonate):
        sess = MagicMock()
        sess.impersonate = impersonate
        sess.get.side_effect = lambda url, **kw: (
            _response(404, "") if url.endswith("/robots.txt") else _response(200, "<html>ok</html>")
        )
        created.append(sess)
        return sess

    monkeypatch.setattr(http_mod.cr, "Session", fake_session)

    f = Fetcher(delay=0)
    assert f.text("https://shop-a.example/p/1") == "<html>ok</html>"
    assert f.text("https://shop-a.example/p/2") == "<html>ok</html>"
    assert f.text("https://shop-b.example/p/1") == "<html>ok</html>"

    assert len(created) == 2
    assert all(s.impersonate == "chrome" for s in created)
    # Default Accept-Language is sent without overriding User-Agent
    _, call_kw = created[0].get.call_args
    assert "Accept-Language" in call_kw["headers"]
    assert "User-Agent" not in call_kw["headers"]

    f.close()
    assert all(s.close.call_count == 1 for s in created)
    assert f._sessions == {}


@pytest.mark.parametrize("status", [401, 403, 429])
def test_fetcher_raises_blocked_on_refusal_status(monkeypatch, status):
    sess = MagicMock()
    sess.get.side_effect = lambda url, **kw: (
        _response(404, "") if url.endswith("/robots.txt") else _response(status, "forbidden")
    )
    monkeypatch.setattr(http_mod.cr, "Session", lambda **kw: sess)

    f = Fetcher(delay=0)
    with pytest.raises(Blocked, match=f"HTTP {status}"):
        f.get("https://shop.example/creatina")
    f.close()


@pytest.mark.parametrize(
    "html",
    [
        "<html><head><title>Just a moment...</title></head><body>cf-chl-bypass</body></html>",
        "<html><head><title>Access Denied</title></head><body>blocked</body></html>",
        "<html><body><div class='px-captcha'>verify</div></body></html>",
    ],
)
def test_fetcher_raises_blocked_on_short_challenge_html(monkeypatch, html):
    sess = MagicMock()
    sess.get.side_effect = lambda url, **kw: (
        _response(404, "") if url.endswith("/robots.txt") else _response(200, html)
    )
    monkeypatch.setattr(http_mod.cr, "Session", lambda **kw: sess)

    f = Fetcher(delay=0)
    with pytest.raises(Blocked, match="challenge page"):
        f.get("https://shop.example/whey")
    f.close()


def test_fetcher_allows_normal_html(monkeypatch):
    body = "<html><head><title>Creatina Monohidrato 500g</title></head><body><p>19.90 EUR</p></body></html>"
    sess = MagicMock()
    sess.get.side_effect = lambda url, **kw: (
        _response(404, "") if url.endswith("/robots.txt") else _response(200, body)
    )
    monkeypatch.setattr(http_mod.cr, "Session", lambda **kw: sess)

    f = Fetcher(delay=0)
    assert f.text("https://shop.example/creatina") == body
    f.close()


@pytest.mark.parametrize(
    "title",
    [
        "Lo sentimos.",
        "Toutes nos excuses",
        "Sorry! Something went wrong!",
        "Just a moment...",
    ],
)
def test_browser_challenge_matches_amazon_bot_walls(title):
    assert browser_mod.CHALLENGE.search(title) is not None


def test_browser_hardens_launch_and_contexts_in_init_and_fresh(monkeypatch):
    contexts: list[MagicMock] = []
    launch_calls: list[dict] = []

    def fake_new_context(**kw):
        ctx = MagicMock()
        ctx.kwargs = kw
        ctx.new_page.return_value = MagicMock()
        contexts.append(ctx)
        return ctx

    fake_browser = MagicMock()
    fake_browser.new_context.side_effect = fake_new_context

    fake_chromium = MagicMock()
    fake_chromium.launch.side_effect = lambda **kw: (launch_calls.append(kw), fake_browser)[1]

    fake_pw = MagicMock()
    fake_pw.chromium = fake_chromium

    fake_sync_pw = MagicMock()
    fake_sync_pw.return_value.start.return_value = fake_pw

    import playwright.sync_api as pw_sync

    monkeypatch.setattr(pw_sync, "sync_playwright", fake_sync_pw)

    b = browser_mod.Browser(delay=0)
    b.fresh()
    b.close()

    assert launch_calls == [{"headless": True, "args": ["--disable-blink-features=AutomationControlled"]}]
    assert len(contexts) == 2
    for ctx in contexts:
        assert "Chrome/" in ctx.kwargs["user_agent"]
        assert "Accept-Language" in ctx.kwargs["extra_http_headers"]
        ctx.add_init_script.assert_called_once_with(browser_mod.INIT_SCRIPT)
        assert "navigator, 'webdriver'" in browser_mod.INIT_SCRIPT
        assert "navigator, 'languages'" in browser_mod.INIT_SCRIPT
        assert "navigator, 'plugins'" in browser_mod.INIT_SCRIPT
        assert "window.chrome" in browser_mod.INIT_SCRIPT


def test_browser_goto_raises_blocked_on_amazon_titles():
    b = browser_mod.Browser.__new__(browser_mod.Browser)
    b.robots = SimpleNamespace(allowed=lambda url: True)
    b.max_pages = 100
    b.pages = 0
    b.deadline = float("inf")
    b._last = 0.0
    b.delay = 0.0

    page = MagicMock()
    page.goto.return_value = SimpleNamespace(status=200)
    page.title.return_value = "Lo sentimos."
    b.page = page

    with pytest.raises(Blocked, match="Lo sentimos"):
        b.goto("https://www.amazon.es/s?k=creatina", settle=0)


def test_jsonld_collect_surfaces_non_blocked_error_when_all_categories_fail():
    class FailingFetch:
        def allowed(self, url):
            return True

        def text(self, url):
            raise TimeoutError(f"timed out fetching {url}")

    src = {
        "id": "masmusculo",
        "market": "ES",
        "categories": ["https://shop.example/creatina", "https://shop.example/whey"],
    }
    with pytest.raises(RuntimeError, match="TimeoutError: timed out fetching"):
        jsonld.collect(src, FailingFetch(), "2026-12-20T00:00:00+00:00")


def test_jsonld_collect_reraises_blocked_directly():
    class BlockedFetch:
        def allowed(self, url):
            return True

        def text(self, url):
            raise Blocked("HTTP 403 for https://shop.example/creatina")

    src = {
        "id": "nutritienda",
        "market": "ES",
        "categories": ["https://shop.example/creatina"],
    }
    with pytest.raises(Blocked, match="HTTP 403"):
        jsonld.collect(src, BlockedFetch(), "2026-12-20T00:00:00+00:00")


def test_jsonld_collect_keeps_valid_offers_on_partial_category_failure():
    product_html = (
        '<script type="application/ld+json">'
        '{"@type": "Product", "name": "Creatina Monohidrato 500 g", '
        '"offers": {"@type": "Offer", "price": "19.90", "availability": "InStock"}}'
        "</script>"
    )

    class PartialFetch:
        def allowed(self, url):
            return True

        def text(self, url):
            if "broken-cat" in url:
                raise ConnectionError("category reset")
            if "good-cat" in url:
                return '<a href="/p/creatina-monohidrato-500g">Creatina</a>'
            return product_html

    src = {
        "id": "shop",
        "market": "ES",
        "categories": ["https://shop.example/broken-cat", "https://shop.example/good-cat"],
    }
    offers = jsonld.collect(src, PartialFetch(), "2026-12-20T00:00:00+00:00")
    assert len(offers) == 1
    assert offers[0].kind == "creatine"
    assert offers[0].price == 19.90
