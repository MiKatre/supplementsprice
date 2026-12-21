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

    # Serial sum is 8 * 0.18s = 1.44s. Parallel (6 HTTP + 1 browser lane) should be ~0.36s (< 0.70s).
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
    # Deterministic sources order matching sources.json
    assert list(latest["sources"].keys()) == [s["id"] for s in sources]
    # Exact offer sort order: (kind, eur_kg)
    sort_keys = [(o["kind"], o["eur_kg"]) for o in latest["offers"]]
    assert sort_keys == sorted(sort_keys)
    # History and report schemas intact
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
        # 1. Two threads hitting the same hostname must never overlap and must obey crawl_delay (0.12s).
        urls = [f"http://127.0.0.1:{port1}/p{i}" for i in range(4)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            res = list(pool.map(lambda u: fetcher.for_source(float("inf")).text(u), urls))
        assert res == ["ok"] * 4
        assert state["max_in_flight"] == 1, "Concurrent requests to the same hostname detected"
        assert state["robots_hits"] == 1, "robots.txt should be fetched once and cached across threads"
        assert fetcher.requests == 4
        for prev_end, next_start in zip(state["ends"], state["starts"][1:]):
            assert next_start - prev_end >= 0.10, f"Per-host crawl_delay violated: gap={next_start - prev_end:.3f}s"

        # 2. Requests to distinct hostnames (different ports = distinct netloc) must run concurrently.
        diff_urls = [f"http://127.0.0.1:{port2}/a", f"http://127.0.0.1:{port3}/b"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            res2 = list(pool.map(lambda u: fetcher.for_source(float("inf")).text(u), diff_urls))
        assert res2 == ["ok", "ok"]
        assert cross["max_in_flight"] == 2, "Distinct hostnames should run concurrently"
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
    reloaded = json.loads(cache_path.read_text())
    assert len(reloaded) == 200


def test_isolated_per_source_deadlines_and_prior_offer_retention(tmp_path, monkeypatch):
    monkeypatch.setattr("supps.http.validate_url", lambda url, **kw: url)
    # Ensure signal.SIGALRM is no longer used in supps.collect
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
            "max_minutes": 0.002,  # 0.12s deadline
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

    # Attempt-2 retry with fresh() must happen AFTER attempt-1 browser & fallback jobs, and before close().
    assert events.index("challenged-attempt-1") < events.index("fresh") < events.index("challenged-attempt-2")
    assert events.index("fallback-browser-ok") < events.index("fresh")
    assert events[-1] == "close"
    assert events.count("robots-blocked") == 1


def test_browser_deadline_enforcement(monkeypatch):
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
    monkeypatch.setattr(browser_mod, "validate_url", lambda url, **kw: url)

    stub_robots = SimpleNamespace(allowed=lambda url, deadline=None: True, close=lambda: None)
    b = browser_mod.Browser(delay=0, robots=stub_robots)
    try:
        # Already-expired deadline raises Blocked before touching Playwright
        b.deadline = time.monotonic() - 1.0
        with pytest.raises(Blocked, match="time budget"):
            b.goto("https://shop.test/")
        fake_page.goto.assert_not_called()

        # Short finite deadline passes capped timeout to page.goto
        b.deadline = time.monotonic() + 0.05
        def _slow_goto(url, wait_until="domcontentloaded", timeout=45000):
            assert timeout <= 100
            time.sleep(0.06)
            raise TimeoutError("navigation timed out")

        fake_page.goto.side_effect = _slow_goto
        with pytest.raises(Blocked, match="time budget"):
            b.goto("https://shop.test/")
    finally:
        b.close()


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
