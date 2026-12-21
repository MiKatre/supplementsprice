import http.server
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from supps import browser as browser_mod
from supps.adapters import amazon, jsonld
from supps.http import USER_AGENT, Blocked, Fetcher, ResponseTooLarge


def test_fetcher_live_local_http_server():
    seen_ua: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_ua.append(self.headers.get("User-Agent", ""))
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
            elif self.path == "/ok":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<html><title>Creatina 500g</title></html>")
            elif self.path == "/forbidden":
                self.send_response(403)
                self.end_headers()
                self.wfile.write(b"forbidden")
            elif self.path == "/ratelimit":
                self.send_response(429)
                self.end_headers()
                self.wfile.write(b"slow down")
            elif self.path == "/waf-202":
                self.send_response(202)
                self.end_headers()
            elif self.path == "/challenge":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<html><title>Just a moment...</title><body>cf-chl-opt</body></html>")
            elif self.path == "/px":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"<html><body><div class='px-captcha'>verify</div></body></html>")

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    f = Fetcher(delay=0)
    try:
        base = f"http://127.0.0.1:{port}"
        assert "Creatina 500g" in f.text(f"{base}/ok")
        assert seen_ua and all(ua == USER_AGENT for ua in seen_ua)
        with pytest.raises(Blocked, match="HTTP 403"):
            f.get(f"{base}/forbidden")
        with pytest.raises(Blocked, match="HTTP 429"):
            f.get(f"{base}/ratelimit")
        with pytest.raises(Blocked, match="HTTP 202"):
            f.get(f"{base}/waf-202")
        with pytest.raises(Blocked, match="challenge page"):
            f.get(f"{base}/challenge")
        with pytest.raises(Blocked, match="challenge page"):
            f.get(f"{base}/px")
    finally:
        f.close()
        srv.shutdown()
        srv.server_close()


def test_browser_launches_without_ua_or_plugin_spoofing(monkeypatch):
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
        assert "user_agent" not in ctx.kwargs
        ctx.add_init_script.assert_not_called()


@pytest.mark.parametrize(
    "title",
    [
        "Lo sentimos.",
        "Toutes nos excuses",
        "Sorry! Something went wrong!",
    ],
)
def test_amazon_collect_raises_blocked_on_sorry_titles(title):
    browser = SimpleNamespace(
        goto=lambda url, settle=1.5: None,
        eval=lambda js: [],
        page=SimpleNamespace(title=lambda: title, url="https://www.amazon.es/s?k=creatina"),
    )
    src = {
        "id": "amazon-es",
        "market": "ES",
        "base": "https://www.amazon.es",
        "queries": ["creatina monohidrato"],
    }
    with pytest.raises(Blocked, match="Amazon bot wall"):
        amazon.collect(src, browser, "2026-12-20T00:00:00+00:00")


def test_amazon_collect_raises_runtime_error_on_non_sorry_empty_page():
    browser = SimpleNamespace(
        goto=lambda url, settle=1.5: None,
        eval=lambda js: [],
        page=SimpleNamespace(title=lambda: "Amazon.es : creatina", url="https://www.amazon.es/s?k=creatina"),
    )
    src = {
        "id": "amazon-es",
        "market": "ES",
        "base": "https://www.amazon.es",
        "queries": ["creatina monohidrato"],
    }
    with pytest.raises(RuntimeError, match="no results on"):
        amazon.collect(src, browser, "2026-12-20T00:00:00+00:00")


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


def test_jsonld_collect_surfaces_non_blocked_error_when_all_products_fail():
    class ProductFailFetch:
        def allowed(self, url):
            return True

        def text(self, url):
            if "/cat" in url:
                return '<a href="/p/creatina-monohidrato-500g">Creatina</a>'
            raise ConnectionError("product 502")

    src = {
        "id": "shop",
        "market": "ES",
        "categories": ["https://shop.example/cat"],
    }
    with pytest.raises(RuntimeError, match="ConnectionError: product 502"):
        jsonld.collect(src, ProductFailFetch(), "2026-12-20T00:00:00+00:00")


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


def test_fetcher_rejects_oversized_responses():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
            elif self.path == "/small":
                payload = b"ok" * 10
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            elif self.path == "/too-big-cl":
                payload = b"x" * 2048
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            elif self.path == "/too-big-stream":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"y" * 2048)

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    f = Fetcher(delay=0, max_bytes=256)
    try:
        base = f"http://127.0.0.1:{port}"
        assert f.text(f"{base}/small") == "ok" * 10
        with pytest.raises(ResponseTooLarge):
            f.get(f"{base}/too-big-cl")
        with pytest.raises(ResponseTooLarge):
            f.get(f"{base}/too-big-stream")
        # Per-call override allows larger responses when explicitly requested.
        assert len(f.get(f"{base}/too-big-cl", max_bytes=4096).content) == 2048
    finally:
        f.close()
        srv.shutdown()
        srv.server_close()

