import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from supps import collect
from supps.http import Blocked
from supps.model import Offer


def _load_site_build():
    build_path = Path(__file__).resolve().parent.parent / "site" / "build.py"
    spec = importlib.util.spec_from_file_location("supplementsprice_site_build", build_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _offer(shop: str, captured_at: str, price: float = 20.0, url: str | None = None) -> dict:
    return {
        "shop": shop,
        "market": "ES",
        "kind": "creatine",
        "product": f"{shop} Creatine 1kg",
        "url": url or f"https://{shop}.example/creatine",
        "grams": 1000,
        "price": price,
        "available": True,
        "captured_at": captured_at,
        "eur_kg": price,
    }


def test_filter_carried_offers_enforces_seven_day_ttl():
    now = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    now_iso = now.isoformat()
    offers = [
        _offer("fresh-same-day", now_iso),
        _offer("fresh-6d", (now - timedelta(days=6, hours=23)).isoformat()),
        _offer("boundary-7d", (now - timedelta(days=7)).isoformat()),
        _offer("expired-7d-1s", (now - timedelta(days=7, seconds=1)).isoformat()),
        _offer("expired-45d", (now - timedelta(days=45)).isoformat()),
        {**_offer("missing-ts", now_iso), "captured_at": None},
    ]

    kept = collect.filter_carried_offers(offers, now_iso)
    assert [o["shop"] for o in kept] == ["fresh-same-day", "fresh-6d", "boundary-7d"]


def test_run_applies_ttl_across_blocked_failed_paused_skipped_and_partial_branches(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    fresh_ts = (now - timedelta(days=3)).isoformat()
    stale_ts = (now - timedelta(days=12)).isoformat()
    last_ok_ts = (now - timedelta(days=12)).isoformat()

    sources = [
        {"id": "shop-blocked", "name": "Blocked Shop", "market": "ES",
         "url": "https://blocked.example", "adapter": "x"},
        {"id": "shop-failed", "name": "Failed Shop", "market": "ES", "url": "https://failed.example", "adapter": "x"},
        {"id": "shop-paused", "name": "Paused Shop", "market": "FR", "url": "https://paused.example", "adapter": "x",
         "paused": "temporarily disabled"},
        {"id": "shop-browser", "name": "Browser Shop", "market": "FR", "url": "https://browser.example", "adapter": "x",
         "browser": True},
        {"id": "shop-budget", "name": "Budget Shop", "market": "ES", "url": "https://budget.example", "adapter": "x"},
        {"id": "shop-recovered", "name": "Recovered Shop", "market": "ES",
         "url": "https://recovered.example", "adapter": "x"},
    ]

    previous = {
        "generated_at": fresh_ts,
        "sources": {
            "shop-blocked": {"status": "blocked", "last_ok": last_ok_ts, "kept_offers": 2},
            "shop-failed": {"status": "ok", "checked_at": fresh_ts, "offers": 2},
            "shop-paused": {"status": "ok", "checked_at": last_ok_ts, "offers": 1},
            "shop-browser": {"status": "blocked", "last_ok": last_ok_ts, "kept_offers": 2},
            "shop-budget": {"status": "ok", "checked_at": last_ok_ts, "offers": 1},
            "shop-recovered": {"status": "failed", "last_ok": last_ok_ts, "kept_offers": 12},
        },
        "offers": [
            _offer("shop-blocked", fresh_ts, url="https://blocked.example/fresh"),
            _offer("shop-blocked", stale_ts, url="https://blocked.example/stale"),
            _offer("shop-failed", fresh_ts, url="https://failed.example/fresh"),
            _offer("shop-failed", stale_ts, url="https://failed.example/stale"),
            _offer("shop-paused", stale_ts, url="https://paused.example/stale"),
            _offer("shop-browser", fresh_ts, url="https://browser.example/fresh"),
            _offer("shop-browser", stale_ts, url="https://browser.example/stale"),
            _offer("shop-budget", stale_ts, url="https://budget.example/stale"),
            *[_offer("shop-recovered", stale_ts, url=f"https://recovered.example/old-{i}") for i in range(12)],
        ],
    }

    latest_path = tmp_path / "data" / "latest.json"
    latest_path.parent.mkdir(parents=True)
    latest_path.write_text(json.dumps(previous))
    sources_path = tmp_path / "sources.json"
    sources_path.write_text(json.dumps({"sources": sources}))

    monkeypatch.setattr(collect, "LATEST", latest_path)
    monkeypatch.setattr(collect, "SOURCES", sources_path)
    monkeypatch.setattr(collect, "HISTORY", tmp_path / "data" / "history")
    monkeypatch.setattr(collect, "REVIEWED", tmp_path / "reviewed" / "manual.json")
    monkeypatch.setattr(collect, "REPORT", tmp_path / "runs" / "report.json")
    monkeypatch.setattr(collect.ENRICH, "save", lambda: None)
    monkeypatch.setattr(collect, "sync_registry", lambda **kw: {"fetched_at": "2026-12-20", "entries": []})

    class FakeFetcher:
        requests = 0
        deadline = float("inf")

        def close(self):
            pass

    monkeypatch.setattr(collect, "Fetcher", FakeFetcher)
    real_import = collect.importlib.import_module

    def fake_import(name, package=None):
        if not name.startswith(".adapters."):
            return real_import(name, package)

        def _collect(src, fetch, ts):
            if src["id"] == "shop-blocked":
                raise Blocked("HTTP 403")
            if src["id"] == "shop-recovered":
                return [
                    Offer(
                        shop="shop-recovered", market="ES", kind="creatine",
                        product=f"Recovered Creatine {i}", url=f"https://recovered.example/new-{i}",
                        grams=1000.0, price=20.0, captured_at=ts,
                    )
                    for i in range(3)
                ]
            raise RuntimeError("boom")

        return SimpleNamespace(collect=_collect, BROWSER_FALLBACK=False)

    monkeypatch.setattr(collect.importlib, "import_module", fake_import)

    # First run with skip_browser=True covers blocked, failed, paused, skip_browser, and expired-prior recovery.
    collect.run(
        only={"shop-blocked", "shop-failed", "shop-paused", "shop-browser", "shop-recovered"},
        skip_browser=True,
    )
    out = json.loads(latest_path.read_text())

    kept_urls = {o["url"] for o in out["offers"]}
    assert kept_urls == {
        "https://blocked.example/fresh",
        "https://failed.example/fresh",
        "https://browser.example/fresh",
        "https://recovered.example/new-0",
        "https://recovered.example/new-1",
        "https://recovered.example/new-2",
    }
    assert out["sources"]["shop-blocked"]["status"] == "blocked"
    assert out["sources"]["shop-blocked"]["kept_offers"] == 1
    assert out["sources"]["shop-blocked"]["last_ok"] == last_ok_ts
    assert out["sources"]["shop-failed"]["status"] == "failed"
    assert out["sources"]["shop-failed"]["kept_offers"] == 1
    assert out["sources"]["shop-failed"]["last_ok"] == fresh_ts
    assert out["sources"]["shop-paused"]["status"] == "paused"
    assert out["sources"]["shop-paused"]["kept_offers"] == 0
    assert out["sources"]["shop-paused"]["last_ok"] == last_ok_ts
    assert out["sources"]["shop-browser"]["kept_offers"] == 1
    # Unrun expired ok source (--only) transitions cleanly to skipped with last_ok instead of ok: 0 offers
    assert out["sources"]["shop-budget"]["status"] == "skipped"
    assert "offers" not in out["sources"]["shop-budget"]
    assert out["sources"]["shop-budget"]["kept_offers"] == 0
    assert out["sources"]["shop-budget"]["last_ok"] == last_ok_ts
    # Expired prior offers must not trigger partial_reason against a smaller fresh recovery
    assert out["sources"]["shop-recovered"]["status"] == "ok"
    assert out["sources"]["shop-recovered"]["offers"] == 3

    # Second run with exhausted budget covers the budget-exceeded skipped branch.
    latest_path.write_text(json.dumps(previous))
    collect.run(only={"shop-budget"}, budget_minutes=-1)
    out_budget = json.loads(latest_path.read_text())
    assert out_budget["sources"]["shop-budget"]["status"] == "skipped"
    assert out_budget["sources"]["shop-budget"]["kept_offers"] == 0
    assert out_budget["sources"]["shop-budget"]["last_ok"] == last_ok_ts
    assert all(o["shop"] != "shop-budget" for o in out_budget["offers"])


def test_site_build_preserves_last_ok_on_non_ok_shops(tmp_path, monkeypatch):
    site_build = _load_site_build()

    (tmp_path / "data").mkdir()
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "template.html").write_text("<div class=\"wrap\">__DATA__</div>")
    (tmp_path / "sources.json").write_text(
        json.dumps(
            {
                "sources": [
                    {"id": "ok-shop", "name": "OK Shop", "market": "ES", "url": "https://ok.example"},
                    {"id": "blocked-shop", "name": "Blocked Shop", "market": "ES", "url": "https://blocked.example"},
                ]
            }
        )
    )
    (tmp_path / "data" / "latest.json").write_text(
        json.dumps(
            {
                "generated_at": "2026-12-20T12:00:00+00:00",
                "sources": {
                    "ok-shop": {
                        "name": "OK Shop",
                        "market": "ES",
                        "url": "https://ok.example",
                        "status": "ok",
                        "offers": 1,
                        "checked_at": "2026-12-20T12:00:00+00:00",
                    },
                    "blocked-shop": {
                        "name": "Blocked Shop",
                        "market": "ES",
                        "url": "https://blocked.example",
                        "status": "blocked",
                        "kept_offers": 0,
                        "last_ok": "2026-12-10T10:00:00+00:00",
                        "checked_at": "2026-12-20T12:00:00+00:00",
                    },
                },
                "offers": [_offer("ok-shop", "2026-12-20T12:00:00+00:00")],
            }
        )
    )

    monkeypatch.setattr(site_build, "ROOT", tmp_path)
    site_build.build()

    site_data = json.loads((tmp_path / "data" / "site.json").read_text())
    assert "last_ok" not in site_data["shops"]["ok-shop"]
    assert site_data["shops"]["blocked-shop"]["status"] == "blocked"
    assert site_data["shops"]["blocked-shop"]["kept_offers"] == 0
    assert site_data["shops"]["blocked-shop"]["last_ok"] == "2026-12-10T10:00:00+00:00"
