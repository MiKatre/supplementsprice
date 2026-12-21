import concurrent.futures
import http.server
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from supps import browser as browser_mod
from supps import collect
from supps.cache import Enrich
from supps.http import Blocked, Fetcher
from supps.model import Offer


def _fresh_ts(days_ago: int = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


def _make_offer(shop: str, kind: str, idx: int, price: float, captured_at: str) -> Offer:
    return Offer(
        shop=shop,
        market="ES",
        kind=kind,
        product=f"{kind.title()} {shop} {idx}",
        url=f"https://{shop}.test/{kind}/{idx}",
        grams=1000.0,
        price=price,
        captured_at=captured_at,
    )


def _setup_paths(tmp_path, monkeypatch, sources, previous=None):
    sources_path = tmp_path / "sources.json"
    latest_path = tmp_path / "data" / "latest.json"
    history_dir = tmp_path / "data" / "history"
    reviewed_path = tmp_path / "reviewed" / "manual.json"
    report_path = tmp_path / "runs" / "report.json"

    sources_path.write_text(json.dumps({"sources": sources}))
    if previous is not None:
        latest_path.parent.mkdir(parents=True, exist_ok=True)
        latest_path.write_text(json.dumps(previous))

    monkeypatch.setattr(collect, "ROOT", tmp_path)
    monkeypatch.setattr(collect, "SOURCES", sources_path)
    monkeypatch.setattr(collect, "LATEST", latest_path)
    monkeypatch.setattr(collect, "HISTORY", history_dir)
    monkeypatch.setattr(collect, "REVIEWED", reviewed_path)
    monkeypatch.setattr(collect, "REPORT", report_path)
    monkeypatch.setattr(collect.ENRICH, "save", lambda: None)
    monkeypatch.setattr(collect, "sync_registry", lambda **kw: {"fetched_at": "2026-12-20", "entries": []})
    return latest_path, history_dir, report_path


def _start_threaded_server(handler_cls):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def test_parallel_http_pool_and_dedicated_browser_lane_speedup(tmp_path, monkeypatch):
    sources = [
        {"id": f"http-{i}", "name": f"HTTP {i}", "market": "ES", "url": f"https://http{i}.test", "adapter": "fake_http"}
        for i in range(6)
    ] + [
        {
            "id": f"br-{i}",
            "name": f"Browser {i}",
            "market": "FR",
            "url": f"https://br{i}.test",
            "adapter": "fake_browser",
            "browser": True,
        }
        for i in range(2)
    ]
    latest_path, history_dir, report_path = _setup_paths(tmp_path, monkeypatch, sources)

    browser_threads: set[int] = set()
    http_threads: set[int] = set()
    lock = threading.Lock()
    browser_active = threading.Event()
    http_saw_browser_overlap = threading.Event()

    class FakeBrowser:
        def __init__(self, deadline=float("inf")):
            self.deadline = deadline
            self.delay = 2.5
            with lock:
                browser_threads.add(threading.get_ident())

        def fresh(self):
            with lock:
                browser_threads.add(threading.get_ident())

        def close(self):
            with lock:
                browser_threads.add(threading.get_ident())

    def fake_http_collect(src, fetch, now):
        with lock:
            http_threads.add(threading.get_ident())
        time.sleep(0.18)
        if browser_active.is_set():
            http_saw_browser_overlap.set()
        idx = int(src["id"].split("-")[1])
        return [_make_offer(src["id"], "creatine", 1, 20.0 + idx, now)]

    def fake_browser_collect(src, browser, now):
        with lock:
            browser_threads.add(threading.get_ident())
        browser_active.set()
        time.sleep(0.18)
        idx = int(src["id"].split("-")[1])
        return [_make_offer(src["id"], "whey", 1, 30.0 - idx, now)]

    monkeypatch.setattr(collect, "_browser", lambda deadline=float("inf"), robots=None: FakeBrowser(deadline))
    real_import = collect.importlib.import_module

    def _import(name, package=None):
        if name == ".adapters.fake_http":
            return SimpleNamespace(collect=fake_http_collect)
        if name == ".adapters.fake_browser":
            return SimpleNamespace(collect=fake_browser_collect)
        return real_import(name, package)

    monkeypatch.setattr(collect.importlib, "import_module", _import)

    t0 = time.monotonic()
    report = collect.run(skip_browser=False, max_workers=6)
    elapsed = time.monotonic() - t0

    assert elapsed < 0.70, f"Expected >50% speedup over 1.44s serial sum, took {elapsed:.3f}s"
    assert len(browser_threads) == 1, f"All Playwright calls must stay on one thread, got {browser_threads}"
    assert threading.get_ident() not in browser_threads
    assert browser_threads.isdisjoint(http_threads)
    assert http_saw_browser_overlap.is_set(), "Browser lane should run concurrently with HTTP pool"

    assert len(report["ok"]) == 8
    latest = json.loads(latest_path.read_text())
    assert list(latest["sources"].keys()) == [s["id"] for s in sources]
    sort_keys = [(o["kind"], o["eur_kg"]) for o in latest["offers"]]
    assert sort_keys == sorted(sort_keys)
    day = report["generated_at"][:10]
    hist = json.loads((history_dir / f"{day}.json").read_text())
    assert hist["date"] == day and len(hist["prices"]) == 8
    rep_file = json.loads(report_path.read_text())
    assert rep_file["offers"] == 8 and set(rep_file["sources"]) == {s["id"] for s in sources}


def test_fetcher_per_host_serialization_and_cross_host_concurrency(monkeypatch):
    monkeypatch.setattr("supps.http.validate_url", lambda url, **kw: url)
    state = {
        "in_flight": 0,
        "max_in_flight": 0,
        "robots_hits": 0,
        "starts": [],
        "ends": [],
        "lock": threading.Lock(),
    }

    class SameHostHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                with state["lock"]:
                    state["robots_hits"] += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"User-agent: *\nCrawl-delay: 0.12\n")
                return
            with state["lock"]:
                state["in_flight"] += 1
                state["max_in_flight"] = max(state["max_in_flight"], state["in_flight"])
                state["starts"].append(time.monotonic())
            time.sleep(0.06)
            with state["lock"]:
                state["ends"].append(time.monotonic())
                state["in_flight"] -= 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    srv1, port1 = _start_threaded_server(SameHostHandler)

    cross = {"in_flight": 0, "max_in_flight": 0, "lock": threading.Lock()}

    class CrossHostHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
                return
            with cross["lock"]:
                cross["in_flight"] += 1
                cross["max_in_flight"] = max(cross["max_in_flight"], cross["in_flight"])
            time.sleep(0.15)
            with cross["lock"]:
                cross["in_flight"] -= 1
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    srv2, port2 = _start_threaded_server(CrossHostHandler)
    srv3, port3 = _start_threaded_server(CrossHostHandler)

    fetcher = Fetcher(delay=0.05)
    try:
        urls = [f"http://127.0.0.1:{port1}/p{i}" for i in range(4)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            res = list(pool.map(lambda u: fetcher.for_source(float("inf")).text(u), urls))
        assert res == ["ok"] * 4
        assert state["max_in_flight"] == 1
        assert state["robots_hits"] == 1
        assert fetcher.requests == 4
        for prev_end, next_start in zip(state["ends"], state["starts"][1:]):
            assert next_start - prev_end >= 0.10

        diff_urls = [f"http://127.0.0.1:{port2}/a", f"http://127.0.0.1:{port3}/b"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            res2 = list(pool.map(lambda u: fetcher.for_source(float("inf")).text(u), diff_urls))
        assert res2 == ["ok", "ok"]
        assert cross["max_in_flight"] == 2
        assert fetcher.requests == 6
    finally:
        fetcher.close()
        for s in (srv1, srv2, srv3):
            s.shutdown()
            s.server_close()


def test_enrich_cache_thread_safety(tmp_path):
    cache_path = tmp_path / "enrich.json"
    cache = Enrich(path=cache_path)

    def _worker(tid: int):
        for i in range(25):
            url = f"https://shop.test/p/{tid}-{i}"
            cache.put(url, protein=float(70 + (i % 20)))
            got = cache.get(url)
            assert got is not None and got["protein"] == float(70 + (i % 20))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_worker, range(8)))

    cache.save()
    assert not list(tmp_path.glob("*.tmp"))
    reloaded = json.loads(cache_path.read_text())
    assert len(reloaded) == 200


def test_isolated_per_source_deadlines_and_prior_offer_retention(tmp_path, monkeypatch):
    monkeypatch.setattr("supps.http.validate_url", lambda url, **kw: url)
    assert not hasattr(collect, "Watchdog")
    assert not hasattr(collect, "_alarm")

    class TimedHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
                return
            if self.path == "/slow":
                time.sleep(0.45)
            else:
                time.sleep(0.20)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    srv_slow, port_slow = _start_threaded_server(TimedHandler)
    srv_fast, port_fast = _start_threaded_server(TimedHandler)
    prior_ts = _fresh_ts(1)
    prior_slow = [_make_offer("slow-shop", "creatine", 1, 18.0, prior_ts).to_dict()]

    sources = [
        {
            "id": "slow-shop",
            "name": "Slow Shop",
            "market": "ES",
            "url": f"http://127.0.0.1:{port_slow}/slow",
            "adapter": "fake_timed",
            "max_minutes": 0.002,
        },
        {
            "id": "fast-shop",
            "name": "Fast Shop",
            "market": "ES",
            "url": f"http://127.0.0.1:{port_fast}/fast",
            "adapter": "fake_timed",
            "max_minutes": 5,
        },
    ]
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "slow-shop": {"status": "ok", "offers": 1, "checked_at": prior_ts},
        },
        "offers": prior_slow,
    }
    latest_path, _, _ = _setup_paths(tmp_path, monkeypatch, sources, previous)

    def _timed_collect(src, fetch, now):
        fetch.text(src["url"])
        return [_make_offer(src["id"], "creatine", 1, 22.0, now)]

    real_import = collect.importlib.import_module
    monkeypatch.setattr(
        collect.importlib,
        "import_module",
        lambda name, package=None: SimpleNamespace(collect=_timed_collect)
        if name == ".adapters.fake_timed"
        else real_import(name, package),
    )

    try:
        report = collect.run(skip_browser=True, max_workers=2)
    finally:
        for s in (srv_slow, srv_fast):
            s.shutdown()
            s.server_close()

    data = json.loads(latest_path.read_text())
    assert data["sources"]["slow-shop"]["status"] == "blocked"
    assert "time budget" in data["sources"]["slow-shop"]["error"]
    assert data["sources"]["slow-shop"]["kept_offers"] == 1
    assert data["sources"]["fast-shop"]["status"] == "ok"
    assert data["sources"]["fast-shop"]["offers"] == 1
    assert report["ok"] == ["fast-shop"]
    assert report["failed"] == ["slow-shop"]
    assert {o["shop"] for o in data["offers"]} == {"slow-shop", "fast-shop"}


def test_browser_fallback_handoff_and_attempt2_retries(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    sources = [
        {
            "id": "http-fallback",
            "name": "HTTP Fallback",
            "market": "ES",
            "url": "https://fallback.test",
            "adapter": "fake_fallback",
        },
        {
            "id": "br-challenged",
            "name": "Browser Challenged",
            "market": "FR",
            "url": "https://challenged.test",
            "adapter": "fake_challenged",
            "browser": True,
        },
        {
            "id": "br-robots",
            "name": "Browser Robots",
            "market": "FR",
            "url": "https://robots.test",
            "adapter": "fake_robots",
            "browser": True,
        },
    ]
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "br-robots": {"status": "ok", "offers": 1, "checked_at": prior_ts},
        },
        "offers": [_make_offer("br-robots", "whey", 1, 24.0, prior_ts).to_dict()],
    }
    latest_path, _, _ = _setup_paths(tmp_path, monkeypatch, sources, previous)

    events: list[str] = []
    browser_tids: set[int] = set()
    challenge_attempts = 0

    class FakeBrowser:
        def __init__(self, deadline=float("inf")):
            self.deadline = deadline
            self.delay = 2.5
            browser_tids.add(threading.get_ident())

        def fresh(self):
            browser_tids.add(threading.get_ident())
            events.append("fresh")

        def close(self):
            browser_tids.add(threading.get_ident())
            events.append("close")

    def _fallback_collect(src, client, now):
        if not isinstance(client, FakeBrowser):
            events.append("http-blocked")
            raise Blocked("HTTP 429 for https://fallback.test")
        browser_tids.add(threading.get_ident())
        events.append("fallback-browser-ok")
        return [_make_offer("http-fallback", "creatine", 1, 19.0, now)]

    def _challenged_collect(src, browser, now):
        nonlocal challenge_attempts
        browser_tids.add(threading.get_ident())
        challenge_attempts += 1
        events.append(f"challenged-attempt-{challenge_attempts}")
        if challenge_attempts == 1:
            raise Blocked("HTTP 403 / 'Just a moment...'")
        return [_make_offer("br-challenged", "whey", 1, 28.0, now)]

    def _robots_collect(src, browser, now):
        browser_tids.add(threading.get_ident())
        events.append("robots-blocked")
        raise Blocked("robots.txt disallows https://robots.test")

    monkeypatch.setattr(collect, "_browser", lambda deadline=float("inf"), robots=None: FakeBrowser(deadline))
    real_import = collect.importlib.import_module

    def _import(name, package=None):
        if name == ".adapters.fake_fallback":
            return SimpleNamespace(BROWSER_FALLBACK=True, collect=_fallback_collect)
        if name == ".adapters.fake_challenged":
            return SimpleNamespace(collect=_challenged_collect)
        if name == ".adapters.fake_robots":
            return SimpleNamespace(collect=_robots_collect)
        return real_import(name, package)

    monkeypatch.setattr(collect.importlib, "import_module", _import)

    report = collect.run(skip_browser=False, max_workers=2)
    data = json.loads(latest_path.read_text())

    assert len(browser_tids) == 1
    assert data["sources"]["http-fallback"]["status"] == "ok"
    assert data["sources"]["http-fallback"]["via"] == "browser"
    assert data["sources"]["br-challenged"]["status"] == "ok"
    assert data["sources"]["br-robots"]["status"] == "blocked"
    assert data["sources"]["br-robots"]["kept_offers"] == 1
    assert report["ok"] == ["br-challenged", "http-fallback"]
    assert report["failed"] == ["br-robots"]

    assert events.index("challenged-attempt-1") < events.index("fresh") < events.index("challenged-attempt-2")
    assert events.index("fallback-browser-ok") < events.index("fresh")
    assert events[-1] == "close"
    assert events.count("robots-blocked") == 1


def test_browser_deadline_enforcement(monkeypatch):
    monkeypatch.setattr(browser_mod, "validate_url", lambda url, **kw: url)
    monkeypatch.setattr("supps.http.validate_url", lambda url, **kw: url)
    fake_page = MagicMock()
    fake_page.goto.side_effect = TimeoutError("navigation timed out")
    fake_context = MagicMock()
    fake_context.new_page.return_value = fake_page
    fake_browser = MagicMock()
    fake_browser.new_context.return_value = fake_context
    fake_pw = MagicMock()
    fake_pw.chromium.launch.return_value = fake_browser
    fake_sync_pw = MagicMock()
    fake_sync_pw.return_value.start.return_value = fake_pw

    import playwright.sync_api as pw_sync

    monkeypatch.setattr(pw_sync, "sync_playwright", fake_sync_pw)

    shared_fetcher = Fetcher(delay=0)
    b = browser_mod.Browser(delay=0, robots=shared_fetcher)
    try:
        # 1. Shared Fetcher gets per-source scoped deadline on browser.robots without mutating shared_fetcher
        expired = time.monotonic() - 1.0
        b.deadline = expired
        assert shared_fetcher.deadline == float("inf")
        assert b.robots.deadline == expired
        with pytest.raises(Blocked, match="time budget"):
            b.robots.get("https://shop.test/sitemap.xml")
        with pytest.raises(Blocked, match="time budget"):
            b.goto("https://shop.test/")
        fake_page.goto.assert_not_called()

        # 2. Clamped timeout error converts to Blocked even if raised slightly before deadline (sub-ms jitter)
        b.deadline = time.monotonic() + 0.05
        b.robots = SimpleNamespace(allowed=lambda url, deadline=None: True, close=lambda: None)

        def _early_timeout_goto(url, wait_until="domcontentloaded", timeout=45000):
            assert timeout <= 100
            raise TimeoutError("navigation timed out")

        fake_page.goto.side_effect = _early_timeout_goto
        with pytest.raises(Blocked, match="time budget"):
            b.goto("https://shop.test/")

        # 3. Settle wait expiring deadline raises Blocked before title()/evaluate()
        b.deadline = time.monotonic() + 0.05
        fake_page.goto.side_effect = None
        fake_page.goto.return_value = SimpleNamespace(status=200, url="https://shop.test/")
        fake_page.url = "https://shop.test/"
        fake_page.wait_for_timeout.side_effect = lambda ms: time.sleep(0.06)
        with pytest.raises(Blocked, match="time budget"):
            b.goto("https://shop.test/", settle=1.0)

        # 4. Interstitial wait_for_load_state timeout converts to Blocked
        b.deadline = time.monotonic() + 0.08
        fake_page.wait_for_timeout.side_effect = lambda ms: None
        titles = iter(["Just a moment...", "Shop Product"])
        fake_page.title.side_effect = lambda: next(titles)
        fake_page.wait_for_load_state.side_effect = TimeoutError("load state timed out")
        b.interstitial_poll = 0.01
        with pytest.raises(Blocked, match="time budget"):
            b.goto("https://shop.test/", settle=0)

        # 5. scroll() raises Blocked if wait_for_timeout consumes the remaining deadline
        b.deadline = time.monotonic() + 0.03
        fake_page.wait_for_timeout.side_effect = lambda ms: time.sleep(0.04)
        with pytest.raises(Blocked, match="time budget"):
            b.scroll(times=1, pause=0.5)
    finally:
        b.close()
        shared_fetcher.close()


def test_http_streaming_deadline_and_max_requests_fast_fail(monkeypatch):
    monkeypatch.setattr("supps.http.validate_url", lambda url, **kw: url)

    class SlowStreamHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            for _ in range(10):
                try:
                    self.wfile.write(b"x" * 2048)
                    self.wfile.flush()
                    time.sleep(0.04)
                except OSError:
                    break

        def log_message(self, *args):
            pass

    srv, port = _start_threaded_server(SlowStreamHandler)
    fetcher = Fetcher(delay=0.0, max_requests=1)
    try:
        scoped = fetcher.for_source(time.monotonic() + 0.09)
        with pytest.raises(Blocked, match="time budget"):
            scoped.get(f"http://127.0.0.1:{port}/stream")

        # max_requests is already 1 -> next call must fail immediately without sleeping delay
        fetcher.delay = 5.0
        fetcher._last[f"127.0.0.1:{port}"] = time.monotonic()
        t0 = time.monotonic()
        with pytest.raises(Blocked, match="request budget"):
            fetcher.for_source(float("inf")).get(f"http://127.0.0.1:{port}/stream")
        assert time.monotonic() - t0 < 0.5
    finally:
        fetcher.close()
        srv.shutdown()
        srv.server_close()


def test_browser_lane_disconnect_recovery_close_error_and_fallback_budget_skip(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    sources = [
        {
            "id": "br-crash",
            "name": "Crash",
            "market": "ES",
            "url": "https://crash.test",
            "adapter": "fake_crash",
            "browser": True,
        },
        {
            "id": "br-after",
            "name": "After",
            "market": "ES",
            "url": "https://after.test",
            "adapter": "fake_after",
            "browser": True,
        },
        {
            "id": "http-fb-skip",
            "name": "FB Skip",
            "market": "ES",
            "url": "https://fbskip.test",
            "adapter": "fake_fb_skip",
        },
    ]
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "br-crash": {"status": "ok", "offers": 1, "checked_at": prior_ts},
            "http-fb-skip": {"status": "ok", "offers": 1, "checked_at": prior_ts},
        },
        "offers": [
            _make_offer("br-crash", "creatine", 1, 18.0, prior_ts).to_dict(),
            _make_offer("http-fb-skip", "whey", 1, 25.0, prior_ts).to_dict(),
        ],
    }
    latest_path, _, _ = _setup_paths(tmp_path, monkeypatch, sources, previous)

    launches = 0

    class RecoverableBrowser:
        def __init__(self, deadline=float("inf")):
            nonlocal launches
            launches += 1
            self.instance_id = launches
            self.deadline = deadline
            self.delay = 2.5
            self._connected = True
            self.browser = SimpleNamespace(is_connected=lambda: self._connected)

        def close(self):
            raise RuntimeError("chromium already exited")

    def _crash_collect(src, browser, now):
        browser._connected = False
        raise RuntimeError("TargetClosedError: browser crashed")

    def _after_collect(src, browser, now):
        assert browser.instance_id == 2, "Should relaunch Chromium after disconnected browser"
        return [_make_offer("br-after", "creatine", 1, 21.0, now)]

    def _fb_skip_collect(src, client, now):
        if not isinstance(client, RecoverableBrowser):
            raise Blocked("HTTP 403 for https://fbskip.test")
        return [_make_offer("http-fb-skip", "whey", 1, 22.0, now)]

    monkeypatch.setattr(collect, "_browser", lambda deadline=float("inf"), robots=None: RecoverableBrowser(deadline))
    real_import = collect.importlib.import_module

    def _import(name, package=None):
        if name == ".adapters.fake_crash":
            return SimpleNamespace(collect=_crash_collect)
        if name == ".adapters.fake_after":
            return SimpleNamespace(collect=_after_collect)
        if name == ".adapters.fake_fb_skip":
            return SimpleNamespace(BROWSER_FALLBACK=True, collect=_fb_skip_collect)
        return real_import(name, package)

    monkeypatch.setattr(collect.importlib, "import_module", _import)

    report = collect.run(skip_browser=False, max_workers=1)
    data = json.loads(latest_path.read_text())
    assert launches == 2
    assert data["sources"]["br-crash"]["status"] == "failed"
    assert data["sources"]["br-crash"]["kept_offers"] == 1
    assert data["sources"]["br-after"]["status"] == "ok"
    assert data["sources"]["http-fb-skip"]["status"] == "ok"
    assert report["ok"] == ["br-after", "http-fb-skip"]


def test_fallback_preserves_http_blocked_status_when_run_budget_expires(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    sources = [
        {
            "id": "br-slow",
            "name": "Slow Browser",
            "market": "ES",
            "url": "https://brslow.test",
            "adapter": "fake_br_slow",
            "browser": True,
        },
        {
            "id": "http-fb",
            "name": "HTTP FB",
            "market": "ES",
            "url": "https://httpfb.test",
            "adapter": "fake_http_fb",
        },
    ]
    previous = {
        "generated_at": prior_ts,
        "sources": {"http-fb": {"status": "ok", "offers": 1, "checked_at": prior_ts}},
        "offers": [_make_offer("http-fb", "creatine", 1, 19.0, prior_ts).to_dict()],
    }
    latest_path, _, _ = _setup_paths(tmp_path, monkeypatch, sources, previous)

    class StubBrowser:
        def __init__(self, deadline=float("inf")):
            self.deadline = deadline
            self.delay = 0.0

        def close(self):
            pass

    def _br_slow(src, browser, now):
        time.sleep(0.18)
        return [_make_offer("br-slow", "whey", 1, 26.0, now)]

    def _http_fb(src, client, now):
        raise Blocked("HTTP 429 for https://httpfb.test")

    monkeypatch.setattr(collect, "_browser", lambda deadline=float("inf"), robots=None: StubBrowser(deadline))
    real_import = collect.importlib.import_module

    def _import(name, package=None):
        if name == ".adapters.fake_br_slow":
            return SimpleNamespace(collect=_br_slow)
        if name == ".adapters.fake_http_fb":
            return SimpleNamespace(BROWSER_FALLBACK=True, collect=_http_fb)
        return real_import(name, package)

    monkeypatch.setattr(collect.importlib, "import_module", _import)

    collect.run(skip_browser=False, budget_minutes=0.002, max_workers=1)
    data = json.loads(latest_path.read_text())
    assert data["sources"]["http-fb"]["status"] == "blocked"
    assert "429" in data["sources"]["http-fb"]["error"]
    assert data["sources"]["http-fb"]["kept_offers"] == 1


def test_cli_workers_and_unified_nightly_workflow(monkeypatch):
    seen = {}
    monkeypatch.setattr(collect, "load_sources", lambda: [{"id": "s1", "group": "a"}])

    def _fake_run(only, skip_browser, budget, max_workers=collect.DEFAULT_HTTP_WORKERS):
        seen["max_workers"] = max_workers
        return {"ok": ["s1"], "partial": [], "failed": [], "skipped": [], "offers": 10}

    monkeypatch.setattr(collect, "run", _fake_run)

    assert collect.main(["--workers", "4"]) == 0
    assert seen["max_workers"] == 4
    with pytest.raises(SystemExit):
        collect.main(["--workers", "0"])

    workflow = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "collect.yml").read_text()
    cron_lines = [line.strip() for line in workflow.splitlines() if line.strip().startswith("- cron:")]
    assert len(cron_lines) == 1, f"Expected 1 unified nightly schedule, found {cron_lines}"
    assert "github.event.schedule ==" not in workflow
    assert "group:" in workflow and "only:" in workflow
    # Preserve split scrape/publish jobs and read-only default permissions
    assert "publish:" in workflow and "contents: read" in workflow
