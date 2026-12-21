import gzip
import http.server
import json
import threading
import time
from contextlib import contextmanager
from unittest.mock import patch

import httpx
import pytest
from protego import Protego

from supps.http import DEFAULT_MAX_BYTES, DEFAULT_ROBOTS_MAX_BYTES, Blocked, Fetcher, ResponseTooLarge

GZIP_16_MIB = gzip.compress(b"a" * (16 * 1024 * 1024))


@contextmanager
def _local_server(handler_cls):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        with patch("supps.http.validate_url", side_effect=lambda url, **kw: url):
            yield f"http://127.0.0.1:{port}"
    finally:
        srv.shutdown()
        srv.server_close()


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

    def fake_sleep(seconds: float):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", fake_sleep)

    f = Fetcher(delay=1.5, max_crawl_delay=30.0)
    try:
        f._robots["https://polite.example"] = Protego.parse("User-agent: *\nCrawl-delay: 5\n")
        f._last["polite.example"] = 100.0
        f.deadline = 200.0
        f._wait("https://polite.example/p1")
        assert sleeps == [pytest.approx(5.0)]
        assert f._last["polite.example"] == pytest.approx(105.0)

        f._robots["https://boundary.example"] = Protego.parse("User-agent: *\nCrawl-delay: 30\n")
        f._last["boundary.example"] = 105.0
        f._wait("https://boundary.example/p1")
        assert sleeps == [pytest.approx(5.0), pytest.approx(30.0)]
        assert f._last["boundary.example"] == pytest.approx(135.0)

        f._robots["https://over.example"] = Protego.parse("User-agent: *\nCrawl-delay: 30.1\n")
        with pytest.raises(Blocked, match="robots"):
            f._wait("https://over.example/p1")
    finally:
        f.close()


def test_wait_raises_blocked_when_sleep_would_exceed_deadline(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(time, "sleep", sleeps.append)

    f = Fetcher(delay=1.5, max_crawl_delay=30.0)
    try:
        f._robots["https://shop.example"] = Protego.parse("User-agent: *\nCrawl-delay: 10\n")
        f._last["shop.example"] = 100.0
        f.deadline = 105.0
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

    with _local_server(Handler) as base:
        f = Fetcher(delay=0)
        try:
            t0 = time.monotonic()
            with pytest.raises(Blocked, match="robots.*600"):
                f.get(f"{base}/products.json")
            assert time.monotonic() - t0 < 2.0
            assert paths_seen == ["/robots.txt"]
            assert f.requests == 0
        finally:
            f.close()


def test_fetcher_normal_responses_exact_limit_and_per_call_override():
    exact_payload = b"x" * 256
    big_payload = b"y" * 1024
    gz_json = gzip.compress(json.dumps({"products": [{"id": 1, "name": "Creatina"}]}).encode("utf-8"))

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                body = b"User-agent: *\nDisallow: /private/\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/text":
                body = b"hello creatina"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(gz_json)))
                self.end_headers()
                self.wfile.write(gz_json)
            elif self.path == "/exact":
                self.send_response(200)
                self.send_header("Content-Length", str(len(exact_payload)))
                self.end_headers()
                self.wfile.write(exact_payload)
            elif self.path == "/big":
                self.send_response(200)
                self.send_header("Content-Length", str(len(big_payload)))
                self.end_headers()
                self.wfile.write(big_payload)

        def log_message(self, *args):
            pass

    with _local_server(Handler) as base:
        f = Fetcher(delay=0, max_bytes=len(exact_payload))
        try:
            assert f.robots(f"{base}/text") is not None
            assert f.allowed(f"{base}/text") is True
            assert f.allowed(f"{base}/private/secret") is False

            resp = f.get(f"{base}/exact")
            assert resp.status_code == 200
            assert resp.content == exact_payload
            assert resp.text == "x" * 256

            assert f.text(f"{base}/text") == "hello creatina"
            assert f.json(f"{base}/json") == {"products": [{"id": 1, "name": "Creatina"}]}

            with pytest.raises(ResponseTooLarge):
                f.get(f"{base}/big")
            assert len(f.get(f"{base}/big", max_bytes=2048).content) == 1024
        finally:
            f.close()


def test_fetcher_rejects_oversized_content_length_and_chunked_without_retry():
    hits = {"cl": 0, "chunked": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/large-cl":
                hits["cl"] += 1
                self.send_response(200)
                self.send_header("Content-Length", str(DEFAULT_MAX_BYTES + 1))
                self.end_headers()
                try:
                    for _ in range(32):
                        self.wfile.write(b"a" * 65536)
                        self.wfile.flush()
                except OSError:
                    pass
            elif self.path == "/chunked":
                hits["chunked"] += 1
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    chunk = b"b" * 1024
                    for _ in range(16):
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except OSError:
                    pass

        def log_message(self, *args):
            pass

    with _local_server(Handler) as base:
        f = Fetcher(delay=0, max_bytes=4096)
        try:
            with pytest.raises(ResponseTooLarge, match="Content-Length"):
                f.get(f"{base}/large-cl")
            assert hits["cl"] == 1

            with pytest.raises(ResponseTooLarge, match="exceeded limit"):
                f.get(f"{base}/chunked")
            assert hits["chunked"] == 1
        finally:
            f.close()


def test_fetcher_rejects_16mib_gzip_payload_across_get_json_text():
    assert len(GZIP_16_MIB) < 100_000

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json" if self.path == "/json" else "text/plain")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(GZIP_16_MIB)))
                self.end_headers()
                try:
                    self.wfile.write(GZIP_16_MIB)
                except OSError:
                    pass

        def log_message(self, *args):
            pass

    with _local_server(Handler) as base:
        f = Fetcher(delay=0)
        assert f.max_bytes == DEFAULT_MAX_BYTES
        try:
            with pytest.raises(ResponseTooLarge, match="exceeded limit"):
                f.get(f"{base}/page")
            with pytest.raises(ResponseTooLarge, match="exceeded limit"):
                f.json(f"{base}/json")
            with pytest.raises(ResponseTooLarge, match="exceeded limit"):
                f.text(f"{base}/text")
        finally:
            f.close()


def test_fetcher_robots_fails_safe_on_oversized_content_length_and_gzip():
    class ContentLengthRobotsHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(DEFAULT_ROBOTS_MAX_BYTES + 1))
            self.end_headers()

        def log_message(self, *args):
            pass

    class GzipRobotsHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(GZIP_16_MIB)))
            self.end_headers()
            try:
                self.wfile.write(GZIP_16_MIB)
            except OSError:
                pass

        def log_message(self, *args):
            pass

    with _local_server(ContentLengthRobotsHandler) as base_cl, _local_server(GzipRobotsHandler) as base_gz:
        f = Fetcher(delay=0)
        try:
            assert f.robots(f"{base_cl}/shop") is None
            assert f.allowed(f"{base_cl}/shop") is True

            assert f.robots(f"{base_gz}/shop") is None
            assert f.allowed(f"{base_gz}/shop") is True
        finally:
            f.close()


def test_fetcher_preserves_5xx_retry_transport_retry_and_blocked_statuses():
    attempts = {"flaky": 0, "transport": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
            elif self.path == "/flaky":
                attempts["flaky"] += 1
                if attempts["flaky"] == 1:
                    self.send_response(503)
                    self.end_headers()
                    self.wfile.write(b"unavailable")
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"recovered")
            elif self.path == "/unauth":
                self.send_response(401)
                self.end_headers()
            elif self.path == "/forbidden":
                self.send_response(403)
                self.end_headers()
            elif self.path == "/ratelimit":
                self.send_response(429)
                self.end_headers()

        def log_message(self, *args):
            pass

    with _local_server(Handler) as base:
        f = Fetcher(delay=0)
        try:
            assert f.text(f"{base}/flaky") == "recovered"
            assert attempts["flaky"] == 2

            for path, code in (("/unauth", "401"), ("/forbidden", "403"), ("/ratelimit", "429")):
                with pytest.raises(Blocked, match=f"HTTP {code}"):
                    f.get(f"{base}{path}")

            orig_stream_get = f._stream_get

            def flaky_transport(url: str, *, max_bytes: int | None, **kw):
                attempts["transport"] += 1
                if attempts["transport"] == 1:
                    raise httpx.ReadError("reset")
                return orig_stream_get(url, max_bytes=max_bytes, **kw)

            f._stream_get = flaky_transport  # type: ignore[method-assign]
            assert f.text(f"{base}/flaky") == "recovered"
            assert attempts["transport"] == 2
        finally:
            f.close()
