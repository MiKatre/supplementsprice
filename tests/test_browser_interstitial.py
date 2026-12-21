import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from supps import browser as browser_mod
from supps import collect
from supps.http import Blocked
from supps.model import Offer


def _make_mock_browser(
    monkeypatch,
    *,
    status: int = 200,
    titles: list[str] | None = None,
    body_text: str = "Creatina Monohidrato 500g 19.90 EUR",
    wait_hook=None,
    delay: float = 0.0,
    interstitial_timeout: float = 10.0,
    interstitial_poll: float = 1.0,
):
    """Build a Browser instance backed by a mocked Playwright page and robots checker."""
    title_seq = list(titles or ["Normal Shop"])
    title_idx = {"i": 0}
    wait_calls: list[int] = []

    def _get_title():
        i = min(title_idx["i"], len(title_seq) - 1)
        return title_seq[i]

    def _wait_for_timeout(ms: int):
        wait_calls.append(ms)
        title_idx["i"] += 1
        if wait_hook is not None:
            wait_hook(ms)

    fake_page = MagicMock()
    fake_page.goto.return_value = SimpleNamespace(status=status)
    fake_page.title.side_effect = _get_title
    fake_page.wait_for_timeout.side_effect = _wait_for_timeout
    fake_page.evaluate.return_value = body_text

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

    b = browser_mod.Browser(
        delay=delay,
        interstitial_timeout=interstitial_timeout,
        interstitial_poll=interstitial_poll,
    )
    b.robots.allowed = lambda url: True
    return b, fake_page, wait_calls


def test_interstitial_polling_caps_at_10_seconds_default(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(browser_mod.time, "monotonic", lambda: clock["now"])

    b, fake_page, wait_calls = _make_mock_browser(
        monkeypatch,
        status=403,
        titles=["Un momento…"],
        wait_hook=lambda ms: clock.__setitem__("now", clock["now"] + ms / 1000.0),
    )
    try:
        assert b.interstitial_timeout == 10.0
        assert b.interstitial_poll == 1.0
        with pytest.raises(Blocked, match="HTTP 403"):
            b.goto("https://shop.example/creatina", settle=0)
        assert wait_calls == [1000] * 10
        assert sum(wait_calls) == 10_000
        fake_page.wait_for_load_state.assert_not_called()
    finally:
        b.close()


@pytest.mark.parametrize(
    ("status", "initial_title"),
    [
        (403, "Just a moment..."),
        (403, "Un momento…"),
        (503, "Please wait"),
        (503, "Shop Loading"),
    ],
)
def test_interstitial_breaks_early_when_title_clears(monkeypatch, status, initial_title):
    clock = {"now": 100.0}
    monkeypatch.setattr(browser_mod.time, "monotonic", lambda: clock["now"])

    b, fake_page, wait_calls = _make_mock_browser(
        monkeypatch,
        status=status,
        titles=[initial_title, initial_title, "Creatina Monohidrato - Tienda"],
        wait_hook=lambda ms: clock.__setitem__("now", clock["now"] + ms / 1000.0),
    )
    try:
        resp = b.goto("https://shop.example/creatina", settle=0)
        assert resp.status == status
        assert len(wait_calls) <= 2
        fake_page.wait_for_load_state.assert_called_once_with("domcontentloaded")
    finally:
        b.close()


def test_interstitial_exits_early_on_source_deadline(monkeypatch):
    clock = {"now": 500.0}
    monkeypatch.setattr(browser_mod.time, "monotonic", lambda: clock["now"])

    b, _, wait_calls = _make_mock_browser(
        monkeypatch,
        status=403,
        titles=["Just a moment..."],
        wait_hook=lambda ms: clock.__setitem__("now", clock["now"] + ms / 1000.0),
        interstitial_timeout=10.0,
        interstitial_poll=1.0,
    )
    try:
        b.deadline = 502.5
        with pytest.raises(Blocked, match="HTTP 403"):
            b.goto("https://shop.example/creatina", settle=0)
        assert wait_calls == [1000, 1000, 500]
        assert clock["now"] == pytest.approx(502.5)
    finally:
        b.close()


@pytest.mark.parametrize(
    ("status", "title"),
    [
        (401, "Unauthorized"),
        (401, "Just a moment..."),
        (403, "403 Forbidden"),
        (429, "Too Many Requests"),
    ],
)
def test_hard_http_blocks_fail_fast_without_polling(monkeypatch, status, title):
    b, _, wait_calls = _make_mock_browser(
        monkeypatch,
        status=status,
        titles=[title],
    )
    try:
        with pytest.raises(Blocked, match=f"HTTP {status}"):
            b.goto("https://shop.example/creatina", settle=0)
        assert wait_calls == []
    finally:
        b.close()


@pytest.mark.parametrize(
    ("status", "title"),
    [
        (200, "Attention Required! | Cloudflare"),
        (403, "Access Denied"),
        (503, "Robot Check"),
        (200, "Verify you are human"),
    ],
)
def test_explicit_interactive_challenge_titles_fail_fast_without_polling(monkeypatch, status, title):
    b, _, wait_calls = _make_mock_browser(
        monkeypatch,
        status=status,
        titles=[title],
    )
    try:
        with pytest.raises(Blocked):
            b.goto("https://shop.example/creatina", settle=0)
        assert wait_calls == []
    finally:
        b.close()


def test_interstitial_transitioning_to_challenge_stops_polling_immediately(monkeypatch):
    clock = {"now": 200.0}
    monkeypatch.setattr(browser_mod.time, "monotonic", lambda: clock["now"])

    b, _, wait_calls = _make_mock_browser(
        monkeypatch,
        status=403,
        titles=["Just a moment...", "Attention Required! | Cloudflare"],
        wait_hook=lambda ms: clock.__setitem__("now", clock["now"] + ms / 1000.0),
    )
    try:
        with pytest.raises(Blocked, match="Attention Required"):
            b.goto("https://shop.example/creatina", settle=0)
        assert wait_calls == [1000]
    finally:
        b.close()


def test_blocked_goto_respects_wall_clock_interstitial_timeout_budget(monkeypatch):
    timeout_budget = 0.15
    b, _, wait_calls = _make_mock_browser(
        monkeypatch,
        status=403,
        titles=["Un momento…"],
        wait_hook=lambda ms: time.sleep(ms / 1000.0),
        interstitial_timeout=timeout_budget,
        interstitial_poll=0.04,
    )
    try:
        t0 = time.monotonic()
        with pytest.raises(Blocked, match="HTTP 403"):
            b.goto("https://shop.example/creatina", settle=0)
        elapsed = time.monotonic() - t0
        assert len(wait_calls) >= 1
        assert elapsed <= timeout_budget + 0.08, (
            f"blocked Browser.goto took {elapsed:.3f}s, exceeding interstitial_timeout={timeout_budget:.3f}s"
        )
    finally:
        b.close()


class _DummyFetcher:
    def __init__(self):
        self.deadline = float("inf")
        self.requests = 0

    def close(self):
        pass


class _DummyBrowser:
    def __init__(self, deadline: float = float("inf")):
        self.deadline = deadline
        self.delay = 2.5
        self.fresh_calls = 0

    def fresh(self):
        self.fresh_calls += 1

    def close(self):
        pass


def _fresh_ts(days_ago: int = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


def _make_offer(shop: str, idx: int, captured_at: str) -> Offer:
    return Offer(
        shop=shop,
        market="ES",
        kind="creatine",
        product=f"Creatina {idx}",
        url=f"https://{shop}.test/creatine/{idx}",
        grams=1000.0,
        price=20.0,
        captured_at=captured_at,
    )


def _setup_collect(tmp_path, monkeypatch, sources, previous):
    sources_path = tmp_path / "sources.json"
    latest_path = tmp_path / "data" / "latest.json"
    history_dir = tmp_path / "data" / "history"
    reviewed_path = tmp_path / "reviewed" / "manual.json"
    report_path = tmp_path / "runs" / "report.json"

    sources_path.write_text(json.dumps({"sources": sources}))
    latest_path.parent.mkdir(parents=True, exist_ok=True)
    latest_path.write_text(json.dumps(previous))

    monkeypatch.setattr(collect, "ROOT", tmp_path)
    monkeypatch.setattr(collect, "SOURCES", sources_path)
    monkeypatch.setattr(collect, "LATEST", latest_path)
    monkeypatch.setattr(collect, "HISTORY", history_dir)
    monkeypatch.setattr(collect, "REVIEWED", reviewed_path)
    monkeypatch.setattr(collect, "REPORT", report_path)
    monkeypatch.setattr(collect, "Fetcher", _DummyFetcher)
    monkeypatch.setattr(collect.ENRICH, "save", lambda: None)
    monkeypatch.setattr(collect, "sync_registry", lambda **kw: {"fetched_at": "2026-12-20", "entries": []})

    dummy_browser = _DummyBrowser()
    monkeypatch.setattr(collect, "_browser", lambda deadline=float("inf"): dummy_browser)
    return latest_path, dummy_browser


def _patch_fake_adapter(monkeypatch, fn):
    real_import = collect.importlib.import_module

    def _import(name, package=None):
        if name == ".adapters.fake_browser_adapter":
            return SimpleNamespace(collect=fn)
        return real_import(name, package)

    monkeypatch.setattr(collect.importlib, "import_module", _import)


def test_collect_skips_retry_for_previously_blocked_source(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    src = {
        "id": "hsn",
        "name": "HSN",
        "market": "ES",
        "url": "https://www.hsnstore.com",
        "adapter": "fake_browser_adapter",
        "browser": True,
    }
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "hsn": {
                "name": "HSN",
                "market": "ES",
                "url": src["url"],
                "adapter": "fake_browser_adapter",
                "status": "blocked",
                "kept_offers": 2,
                "last_ok": prior_ts,
                "checked_at": prior_ts,
            }
        },
        "offers": [_make_offer("hsn", i, prior_ts).to_dict() for i in range(2)],
    }
    latest_path, dummy_browser = _setup_collect(tmp_path, monkeypatch, [src], previous)

    clock = {"now": 100.0}
    monkeypatch.setattr(collect.time, "monotonic", lambda: clock["now"])

    calls = {"count": 0}

    def _blocked_collect(s, b, now):
        calls["count"] += 1
        clock["now"] += 10.4
        raise Blocked("HTTP 403 / 'Un momento…'")

    _patch_fake_adapter(monkeypatch, _blocked_collect)

    collect.run(only={"hsn"})
    data = json.loads(latest_path.read_text())
    st = data["sources"]["hsn"]

    assert calls["count"] == 1
    assert dummy_browser.fresh_calls == 0
    assert st["status"] == "blocked"
    assert st["kept_offers"] == 2
    assert st["seconds"] == 10.4


def test_collect_retries_newly_blocked_source_and_records_combined_seconds(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    src = {
        "id": "nutrimuscle",
        "name": "Nutrimuscle",
        "market": "FR",
        "url": "https://www.nutrimuscle.com",
        "adapter": "fake_browser_adapter",
        "browser": True,
    }
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "nutrimuscle": {
                "name": "Nutrimuscle",
                "market": "FR",
                "url": src["url"],
                "adapter": "fake_browser_adapter",
                "status": "ok",
                "offers": 2,
                "checked_at": prior_ts,
            }
        },
        "offers": [_make_offer("nutrimuscle", i, prior_ts).to_dict() for i in range(2)],
    }
    latest_path, dummy_browser = _setup_collect(tmp_path, monkeypatch, [src], previous)

    clock = {"now": 100.0}
    monkeypatch.setattr(collect.time, "monotonic", lambda: clock["now"])

    durations = [10.5, 10.2]
    calls = {"count": 0}

    def _always_blocked(s, b, now):
        clock["now"] += durations[calls["count"]]
        calls["count"] += 1
        raise Blocked("HTTP 403 / 'Un momento…'")

    _patch_fake_adapter(monkeypatch, _always_blocked)

    collect.run(only={"nutrimuscle"})
    st = json.loads(latest_path.read_text())["sources"]["nutrimuscle"]

    assert calls["count"] == 2
    assert dummy_browser.fresh_calls == 1
    assert st["status"] == "blocked"
    assert st["seconds"] == 20.7


def test_collect_retry_recovery_records_combined_seconds(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    src = {
        "id": "decathlon-es",
        "name": "Decathlon ES",
        "market": "ES",
        "url": "https://www.decathlon.es",
        "adapter": "fake_browser_adapter",
        "browser": True,
    }
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "decathlon-es": {
                "name": "Decathlon ES",
                "market": "ES",
                "url": src["url"],
                "adapter": "fake_browser_adapter",
                "status": "ok",
                "offers": 2,
                "checked_at": prior_ts,
            }
        },
        "offers": [_make_offer("decathlon-es", i, prior_ts).to_dict() for i in range(2)],
    }
    latest_path, dummy_browser = _setup_collect(tmp_path, monkeypatch, [src], previous)

    clock = {"now": 100.0}
    monkeypatch.setattr(collect.time, "monotonic", lambda: clock["now"])

    calls = {"count": 0}

    def _flaky_collect(s, b, now):
        calls["count"] += 1
        if calls["count"] == 1:
            clock["now"] += 4.2
            raise Blocked("HTTP 403 / 'Un momento…'")
        clock["now"] += 3.5
        return [_make_offer("decathlon-es", i, now) for i in range(2)]

    _patch_fake_adapter(monkeypatch, _flaky_collect)

    collect.run(only={"decathlon-es"})
    st = json.loads(latest_path.read_text())["sources"]["decathlon-es"]

    assert calls["count"] == 2
    assert dummy_browser.fresh_calls == 1
    assert st["status"] == "ok"
    assert st["offers"] == 2
    assert st["seconds"] == 7.7


def test_collect_skips_retry_when_run_deadline_reached(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    src = {
        "id": "goldnutricion",
        "name": "GoldNutricion",
        "market": "ES",
        "url": "https://www.goldnutricion.es",
        "adapter": "fake_browser_adapter",
        "browser": True,
    }
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "goldnutricion": {
                "name": "GoldNutricion",
                "market": "ES",
                "url": src["url"],
                "adapter": "fake_browser_adapter",
                "status": "ok",
                "offers": 2,
                "checked_at": prior_ts,
            }
        },
        "offers": [_make_offer("goldnutricion", i, prior_ts).to_dict() for i in range(2)],
    }
    latest_path, dummy_browser = _setup_collect(tmp_path, monkeypatch, [src], previous)

    clock = {"now": 100.0}
    monkeypatch.setattr(collect.time, "monotonic", lambda: clock["now"])

    calls = {"count": 0}

    def _slow_blocked(s, b, now):
        calls["count"] += 1
        clock["now"] += 65.0  # exceeds 1-minute run_deadline
        raise Blocked("HTTP 403 / 'Un momento…'")

    _patch_fake_adapter(monkeypatch, _slow_blocked)

    collect.run(only={"goldnutricion"}, budget_minutes=1.0)
    st = json.loads(latest_path.read_text())["sources"]["goldnutricion"]

    assert calls["count"] == 1
    assert dummy_browser.fresh_calls == 0
    assert st["status"] == "blocked"
    assert st["seconds"] == 65.0
