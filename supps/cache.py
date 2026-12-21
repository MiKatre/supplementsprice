"""Facts read from product pages (protein per 100 g, net weight, third-party testing) change rarely.
Remember them per product URL so a nightly run only opens pages it hasn't seen in a month."""

import json
import os
import threading
from datetime import date, timedelta
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "data" / "enrich.json"
MAX_AGE = timedelta(days=30)
NULL_MAX_AGE = timedelta(days=5)


class Enrich:
    def __init__(self, path: Path = PATH):
        self.path = path
        self._lock = threading.Lock()
        self.data: dict[str, dict] = json.loads(path.read_text()) if path.exists() else {}

    def get(self, url: str) -> dict | None:
        with self._lock:
            facts = self.data.get(url)
            if not facts:
                return None
            max_age = MAX_AGE if facts.get("protein") is not None else NULL_MAX_AGE
            if date.fromisoformat(facts["checked"]) < date.today() - max_age:
                return None
            return dict(facts)

    def put(self, url: str, **facts) -> dict:
        with self._lock:
            entry = {**facts, "checked": date.today().isoformat()}
            self.data[url] = entry
            return dict(entry)

    def save(self):
        with self._lock:
            payload = json.dumps(self.data, ensure_ascii=False, indent=0, sort_keys=True) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(payload)
            os.replace(tmp, self.path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise


ENRICH = Enrich()


def enrich_whey_browser(
    offers, browser, budget: int, *, settle: float = 1.0, check_blocked=None, cache: Enrich | None = None
):
    """Incrementally enrich whey offers via a Playwright browser with ENRICH caching and a per-run budget."""
    from .http import Blocked
    from .normalize import protein_per_100g

    store = cache if cache is not None else ENRICH
    fetched = 0
    blocked = False
    for o in offers:
        if o.kind != "whey":
            continue
        facts = store.get(o.url)
        if facts is None and not blocked and fetched < budget:
            fetched += 1
            try:
                browser.goto(o.url, settle=settle)
                if check_blocked and check_blocked(browser):
                    blocked = True
                    continue
                text = browser.page_text()
            except Blocked:
                blocked = True
                continue
            except Exception:  # noqa: BLE001 - protein is enrichment; keep the price either way
                continue
            facts = store.put(o.url, protein=protein_per_100g(text))
        if facts is not None:
            o.protein_100g = facts.get("protein")
