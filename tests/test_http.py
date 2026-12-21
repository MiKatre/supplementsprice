import http.server
import threading
import time

import pytest
from protego import Protego

from supps.http import Blocked, Fetcher


def test_wait_raises_blocked_on_excessive_crawl_delay(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)

    f = Fetcher(delay=1.5)
    try:
        f._robots["https://slow.example"] = Protego.parse("User-agent: *\nCrawl-delay: 600\n")
        with pytest.raises(Blocked, match="robots.*600"):
            f._wait("https://slow.example/products")
        assert sleeps == []
    finally:
        f.close()


def test_wait_honors_normal_crawl_delay_up_to_max(monkeypatch):
    clock = [100.0]
    sleeps: list[float] = []

    def fake_monotonic():
        return clock[0]

    def fake_sleep(seconds: float):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(time, "sleep", fake_sleep)

    f = Fetcher(delay=1.5, max_crawl_delay=30.0)
    try:
        # Normal delay (5s) within max_crawl_delay
        f._robots["https://polite.example"] = Protego.parse("User-agent: *\nCrawl-delay: 5\n")
        f._last["polite.example"] = 100.0
        f.deadline = 200.0
        f._wait("https://polite.example/p1")
        assert sleeps == [pytest.approx(5.0)]
        assert f._last["polite.example"] == pytest.approx(105.0)

        # Boundary delay equal to max_crawl_delay (30s) is allowed
        f._robots["https://boundary.example"] = Protego.parse("User-agent: *\nCrawl-delay: 30\n")
        f._last["boundary.example"] = 105.0
        f._wait("https://boundary.example/p1")
        assert sleeps == [pytest.approx(5.0), pytest.approx(30.0)]
        assert f._last["boundary.example"] == pytest.approx(135.0)

        # Above max_crawl_delay (30.1s) is rejected
        f._robots["https://over.example"] = Protego.parse("User-agent: *\nCrawl-delay: 30.1\n")
        with pytest.raises(Blocked, match="robots"):
            f._wait("https://over.example/p1")
    finally:
        f.close()


def test_wait_raises_blocked_when_sleep_would_exceed_deadline(monkeypatch):
    clock = [100.0]
    sleeps: list[float] = []

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", sleeps.append)

    f = Fetcher(delay=1.5, max_crawl_delay=30.0)
    try:
        f._robots["https://shop.example"] = Protego.parse("User-agent: *\nCrawl-delay: 10\n")
        f._last["shop.example"] = 100.0
        f.deadline = 105.0  # 100 + 10 = 110 > 105
        with pytest.raises(Blocked, match="time budget for this source exhausted"):
            f._wait("https://shop.example/products")
        assert sleeps == []
    finally:
        f.close()


def test_fetcher_get_rejects_excessive_crawl_delay_immediately_live_server():
    paths_seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            paths_seen.append(self.path)
            if self.path == "/robots.txt":
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"User-agent: *\nCrawl-delay: 600\n")
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    f = Fetcher(delay=0)
    try:
        t0 = time.monotonic()
        with pytest.raises(Blocked, match="robots.*600"):
            f.get(f"http://127.0.0.1:{port}/products.json")
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0
        assert paths_seen == ["/robots.txt"]
        assert f.requests == 0
    finally:
        f.close()
        srv.shutdown()
        srv.server_close()
