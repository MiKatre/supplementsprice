import http.server
import socket
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from supps.adapters import decathlon, hsn, jsonld
from supps.browser import Browser
from supps.http import Fetcher
from supps.netsec import UnsafeURLError, host_matches, validate_url


def _public_dns(host, port, type=0):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1/admin",
        "http://0177.0.0.1/admin",
        "http://0177\u30020\u30020\u30021/admin",
        "http://012\u30020\u30020\u30021/admin",
        "http://0177\uff0e0\uff0e0\uff0e1/admin",
        "http://012.0.0.1/admin",
        "http://0x7f000001/admin",
        "http://2130706433/admin",
        "http://127.1/admin",
        "https://127.0.0.1:8443/secret",
        "http://[::1]/",
        "https://[1.2.3.4]/",
        "https://[::1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://172.16.0.5/internal",
        "http://192.168.1.10/router",
        "http://0.0.0.0/",
        "http://[::]/",
        "http://224.0.0.1/",
        "http://[ff02::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "javascript:alert(1)",
        "https://user:pass@example.com/products",
        "https://@example.com/products",
        "https://evil.com\\.shop.com/p/whey",
        "https://example.com/\r\nX-Injected: 1",
        " https://example.com/space",
        "",
    ],
)
def test_validate_url_rejects_unsafe_schemes_credentials_and_ips(bad_url):
    with pytest.raises(UnsafeURLError):
        validate_url(bad_url, resolver=_public_dns)


@pytest.mark.parametrize(
    "resolved_ip",
    ["127.0.0.1", "::1", "169.254.169.254", "10.0.0.1", "::ffff:127.0.0.1", "224.0.0.1"],
)
def test_validate_url_rejects_dns_resolving_to_non_global_ip(resolved_ip):
    def fake_dns(host, port, type=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolved_ip, port))]

    with pytest.raises(UnsafeURLError):
        validate_url("https://rebind.shop.example/product", resolver=fake_dns)


def test_host_matches_blocks_suffix_spoofing_and_allows_subdomains():
    assert host_matches("https://shop.com/p/whey", "https://www.shop.com")
    assert host_matches("https://www.shop.com/p/whey", "https://shop.com")
    assert host_matches("https://sub.shop.com/p/whey", "https://www.shop.com")
    assert not host_matches("https://evilshop.com/p/whey", "https://shop.com")
    assert not host_matches("https://evilshop.com/p/whey", "https://www.shop.com")
    assert not host_matches("https://shop.com.evil.com/p/whey", "https://shop.com")
    assert not host_matches("https://evil.com\\.shop.com/p/whey", "https://shop.com")
    assert not host_matches("https://evil.com/p", "https://www.com")
    assert not host_matches("file:///etc/passwd", "https://shop.com")


def test_fetcher_rejects_direct_unsafe_urls_and_robots():
    f = Fetcher(delay=0)
    try:
        for bad in (
            "http://127.0.0.1/",
            "http://0177.0.0.1/",
            "http://0177\u30020\u30020\u30021/",
            "http://[::1]/",
            "https://[::1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/",
            "file:///etc/passwd",
        ):
            with pytest.raises(UnsafeURLError):
                f.get(bad)
            with pytest.raises(UnsafeURLError):
                f.robots(bad)
            with pytest.raises(UnsafeURLError):
                f.sitemaps(bad)
    finally:
        f.close()


def test_fetcher_refuses_302_redirect_to_loopback_without_contacting_target(monkeypatch):
    target_hits: list[str] = []

    class TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            target_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"TOP_SECRET")

        def log_message(self, *args):
            pass

    target_srv = http.server.HTTPServer(("127.0.0.1", 0), TargetHandler)
    target_port = target_srv.server_address[1]

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
            elif self.path == "/bounce":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target_port}/secret")
                self.end_headers()
            elif self.path == "/relative":
                self.send_response(302)
                self.send_header("Location", "/final")
                self.end_headers()
            elif self.path == "/final":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok-after-redirect")
            elif self.path.startswith("/loop/"):
                n = int(self.path.rsplit("/", 1)[1])
                self.send_response(302)
                self.send_header("Location", f"/loop/{n + 1}")
                self.end_headers()

        def log_message(self, *args):
            pass

    redirect_srv = http.server.HTTPServer(("127.0.0.1", 0), RedirectHandler)
    redirect_port = redirect_srv.server_address[1]

    t1 = threading.Thread(target=target_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=redirect_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()

    allowed_prefix = f"http://127.0.0.1:{redirect_port}/"
    real_validate = validate_url

    def guarded_validate(url, **kw):
        if url.startswith(allowed_prefix):
            return url
        return real_validate(url, **kw)

    monkeypatch.setattr("supps.http.validate_url", guarded_validate)
    f = Fetcher(delay=0)
    try:
        assert f.text(f"{allowed_prefix}relative") == "ok-after-redirect"

        with pytest.raises(UnsafeURLError):
            f.get(f"{allowed_prefix}bounce")
        assert target_hits == []

        with pytest.raises(httpx.TooManyRedirects):
            f.get(f"{allowed_prefix}loop/0")
    finally:
        f.close()
        redirect_srv.shutdown()
        redirect_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()


def test_jsonld_hsn_decathlon_adapters_enforce_domain_boundaries():
    seen_jsonld: list[str] = []

    class FakeJsonldFetch:
        def allowed(self, url):
            return True

        def text(self, url):
            seen_jsonld.append(url)
            if url.endswith("/cat"):
                return (
                    '<a href="https://evilshop.com/p/creatina-500g">spoof</a>'
                    '<a href="http://127.0.0.1/p/creatina-500g">loopback</a>'
                    '<a href="file:///etc/passwd/p/creatina-500g">file</a>'
                    '<a href="/p/creatina-monohidrato-500g">good</a>'
                )
            return (
                '<script type="application/ld+json">'
                '{"@type":"Product","name":"Creatina Monohidrato 500 g",'
                '"offers":{"@type":"Offer","price":"19.90","availability":"InStock"}}'
                "</script>"
            )

    offers = jsonld.collect(
        {"id": "shop", "market": "ES", "base": "https://shop.com", "categories": ["https://shop.com/cat"]},
        FakeJsonldFetch(),
        "2026-12-20T00:00:00+00:00",
    )
    assert len(offers) == 1
    assert seen_jsonld == ["https://shop.com/cat", "https://shop.com/p/creatina-monohidrato-500g"]

    hsn_visited: list[str] = []

    class FakeHsnBrowser:
        page = SimpleNamespace(title=lambda: "Creatina")

        def goto(self, url, settle=1.0):
            hsn_visited.append(url)

        def scroll(self, n):
            pass

        def eval(self, js):
            if "querySelectorAll" in js:
                return [
                    ["https://evilhsnstore.com/marcas/hsn/creatina-500g", "Creatina"],
                    ["http://127.0.0.1/marcas/hsn/creatina-500g", "Creatina"],
                    ["file:///marcas/hsn/creatina-500g", "Creatina"],
                    ["https://www.hsnstore.com/marcas/raw-series/creatina-monohidrato", "Creatina"],
                ]
            if "h1" in js:
                return "Creatina Monohidrato 500g"
            return None

        def page_text(self):
            return ""

    hsn.collect(
        {"id": "hsn", "market": "ES", "url": "https://www.hsnstore.com", "categories": ["https://www.hsnstore.com/cat"]},
        FakeHsnBrowser(),
        "2026-12-20T00:00:00+00:00",
    )
    assert hsn_visited == [
        "https://www.hsnstore.com/cat",
        "https://www.hsnstore.com/marcas/raw-series/creatina-monohidrato",
    ]

    class FakeDecathlonBrowser:
        def goto(self, url, settle=1.5):
            pass

        def eval(self, js):
            return [
                {
                    "brand": "Evil",
                    "title": "Creatina Monohidrato 500 g",
                    "href": "https://evildecathlon.es/p/creatina",
                    "text": "19,99 €",
                },
                {
                    "brand": "Internal",
                    "title": "Creatina Monohidrato 500 g",
                    "href": "http://169.254.169.254/latest/meta-data/",
                    "text": "19,99 €",
                },
                {
                    "brand": "Domyos",
                    "title": "Creatina Monohidrato 500 g",
                    "href": "https://www.decathlon.es/es/p/creatina-500g",
                    "text": "19,99 €",
                },
            ]

    dec_offers = decathlon.collect(
        {
            "id": "decathlon-es",
            "market": "ES",
            "base": "https://www.decathlon.es",
            "categories": ["https://www.decathlon.es/es/creatina"],
        },
        FakeDecathlonBrowser(),
        "2026-12-20T00:00:00+00:00",
    )
    assert [o.url for o in dec_offers] == ["https://www.decathlon.es/es/p/creatina-500g"]


def test_browser_route_guard_and_goto_fetch_validation(monkeypatch):
    monkeypatch.setattr("supps.netsec.socket.getaddrinfo", _public_dns)
    b = Browser.__new__(Browser)
    b.page = MagicMock()
    b.robots = MagicMock(allowed=lambda u: True)
    b.pages = 0
    b.max_pages = 100
    b.deadline = float("inf")
    b.delay = 0
    b._last = 0.0
    b._origins = set()
    b._canonical = {}

    for bad in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data/", "file:///etc/passwd"):
        with pytest.raises(UnsafeURLError):
            b.goto(bad)
        with pytest.raises(UnsafeURLError):
            b._fetch(bad)
    b.page.goto.assert_not_called()
    b.page.evaluate.assert_not_called()

    for bad in ("http://127.0.0.1/api", "http://[::1]/x", "http://169.254.169.254/", "file:///etc/passwd"):
        route = MagicMock(request=SimpleNamespace(url=bad))
        b._handle_route(route)
        route.abort.assert_called_once()
        route.continue_.assert_not_called()

    ok_route = MagicMock(request=SimpleNamespace(url="https://shop.example/api"))
    b._handle_route(ok_route)
    ok_route.continue_.assert_called_once()
    ok_route.abort.assert_not_called()

    blob_route = MagicMock(request=SimpleNamespace(url="blob:https://shop.example/worker-1"))
    b._handle_route(blob_route)
    blob_route.continue_.assert_called_once()
    blob_route.abort.assert_not_called()

    # _fetch validates the final response URL after redirects and enforces max_pages
    b._origins.add("https://shop.example")
    b.page.evaluate.side_effect = ["https://shop.example", [200, "secret", "http://127.0.0.1/secret"]]
    with pytest.raises(UnsafeURLError):
        b._fetch("https://shop.example/products.json")

    b.pages = b.max_pages
    b.page.evaluate.side_effect = ["https://shop.example"]
    with pytest.raises(Exception, match="page budget"):
        b._fetch("https://shop.example/products.json")


def test_amazon_card_rejects_malformed_asin():
    from supps.adapters import amazon

    src = {"id": "amazon-es", "market": "ES", "base": "https://www.amazon.es"}
    card = {"asin": "../../evil", "title": "Creatina Monohidrato 500 g", "price": "19,99 €", "list": ""}
    assert amazon._card(src, card, "2026-12-20T00:00:00+00:00") is None
    good = {**card, "asin": "B012345678"}
    offer = amazon._card(src, good, "2026-12-20T00:00:00+00:00")
    assert offer is not None and offer.url == "https://www.amazon.es/dp/B012345678"
