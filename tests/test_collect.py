import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from supps import collect
from supps.model import Offer


def _fresh_ts(days_ago: int = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(microsecond=0).isoformat()


def _make_offer(shop: str, kind: str, idx: int, captured_at: str = "2026-12-13T10:00:00+00:00") -> Offer:
    price = 20.0 if kind == "creatine" else 25.0
    return Offer(
        shop=shop,
        market="ES",
        kind=kind,
        product=f"{kind.title()} Product {idx}",
        url=f"https://{shop}.test/{kind}/{idx}",
        grams=1000.0,
        price=price,
        captured_at=captured_at,
    )


def _make_rows(shop: str, creatine: int = 0, whey: int = 0, captured_at: str = "2026-12-13T10:00:00+00:00"):
    rows = [_make_offer(shop, "creatine", i, captured_at).to_dict() for i in range(creatine)]
    rows += [_make_offer(shop, "whey", i, captured_at).to_dict() for i in range(whey)]
    return rows


def test_partial_reason_drop_threshold_and_min_prev():
    prev_10 = _make_rows("shop-a", whey=10)
    # Exact 40% drop (10 -> 6) is allowed
    assert collect.partial_reason(_make_rows("shop-a", whey=6), prev_10, {"id": "shop-a"}) is None
    # Over 40% drop (10 -> 5, 50%) triggers guard
    reason = collect.partial_reason(_make_rows("shop-a", whey=5), prev_10, {"id": "shop-a"})
    assert reason is not None and "10->5" in reason
    # Below 10 prior offers (9 -> 4, same kind) does not trigger drop guard
    prev_9 = _make_rows("shop-a", whey=9)
    assert collect.partial_reason(_make_rows("shop-a", whey=4), prev_9, {"id": "shop-a"}) is None


def test_partial_reason_missing_kind_below_min_prev():
    prev = _make_rows("shop-a", creatine=3, whey=3)
    fresh = _make_rows("shop-a", whey=3)
    reason = collect.partial_reason(fresh, prev, {"id": "shop-a"})
    assert reason == "missing creatine"


def test_partial_reason_allow_drop_override():
    prev = _make_rows("amazon-es", creatine=64, whey=70)
    fresh = _make_rows("amazon-es", whey=7)
    assert collect.partial_reason(fresh, prev, {"id": "amazon-es", "allow_drop": True}) is None


class _DummyFetcher:
    def __init__(self):
        self.deadline = float("inf")
        self.requests = 0

    def close(self):
        pass


def _setup_collect_paths(tmp_path, monkeypatch, sources, previous):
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
    return latest_path, report_path


def _patch_adapter(monkeypatch, fake_mod):
    real_import = collect.importlib.import_module

    def _import(name, package=None):
        if name == ".adapters.fake_adapter":
            return fake_mod
        return real_import(name, package)

    monkeypatch.setattr(collect.importlib, "import_module", _import)


def test_amazon_es_partial_drop_retains_prior_and_survives_subsequent_failure(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    src = {
        "id": "amazon-es",
        "name": "Amazon ES",
        "market": "ES",
        "url": "https://www.amazon.es",
        "adapter": "fake_adapter",
    }
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "amazon-es": {
                "name": "Amazon ES",
                "market": "ES",
                "url": "https://www.amazon.es",
                "adapter": "fake_adapter",
                "status": "ok",
                "offers": 134,
                "checked_at": prior_ts,
                "seconds": 12.0,
            }
        },
        "offers": _make_rows("amazon-es", creatine=64, whey=70, captured_at=prior_ts),
    }
    latest_path, _ = _setup_collect_paths(tmp_path, monkeypatch, [src], previous)

    # Run 1: partial scrape returning only 7 whey offers (0 creatine)
    fake_partial = SimpleNamespace(
        collect=lambda s, f, now: [_make_offer("amazon-es", "whey", i, now) for i in range(7)]
    )
    _patch_adapter(monkeypatch, fake_partial)

    rep1 = collect.run(only={"amazon-es"}, skip_browser=True)
    data1 = json.loads(latest_path.read_text())
    st1 = data1["sources"]["amazon-es"]
    assert st1["status"] == "partial"
    assert st1["partial_offers"] == 7
    assert st1["kept_offers"] == 134
    assert "offers" not in st1
    assert "134->7" in st1["reason"]
    assert "missing creatine" in st1["reason"]
    assert st1["last_ok"] == prior_ts
    assert len(data1["offers"]) == 134
    assert sum(1 for o in data1["offers"] if o["kind"] == "creatine") == 64
    assert rep1["partial"] == ["amazon-es"]

    # Run 2: subsequent total failure still carries over all 134 healthy offers and preserves last_ok
    def _fail(s, f, now):
        raise RuntimeError("total failure")

    fake_fail = SimpleNamespace(collect=_fail)
    _patch_adapter(monkeypatch, fake_fail)

    collect.run(only={"amazon-es"}, skip_browser=True)
    data2 = json.loads(latest_path.read_text())
    st2 = data2["sources"]["amazon-es"]
    assert st2["status"] == "failed"
    assert st2["kept_offers"] == 134
    assert st2["last_ok"] == prior_ts
    assert len(data2["offers"]) == 134
    assert sum(1 for o in data2["offers"] if o["kind"] == "creatine") == 64


def test_duplicate_adapter_rows_do_not_bypass_partial_drop_guard(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    src = {
        "id": "shop-dup",
        "name": "Shop Dup",
        "market": "ES",
        "url": "https://shop-dup.test",
        "adapter": "fake_adapter",
    }
    previous = {
        "generated_at": prior_ts,
        "sources": {"shop-dup": {"name": "Shop Dup", "market": "ES", "url": src["url"],
                                 "status": "ok", "offers": 10, "checked_at": prior_ts}},
        "offers": _make_rows("shop-dup", whey=10, captured_at=prior_ts),
    }
    latest_path, _ = _setup_collect_paths(tmp_path, monkeypatch, [src], previous)
    # 5 unique offers duplicated twice = 10 raw rows, 5 deduped (< 60% of 10)
    fake_dup = SimpleNamespace(
        collect=lambda s, f, now: [_make_offer("shop-dup", "whey", i, now) for i in range(5)] * 2
    )
    _patch_adapter(monkeypatch, fake_dup)

    collect.run(only={"shop-dup"}, skip_browser=True)
    st = json.loads(latest_path.read_text())["sources"]["shop-dup"]
    assert st["status"] == "partial"
    assert st["partial_offers"] == 5
    assert st["kept_offers"] == 10


def test_allow_drop_in_sources_json_permits_downsizing(tmp_path, monkeypatch):
    prior_ts = _fresh_ts(1)
    src = {
        "id": "amazon-es",
        "name": "Amazon ES",
        "market": "ES",
        "url": "https://www.amazon.es",
        "adapter": "fake_adapter",
        "allow_drop": True,
    }
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "amazon-es": {
                "name": "Amazon ES",
                "market": "ES",
                "url": "https://www.amazon.es",
                "adapter": "fake_adapter",
                "status": "ok",
                "offers": 134,
                "checked_at": prior_ts,
            }
        },
        "offers": _make_rows("amazon-es", creatine=64, whey=70, captured_at=prior_ts),
    }
    latest_path, _ = _setup_collect_paths(tmp_path, monkeypatch, [src], previous)
    fake_downsize = SimpleNamespace(
        collect=lambda s, f, now: [_make_offer("amazon-es", "whey", i, now) for i in range(7)]
    )
    _patch_adapter(monkeypatch, fake_downsize)

    collect.run(only={"amazon-es"}, skip_browser=True)
    data = json.loads(latest_path.read_text())
    st = data["sources"]["amazon-es"]
    assert st["status"] == "ok"
    assert st["offers"] == 7
    assert len(data["offers"]) == 7


def test_site_build_emits_valid_snapshot_with_partial_source(tmp_path, monkeypatch):
    build_path = Path(__file__).resolve().parent.parent / "site" / "build.py"
    spec = importlib.util.spec_from_file_location("supps_site_build", build_path)
    site_build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(site_build)

    (tmp_path / "data").mkdir()
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "template.html").write_text('<div class="wrap">__DATA__</div>')
    (tmp_path / "sources.json").write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "id": "amazon-es",
                        "name": "Amazon ES",
                        "market": "ES",
                        "url": "https://www.amazon.es",
                    }
                ]
            }
        )
    )
    (tmp_path / "data" / "latest.json").write_text(
        json.dumps(
            {
                "generated_at": "2026-12-14T10:00:00+00:00",
                "sources": {
                    "amazon-es": {
                        "name": "Amazon ES",
                        "market": "ES",
                        "url": "https://www.amazon.es",
                        "status": "partial",
                        "partial_offers": 7,
                        "kept_offers": 10,
                        "reason": "offers dropped 10->7",
                    }
                },
                "offers": _make_rows("amazon-es", creatine=5, whey=5),
            }
        )
    )
    monkeypatch.setattr(site_build, "ROOT", tmp_path)

    site_build.build()
    snapshot = json.loads((tmp_path / "data" / "site.json").read_text())
    assert snapshot["generated_at"] == "2026-12-14T10:00:00+00:00"
    assert snapshot["shops"]["amazon-es"]["status"] == "partial"
    assert snapshot["shops"]["amazon-es"]["kept_offers"] == 10
    assert len(snapshot["offers"]) == 10


def test_check_health_thresholds_and_partial_skipped_accounting():
    healthy, _ = collect.check_health({"ok": ["a", "b"], "partial": [], "failed": ["c"], "skipped": [], "offers": 120})
    assert healthy is True

    # Partial and skipped count toward total denominator
    healthy, msg = collect.check_health(
        {"ok": ["a"], "partial": ["p1"], "failed": [], "skipped": ["s1"], "offers": 120}
    )
    assert healthy is False and "ok ratio" in msg

    healthy, msg = collect.check_health({"ok": ["a", "b"], "failed": [], "offers": 50}, min_sources=3)
    assert healthy is False and "ok sources" in msg

    healthy, msg = collect.check_health({"ok": ["a", "b"], "failed": [], "offers": 50}, min_offers=100)
    assert healthy is False and "offers 50 < min 100" in msg

    # Partial runs without explicit thresholds pass, with explicit thresholds enforce them
    assert collect.check_health({"ok": ["a"], "failed": ["b", "c", "d"], "offers": 10}, partial=True)[0] is True
    assert collect.check_health(
        {"ok": ["a"], "failed": ["b", "c", "d"], "offers": 10}, partial=True, min_ratio=0.5
    )[0] is False


def test_main_returns_nonzero_when_unhealthy_and_zero_on_partial(monkeypatch):
    monkeypatch.setattr(
        collect,
        "load_sources",
        lambda: [{"id": "s1", "group": "a"}, {"id": "s2", "group": "a"}, {"id": "s3", "group": "b"}],
    )
    monkeypatch.setattr(
        collect,
        "run",
        lambda only, skip_browser, budget: {
            "ok": ["s1"], "partial": [], "failed": ["s2", "s3"], "skipped": [], "offers": 20,
        },
    )

    assert collect.main([]) == 1
    assert collect.main(["--min-ok-ratio", "0.3"]) == 0
    assert collect.main(["--only", "s1"]) == 0
    assert collect.main(["--group", "a"]) == 0
    assert collect.main(["--group", "a", "--min-ok-ratio", "0.5"]) == 1


def test_group_health_check_evaluates_targeted_sources_not_carried_over_groups(tmp_path, monkeypatch):
    import pytest

    prior_ts = _fresh_ts(1)
    sources = [
        {"id": "grp-a1", "name": "A1", "market": "ES", "url": "https://a1.test",
         "adapter": "fake_adapter", "group": "a"},
        {"id": "grp-a2", "name": "A2", "market": "ES", "url": "https://a2.test",
         "adapter": "fake_adapter", "group": "a"},
        {"id": "grp-b1", "name": "B1", "market": "ES", "url": "https://b1.test",
         "adapter": "fake_adapter", "group": "b"},
    ]
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "grp-a1": {"status": "ok", "offers": 50, "checked_at": prior_ts},
            "grp-a2": {"status": "ok", "offers": 50, "checked_at": prior_ts},
            "grp-b1": {"status": "ok", "offers": 50, "checked_at": prior_ts},
        },
        "offers": (
            _make_rows("grp-a1", whey=50, captured_at=prior_ts)
            + _make_rows("grp-a2", whey=50, captured_at=prior_ts)
            + _make_rows("grp-b1", whey=50, captured_at=prior_ts)
        ),
    }
    _setup_collect_paths(tmp_path, monkeypatch, sources, previous)

    def _boom(s, f, now):
        raise RuntimeError("group b down")

    _patch_adapter(monkeypatch, SimpleNamespace(collect=_boom))

    # Group b fails completely: global report still has 2/3 ok and 150 carried offers,
    # but targeted run scope has 0/1 ok and 0 fresh offers -> must fail!
    assert collect.main(["--group", "b", "--min-ok-ratio", "0.3", "--min-ok-offers", "10"]) == 1
    assert collect.main(["--group", "b"]) == 1

    # Explicit min_offers=0 allows 0-offer run; NaN ratio and unknown group fail argparse cleanly
    assert collect.check_health({"ok": [], "failed": ["b1"], "offers": 0}, partial=True, min_offers=0)[0] is True
    with pytest.raises(SystemExit):
        collect.main(["--group", "nonexistent"])
    with pytest.raises(SystemExit):
        collect.main(["--min-ok-ratio", "nan"])


def test_browser_fallback_does_not_bypass_robots_crawl_delay(tmp_path, monkeypatch):
    from supps.http import Blocked

    prior_ts = _fresh_ts(1)
    src = {
        "id": "slow-shop",
        "name": "Slow Shop",
        "market": "ES",
        "url": "https://slow-shop.test",
        "adapter": "fake_adapter",
    }
    previous = {
        "generated_at": prior_ts,
        "sources": {
            "slow-shop": {
                "name": "Slow Shop",
                "market": "ES",
                "url": src["url"],
                "adapter": "fake_adapter",
                "status": "ok",
                "offers": 10,
                "checked_at": prior_ts,
            }
        },
        "offers": _make_rows("slow-shop", whey=10, captured_at=prior_ts),
    }
    latest_path, _ = _setup_collect_paths(tmp_path, monkeypatch, [src], previous)

    browser_called = False

    def _fail_browser(deadline=float("inf")):
        nonlocal browser_called
        browser_called = True
        raise AssertionError("browser fallback must not run for robots.txt refusal")

    monkeypatch.setattr(collect, "_browser", _fail_browser)

    def _blocked_robots(s, f, now):
        raise Blocked("robots.txt crawl-delay 600s exceeds max 30s for slow-shop.test")

    _patch_adapter(monkeypatch, SimpleNamespace(BROWSER_FALLBACK=True, collect=_blocked_robots))

    collect.run(only={"slow-shop"}, skip_browser=False)
    data = json.loads(latest_path.read_text())
    st = data["sources"]["slow-shop"]
    assert browser_called is False
    assert st["status"] == "blocked"
    assert "robots.txt crawl-delay 600s" in st["error"]
    assert st["kept_offers"] == 10
    assert len(data["offers"]) == 10

