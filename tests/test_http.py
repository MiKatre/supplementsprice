import gzip
import http.server
import json
import threading
from contextlib import contextmanager

import httpx
import pytest

from supps.http import DEFAULT_MAX_BYTES, DEFAULT_ROBOTS_MAX_BYTES, Blocked, Fetcher, ResponseTooLarge

GZIP_16_MIB = gzip.compress(b"a" * (16 * 1024 * 1024))


@contextmanager
def _local_server(handler_cls):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        srv.shutdown()
        srv.server_close()


def test_fetcher_normal_responses_and_exact_limit():
    exact_payload = b"x" * 256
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

        def log_message(self, *args):
            pass

    with _local_server(Handler) as base:
        f = Fetcher(delay=0, max_bytes=len(exact_payload))
        try:
            rp = f.robots(f"{base}/text")
            assert rp is not None
            assert f.allowed(f"{base}/text") is True
            assert f.allowed(f"{base}/private/secret") is False

            resp = f.get(f"{base}/exact")
            assert resp.status_code == 200
            assert resp.content == exact_payload
            assert resp.text == "x" * 256

            assert f.text(f"{base}/text") == "hello creatina"
            assert f.json(f"{base}/json") == {"products": [{"id": 1, "name": "Creatina"}]}
        finally:
            f.close()


def test_fetcher_rejects_oversized_content_length_and_chunked_without_retry():
    body_sent = False
    hits = {"cl": 0, "chunked": 0}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            nonlocal body_sent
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
                    # Send in chunks; client should close immediately after headers.
                    for _ in range(32):
                        self.wfile.write(b"a" * 65536)
                        self.wfile.flush()
                    body_sent = True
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
            assert not body_sent

            with pytest.raises(ResponseTooLarge, match="exceeded limit"):
                f.get(f"{base}/chunked")
            assert hits["chunked"] == 1
        finally:
            f.close()


def test_fetcher_rejects_16mib_gzip_payload_across_get_json_text():
    assert len(GZIP_16_MIB) < 100_000  # small compressed Content-Length, 16 MiB decompressed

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

            def flaky_transport(url: str, *, max_bytes: int, **kw):
                attempts["transport"] += 1
                if attempts["transport"] == 1:
                    raise httpx.ReadError("reset")
                return orig_stream_get(url, max_bytes=max_bytes, **kw)

            f._stream_get = flaky_transport  # type: ignore[method-assign]
            assert f.text(f"{base}/flaky") == "recovered"
            assert attempts["transport"] == 2
        finally:
            f.close()
