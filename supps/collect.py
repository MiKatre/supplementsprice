"""Run every source, keep what each one returned, write data/latest.json and a dated history file.

    python -m supps.collect                 # all sources
    python -m supps.collect --only hsn,myprotein-es
    python -m supps.collect --skip-browser  # no Playwright sources

A source that fails keeps its previous offers (with their original capture time) so one bad night
doesn't empty the table. Each source's status lands in data/latest.json for the site to show.
"""

import argparse
import concurrent.futures
import importlib
import json
import math
import os
import queue
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

from .cache import ENRICH
from .http import Blocked, Fetcher
from .normalize import valid_offer
from .registry import enrich_offers, sync_registry

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ROOT / "sources.json"
LATEST = ROOT / "data" / "latest.json"
REGISTRY = ROOT / "data" / "registry.json"
HISTORY = ROOT / "data" / "history"
REVIEWED = ROOT / "reviewed" / "manual.json"
REPORT = ROOT / "runs" / "report.json"

# €/kg outside these ranges is a parsing error (sample sachet, bundle, wrong size), not a deal.
SANE = {"creatine": (6, 300), "whey": (12, 160)}
DROP_MIN_PREV = 10
# Match omega3-data's 7-day carryover window so failed/blocked shops do not keep stale prices forever.
MAX_CARRYOVER_DAYS = 7
DEFAULT_HTTP_WORKERS = 6


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def filter_carried_offers(
    offers: list[dict], now_iso: str, max_age_days: float = MAX_CARRYOVER_DAYS
) -> list[dict]:
    """Drop carried-over offers whose captured_at is missing or older than max_age_days."""
    now_dt = _parse_iso(now_iso)
    if now_dt is None:
        return []
    cutoff = now_dt.timestamp() - max_age_days * 86400
    kept = []
    for o in offers:
        cap_dt = _parse_iso(o.get("captured_at"))
        if cap_dt is None or cap_dt.timestamp() < cutoff:
            continue
        kept.append(o)
    return kept


def _last_ok(previous: dict, sid: str) -> str | None:
    prev_src = previous.get("sources", {}).get(sid, {})
    return prev_src.get("checked_at") if prev_src.get("status") == "ok" else prev_src.get("last_ok")


def _carry_untouched_status(previous: dict, sid: str, prev_offers: list[dict], kept: list[dict]) -> dict | None:
    """Update status for an unrun source (--only or --skip-browser), transitioning expired ok runs to skipped."""
    prev_st = previous.get("sources", {}).get(sid)
    if prev_st is None:
        return None
    st = dict(prev_st)
    if st.get("status") == "ok" and prev_offers and not kept:
        st.pop("offers", None)
        st["status"] = "skipped"
        st["kept_offers"] = 0
        last_ok = _last_ok(previous, sid)
        if last_ok:
            st["last_ok"] = last_ok
        return st
    if st.get("offers") is not None:
        st["offers"] = len(kept)
    if st.get("kept_offers") is not None or st.get("status") != "ok":
        st["kept_offers"] = len(kept)
    return st


def partial_reason(rows: list[dict], prev: list[dict], src: dict) -> str | None:
    """Return a short reason if fresh rows look like a partial scrape of prev, else None."""
    if not prev or src.get("allow_drop"):
        return None
    reasons = []
    if len(prev) >= DROP_MIN_PREV and len(rows) * 10 < len(prev) * 6:
        pct = round((len(prev) - len(rows)) / len(prev) * 100, 1)
        reasons.append(f"offers dropped {len(prev)}->{len(rows)} (-{pct}%)")
    prev_kinds = {o["kind"] for o in prev if o.get("kind") in SANE}
    fresh_kinds = {o["kind"] for o in rows if o.get("kind") in SANE}
    missing = sorted(prev_kinds - fresh_kinds)
    if missing:
        reasons.append(f"missing {', '.join(missing)}")
    return "; ".join(reasons) or None


def _browser(deadline: float = float("inf"), robots: Fetcher | None = None):
    from .browser import Browser

    b = Browser(robots=robots)
    b.deadline = deadline
    return b


class _DeadlineProxy:
    """Fallback per-source deadline view for test stubs that do not implement for_source()."""

    def __init__(self, target, deadline: float):
        self._target = target
        self.deadline = deadline

    def __getattr__(self, name: str):
        return getattr(self._target, name)


def _source_fetcher(fetch, deadline: float):
    if hasattr(fetch, "for_source"):
        return fetch.for_source(deadline)
    return _DeadlineProxy(fetch, deadline)


def load_sources() -> list[dict]:
    return json.loads(SOURCES.read_text())["sources"]


def sane(o: dict) -> bool:
    lo, hi = SANE[o["kind"]]
    return lo <= o["eur_kg"] <= hi


def dedupe(offers: list[dict]) -> list[dict]:
    best: dict[str, dict] = {}
    for o in offers:
        k = f"{o['shop']}|{o['url']}|{int(o['grams'])}"
        if k not in best or o["price"] < best[k]["price"]:
            best[k] = o
    return list(best.values())


def run(
    only: set[str] | None = None,
    skip_browser: bool = False,
    budget_minutes: float = 40,
    max_age_days: float = MAX_CARRYOVER_DAYS,
    max_workers: int = DEFAULT_HTTP_WORKERS,
) -> dict:
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    run_deadline = time.monotonic() + budget_minutes * 60
    previous = json.loads(LATEST.read_text()) if LATEST.exists() else {"offers": [], "sources": {}}
    prev_by_shop: dict[str, list] = {}
    for o in previous.get("offers", []):
        if valid_offer(o):
            prev_by_shop.setdefault(o["shop"], []).append(o)

    all_sources = load_sources()
    fetch = Fetcher()
    results_lock = threading.Lock()
    print_lock = threading.Lock()
    results_by_id: dict[str, dict] = {}
    offers_by_id: dict[str, list[dict]] = {}

    def _log(msg: str):
        with print_lock:
            print(msg, flush=True)

    def _record_result(sid: str, st: dict | None, shop_offers: list[dict], *, log: bool = True):
        with results_lock:
            if st is not None:
                results_by_id[sid] = st
            offers_by_id[sid] = shop_offers
        if log and st is not None:
            detail = st.get("error") or st.get("reason") or ""
            _log(f"{sid:24} {st['status']:8} {st.get('offers', st.get('kept_offers', 0)):4}  {detail[:120]}")

    def _record_budget_skip(src: dict, deferred_st: dict | None = None):
        sid = src["id"]
        meta = {k: src.get(k) for k in ("name", "market", "url", "adapter")}
        kept = filter_carried_offers(prev_by_shop.get(sid, []), now, max_age_days)
        if deferred_st is not None:
            st = {**deferred_st, "kept_offers": len(kept)}
        else:
            st = {**meta, "status": "skipped", "reason": "run time budget used up", "kept_offers": len(kept)}
            last_ok = _last_ok(previous, sid)
            if last_ok:
                st["last_ok"] = last_ok
        _record_result(sid, st, kept)

    def _finish_success(src: dict, meta: dict, got, elapsed: float):
        sid = src["id"]
        rows = [o.to_dict() for o in got]
        rows = dedupe([r for r in rows if sane(r) and valid_offer(r)])
        if not rows and src.get("expect_offers", True):
            raise RuntimeError("returned no creatine or whey offers")
        kept = filter_carried_offers(prev_by_shop.get(sid, []), now, max_age_days)
        reason = partial_reason(rows, kept, src)
        if reason:
            st = {
                **meta,
                "status": "partial",
                "partial_offers": len(rows),
                "kept_offers": len(kept),
                "reason": reason,
                "last_ok": _last_ok(previous, sid),
                "checked_at": now,
                "seconds": round(elapsed, 1),
            }
            _record_result(sid, st, kept)
        else:
            st = {
                **meta,
                "status": "ok",
                "offers": len(rows),
                "checked_at": now,
                "seconds": round(elapsed, 1),
            }
            _record_result(sid, st, rows)

    def _record_error(src: dict, meta: dict, e: Exception, elapsed: float):
        sid = src["id"]
        kept = filter_carried_offers(prev_by_shop.get(sid, []), now, max_age_days)
        st = {
            **meta,
            "status": "blocked" if isinstance(e, Blocked) else "failed",
            "error": f"{type(e).__name__}: {e}"[:300],
            "kept_offers": len(kept),
            "last_ok": _last_ok(previous, sid),
            "checked_at": now,
            "seconds": round(elapsed, 1),
        }
        if not isinstance(e, Blocked):
            with print_lock:
                traceback.print_exc()
        _record_result(sid, st, kept)

    http_sources: list[dict] = []
    browser_sources: list[dict] = []
    for src in all_sources:
        sid = src["id"]
        if only is not None and sid not in only:
            prev_offers = prev_by_shop.get(sid, [])
            kept = filter_carried_offers(prev_offers, now, max_age_days)
            st = _carry_untouched_status(previous, sid, prev_offers, kept)
            _record_result(sid, st, kept, log=False)
            continue
        meta = {k: src.get(k) for k in ("name", "market", "url", "adapter")}
        if src.get("paused"):
            kept = filter_carried_offers(prev_by_shop.get(sid, []), now, max_age_days)
            st = {**meta, "status": "paused", "reason": src["paused"], "kept_offers": len(kept)}
            last_ok = _last_ok(previous, sid)
            if last_ok:
                st["last_ok"] = last_ok
            _record_result(sid, st, kept, log=False)
            continue
        if src.get("browser") and skip_browser:
            prev_offers = prev_by_shop.get(sid, [])
            kept = filter_carried_offers(prev_offers, now, max_age_days)
            st = _carry_untouched_status(previous, sid, prev_offers, kept)
            _record_result(
                sid,
                st if st is not None else {**meta, "status": "skipped", "kept_offers": len(kept)},
                kept,
                log=False,
            )
            continue
        if src.get("browser"):
            browser_sources.append(src)
        else:
            http_sources.append(src)

    # Dedicated browser lane: runs browser-first sources and HTTP BROWSER_FALLBACK handoffs on one thread
    # (sync Playwright binds to its creating thread), then retries challenged browser sources once at the end.
    browser_queue: queue.Queue[tuple[dict, bool, float, dict | None] | None] = queue.Queue()
    for src in browser_sources:
        browser_queue.put((src, False, 0.0, None))
    stop_event = threading.Event()
    browser_lane_errors: list[BaseException] = []

    def _browser_lane():
        browser = None
        retries: list[tuple[dict, float, dict]] = []

        def _close_browser():
            nonlocal browser
            if browser is not None:
                try:
                    browser.close()
                except Exception:  # noqa: BLE001 - best-effort Chromium shutdown
                    with print_lock:
                        traceback.print_exc()
                browser = None

        def _open_browser(deadline: float):
            try:
                return _browser(deadline, robots=fetch)
            except TypeError:
                return _browser(deadline)

        def _run_browser_source(
            src: dict,
            attempt: int,
            is_fallback: bool,
            prior_elapsed: float,
            deferred_st: dict | None = None,
        ):
            nonlocal browser
            sid = src["id"]
            if time.monotonic() > run_deadline:
                _record_budget_skip(src, deferred_st=deferred_st)
                return
            if attempt == 2 and browser is not None:
                try:
                    browser.fresh()
                except Exception:  # noqa: BLE001 - recreate browser if context reset fails
                    _close_browser()
            meta = {k: src.get(k) for k in ("name", "market", "url", "adapter")}
            t0 = time.monotonic()
            src_budget_s = src.get("max_minutes", 8) * 60
            if is_fallback:
                src_budget_s = max(0.0, src_budget_s - prior_elapsed)
            source_deadline = min(run_deadline, t0 + src_budget_s)
            try:
                if is_fallback and src_budget_s <= 0:
                    raise Blocked("time budget for this source exhausted")
                mod = importlib.import_module(f".adapters.{src['adapter']}", __package__)
                browser = browser or _open_browser(source_deadline)
                browser.deadline = source_deadline
                if getattr(browser, "robots", None) is fetch:
                    browser.robots = _source_fetcher(fetch, source_deadline)
                elif getattr(browser, "robots", None) is not None:
                    browser.robots.deadline = source_deadline
                browser.delay = src.get("delay", 2.5)
                got = mod.collect(src, browser, now)
                if is_fallback:
                    meta["via"] = "browser"
                _finish_success(src, meta, got, prior_elapsed + (time.monotonic() - t0))
            except Exception as e:  # noqa: BLE001 - one source must never stop the others
                pw_browser = getattr(browser, "browser", None) if browser is not None else None
                if pw_browser is not None and hasattr(pw_browser, "is_connected") and not pw_browser.is_connected():
                    _close_browser()
                total_seconds = prior_elapsed + (time.monotonic() - t0)
                err_text = str(e)
                prev_blocked = previous.get("sources", {}).get(sid, {}).get("status") == "blocked"
                blocked_st = {
                    **meta,
                    "status": "blocked" if isinstance(e, Blocked) else "failed",
                    "error": f"{type(e).__name__}: {e}"[:300],
                    "last_ok": _last_ok(previous, sid),
                    "checked_at": now,
                    "seconds": round(total_seconds, 1),
                }
                if (
                    attempt == 1
                    and isinstance(e, Blocked)
                    and src.get("browser")
                    and "robots" not in err_text
                    and "budget" not in err_text
                    and not prev_blocked
                    and time.monotonic() < min(source_deadline, run_deadline)
                ):
                    retries.append((src, total_seconds, blocked_st))
                    _log(f"{sid:24} blocked ({err_text[:80]}); will retry at the end")
                    return
                _record_error(src, meta, e, total_seconds)

        try:
            while True:
                item = browser_queue.get()
                if item is None:
                    break
                if stop_event.is_set():
                    break
                src, is_fallback, prior_elapsed, deferred_st = item
                _run_browser_source(src, 1, is_fallback, prior_elapsed, deferred_st=deferred_st)
            if not stop_event.is_set():
                for src, prior_elapsed, deferred_st in retries:
                    if stop_event.is_set():
                        break
                    _run_browser_source(src, 2, False, prior_elapsed, deferred_st=deferred_st)
        except BaseException as exc:  # noqa: BLE001 - surface unexpected browser-lane failure to run()
            browser_lane_errors.append(exc)
        finally:
            _close_browser()

    def _run_http_source(src: dict):
        sid = src["id"]
        if time.monotonic() > run_deadline:
            _record_budget_skip(src)
            return
        meta = {k: src.get(k) for k in ("name", "market", "url", "adapter")}
        t0 = time.monotonic()
        source_deadline = min(run_deadline, t0 + src.get("max_minutes", 8) * 60)
        source_fetch = _source_fetcher(fetch, source_deadline)
        mod = None
        try:
            mod = importlib.import_module(f".adapters.{src['adapter']}", __package__)
            got = mod.collect(src, source_fetch, now)
            _finish_success(src, meta, got, time.monotonic() - t0)
        except Blocked as e:
            elapsed = time.monotonic() - t0
            err_text = str(e)
            if (
                mod is not None
                and getattr(mod, "BROWSER_FALLBACK", False)
                and not skip_browser
                and "robots" not in err_text
                and "budget" not in err_text
            ):
                deferred_st = {
                    **meta,
                    "status": "blocked",
                    "error": f"{type(e).__name__}: {e}"[:300],
                    "last_ok": _last_ok(previous, sid),
                    "checked_at": now,
                    "seconds": round(elapsed, 1),
                }
                _log(f"{sid:24} {e}; retrying in the browser")
                browser_queue.put((src, True, elapsed, deferred_st))
                return
            _record_error(src, meta, e, elapsed)
        except Exception as e:  # noqa: BLE001 - one source must never stop the others
            _record_error(src, meta, e, time.monotonic() - t0)

    browser_thread = None
    if not skip_browser and (browser_sources or http_sources):
        browser_thread = threading.Thread(target=_browser_lane, name="supps-browser")
        browser_thread.start()
    try:
        if http_sources:
            workers = max(1, min(int(max_workers), len(http_sources)))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="supps-http") as pool:
                futures = [pool.submit(_run_http_source, src) for src in http_sources]
                for fut in futures:
                    fut.result()
    except BaseException:
        stop_event.set()
        raise
    finally:
        if browser_thread is not None:
            browser_queue.put(None)
            browser_thread.join()
        fetch.close()
    if browser_lane_errors:
        raise browser_lane_errors[0]

    statuses: dict[str, dict] = {}
    offers: list[dict] = []
    for s in all_sources:
        sid = s["id"]
        if sid in results_by_id:
            statuses[sid] = results_by_id[sid]
        if sid in offers_by_id:
            offers.extend(offers_by_id[sid])

    ENRICH.save()

    # Hand-checked observations fill in shops we couldn't read this run (never override fresh data).
    if REVIEWED.exists():
        fresh_shops = {sid for sid, s in statuses.items() if s["status"] == "ok"}
        for r in json.loads(REVIEWED.read_text())["offers"]:
            if r["shop"] not in fresh_shops:
                offers.append(r)

    offers = [o for o in offers if valid_offer(o)]
    offers = dedupe(offers)
    registry = sync_registry(path=REGISTRY)
    enrich_offers(offers, registry)
    offers.sort(key=lambda o: (o["kind"], o["eur_kg"]))
    data = {"generated_at": now, "sources": statuses, "offers": offers}
    LATEST.parent.mkdir(parents=True, exist_ok=True)
    LATEST.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n")
    HISTORY.mkdir(parents=True, exist_ok=True)
    day = now[:10]
    (HISTORY / f"{day}.json").write_text(
        json.dumps(
            {"date": day, "prices": {f"{o['shop']}|{o['url']}|{int(o['grams'])}": o["price"] for o in offers
                                     if o.get("captured_at", "")[:10] == day}},
            ensure_ascii=False, sort_keys=True,
        ) + "\n"
    )
    targeted = {sid: v for sid, v in statuses.items() if only is None or sid in only}
    run_scope = {
        "offers": sum(v.get("offers", 0) for v in targeted.values() if v["status"] == "ok"),
        "ok": sorted(s for s, v in targeted.items() if v["status"] == "ok"),
        "partial": sorted(s for s, v in targeted.items() if v["status"] == "partial"),
        "failed": sorted(s for s, v in targeted.items() if v["status"] in ("failed", "blocked")),
        "skipped": sorted(s for s, v in targeted.items() if v["status"] == "skipped"),
    }
    report = {
        "generated_at": now,
        "offers": len(offers),
        "by_kind": {k: sum(o["kind"] == k for o in offers) for k in SANE},
        "ok": sorted(s for s, v in statuses.items() if v["status"] == "ok"),
        "partial": sorted(s for s, v in statuses.items() if v["status"] == "partial"),
        "failed": sorted(s for s, v in statuses.items() if v["status"] in ("failed", "blocked")),
        "skipped": sorted(s for s, v in statuses.items() if v["status"] == "skipped"),
        "run": run_scope,
        "requests": fetch.requests,
    }
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(json.dumps({**report, "sources": statuses}, indent=1) + "\n")
    print(json.dumps(report, indent=1))
    return report


DEFAULT_MIN_OK_RATIO = 0.5
DEFAULT_MIN_OK_OFFERS = 1


def _resolve_threshold(cli_val, env_name: str, parse, ap: argparse.ArgumentParser, *, low=0, high=None):
    val = cli_val
    if val is None:
        raw = os.environ.get(env_name, "").strip()
        if raw:
            try:
                val = parse(raw)
            except ValueError:
                ap.error(f"invalid {env_name}={raw!r}")
    if val is not None:
        if (isinstance(val, float) and not math.isfinite(val)) or val < low or (high is not None and val > high):
            ap.error(f"threshold out of range: {val!r}")
    return val


def check_health(
    report: dict,
    *,
    partial: bool = False,
    min_sources: int | None = None,
    min_ratio: float | None = None,
    min_offers: int | None = None,
) -> tuple[bool, str]:
    """Evaluate collector run health against configured thresholds.

    Evaluates the targeted run scope (`report["run"]` when present) so carried-over
    sources from other groups never mask failures or block recovery. Partial runs
    (--only / --group) skip default full-catalog ratios unless explicit thresholds
    are supplied, but still require at least one targeted source to succeed.
    """
    scope = report.get("run") or report
    ok_count = len(scope.get("ok", []))
    partial_count = len(scope.get("partial", []))
    failed_count = len(scope.get("failed", []))
    skipped_count = len(scope.get("skipped", []))
    total = ok_count + partial_count + failed_count + skipped_count
    total_offers = int(scope.get("offers", 0))
    summary = f"{ok_count}/{total} sources ok, {total_offers} fresh offers"

    has_explicit = any(v is not None for v in (min_sources, min_ratio, min_offers))
    if partial and not has_explicit:
        if total == 0 or ok_count > 0:
            return True, f"partial run ({summary})"
        return False, f"partial run yielded 0 sources ok ({summary})"

    eff_ratio = DEFAULT_MIN_OK_RATIO if (min_ratio is None and not partial) else min_ratio
    eff_offers = DEFAULT_MIN_OK_OFFERS if (min_offers is None and not partial) else min_offers

    reasons = []
    if total == 0:
        reasons.append("0 active sources")
    elif (
        ok_count == 0
        and (min_sources is None or min_sources > 0)
        and (eff_ratio is None or eff_ratio > 0)
        and (eff_offers is None or eff_offers > 0)
    ):
        reasons.append("0 sources ok")
    if min_sources is not None and ok_count < min_sources:
        reasons.append(f"ok sources {ok_count} < min {min_sources}")
    if eff_ratio is not None and total > 0 and (ok_count / total) < eff_ratio:
        reasons.append(f"ok ratio {ok_count / total:.2f} < min {eff_ratio:.2f}")
    if eff_offers is not None and total_offers < eff_offers:
        reasons.append(f"offers {total_offers} < min {eff_offers}")

    if reasons:
        return False, f"health check failed ({'; '.join(reasons)}; {summary})"
    return True, summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated source ids")
    ap.add_argument("--group", help="run the sources of one group from sources.json (a, b, c)")
    ap.add_argument("--skip-browser", action="store_true")
    ap.add_argument("--budget", type=float, default=40, help="minutes for the whole run")
    ap.add_argument(
        "--workers",
        type=int,
        default=None,
        help=f"max concurrent HTTP workers (default {DEFAULT_HTTP_WORKERS})",
    )
    ap.add_argument("--min-ok-sources", type=int, default=None)
    ap.add_argument("--min-ok-ratio", type=float, default=None)
    ap.add_argument("--min-ok-offers", type=int, default=None)
    a = ap.parse_args(argv)
    if a.workers is not None and a.workers < 1:
        ap.error(f"--workers must be >= 1, got {a.workers!r}")
    min_sources = _resolve_threshold(a.min_ok_sources, "SUPPS_MIN_OK_SOURCES", int, ap, low=0)
    min_ratio = _resolve_threshold(a.min_ok_ratio, "SUPPS_MIN_OK_RATIO", float, ap, low=0.0, high=1.0)
    min_offers = _resolve_threshold(a.min_ok_offers, "SUPPS_MIN_OK_OFFERS", int, ap, low=0)
    only = {s.strip() for s in a.only.split(",") if s.strip()} if a.only else None
    if a.group:
        group_ids = {s["id"] for s in load_sources() if s.get("group") == a.group}
        if not group_ids:
            ap.error(f"unknown group: {a.group!r}")
        only = (only or set()) | group_ids
    if a.workers is not None:
        report = run(only, a.skip_browser, a.budget, max_workers=a.workers)
    else:
        report = run(only, a.skip_browser, a.budget)
    healthy, message = check_health(
        report,
        partial=bool(a.only or a.group),
        min_sources=min_sources,
        min_ratio=min_ratio,
        min_offers=min_offers,
    )
    if not healthy:
        print(f"ERROR: {message}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
