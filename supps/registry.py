"""Public anti-doping certification registries (Informed Sport, Informed Choice, Cologne List).

Modeled on omega3-data/omega/ifos.py: fetches public product listings politely, caches a JSON
snapshot at data/registry.json with per-program fallback on errors, and matches creatine and whey
offers using normalized brand/product tokens plus an explicit brand alias table.

    python -m supps.registry                  # sync if cache is stale (>7 days)
    python -m supps.registry --force          # force refresh all registries
    python -m supps.registry --enrich-latest  # attach lab metadata to data/latest.json
"""

import argparse
import html as htmllib
import json
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .http import Fetcher
from .netsec import is_http_url, safe_urljoin
from .normalize import TESTED

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_PATH = ROOT / "data" / "registry.json"
LATEST_PATH = ROOT / "data" / "latest.json"
MAX_AGE = timedelta(days=7)

INFORMED_SPORT_SITEMAP = "https://sport.wetestyoutrust.com/sitemap.xml"
INFORMED_CHOICE_SITEMAP = "https://choice.wetestyoutrust.com/sitemap.xml"
COLOGNE_LIST_URL = "https://www.koelnerliste.com/en/product-database?type=1578915678"
COLOGNE_LIST_BASE = "https://www.koelnerliste.com"
_EXPECTED_HOSTS = {
    "Informed Sport": {"sport.wetestyoutrust.com"},
    "Informed Choice": {"choice.wetestyoutrust.com"},
    "Cologne List": {"www.koelnerliste.com", "koelnerliste.com"},
}

# Program priority when an offer matches multiple registries (batch-tested first).
PROGRAM_PRIORITY = {
    "Informed Sport": 0,
    "Informed Choice": 1,
    "Cologne List": 2,
}

# Shops whose previous snapshots were inflated by full-HTML TESTED scans.
_LEGACY_HTML_SHOPS = {"bulk-es", "bulk-fr", "myprotein-es", "esn", "hsn"}

# Generic single words stripped from company names that must never match as standalone title regexes.
_BRAND_TITLE_STOP = {
    "usa", "raw", "plus", "pas", "brand", "core", "form", "gold", "pro", "pure", "max", "one", "fit",
    "bio", "eco", "top", "big", "all", "new", "now", "the", "red", "blue", "white", "black", "green",
    "power", "active", "strong", "clean", "smart", "total", "prime", "first", "super", "ultra",
    "extra", "daily", "sport", "force", "elite", "alpha", "optimum", "natural", "nature", "nutri",
    "applied", "science", "body", "life", "whey", "creatine", "protein", "isolate",
}
_SHORT_TITLE_BRANDS = {"esn", "hsn", "usn", "qnt", "sis"}

# Legal and generic company suffixes stripped during brand normalization.
_LEGAL = re.compile(
    r"\b(inc|ltd|llc|gmbh|s\.?l\.?u?|s\.?a\.?|sas|sarl|b\.?v\.?|co|kg|corp|corporation|company|limited|"
    r"pty|ag|as|a/s|ab|oy|srl|spa|kft|laboratories|laboratorios|laboratoires|labs?|formulations|"
    r"products|health|international|group|europe|things|sports?|nutrition|nutraceuticals?|"
    r"supplements?|powders?)\b\.?",
    re.I,
)

# Registry product-line qualifiers that must also appear in the offer title to match.
_REQUIRED_QUALIFIERS = {"elite", "professional", "platinum", "gold", "pro", "native", "raw"}

# Harmless extra tokens allowed on generic creatine monohydrate offers (prevents distinct sub-lines like "Crealite").
_CREATINE_EXTRA_OK = {
    "creatine", "creatinas", "monohydrate", "monohidratada", "micronized", "creapure",
    "200", "mesh", "pure", "100", "gluten", "free", "vegan", "vegana", "vegane",
    "bote", "polvo", "poudre", "neutro", "unflavoured", "sabor",
}

# Non-EU regional-only registry suffixes (when not preceded by "excl" / "global").
_NON_EU_REGIONS = re.compile(
    r"\b(usa|us|can|canada|ind|india|aspac|apac|latam|jpn|japan|aus|anz|mex|bra|kr|kor)\b", re.I
)
_REGION_TOKENS = {"global", "excl", "usa", "us", "can", "canada", "ind", "india", "eu", "uk", "emea", "aspac", "latam"}

# Explicit retail brand -> canonical registry brand key (after norm_brand).
ALIASES: dict[str, str] = {
    "fitmart": "esn",
    "esn": "esn",
    "226ers": "226ers",
    "myprotein": "myprotein",
    "my protein": "myprotein",
    "bulk": "bulk",
    "optimum": "optimum",
    "on": "optimum",
    "on optimum": "optimum",
    "applied": "applied",
    "crown": "crown",
    "dymatize": "dymatize",
    "sis": "science",
    "science in": "science",
    "science": "science",
    "gymbeam": "gymbeam",
    "body attack": "body attack",
    "biotechusa": "biotechusa",
    "biotech usa": "biotechusa",
    "biotech": "biotechusa",
    "scitec": "scitec",
    "nutrimuscle": "nutrimuscle",
    "hsn": "hsn",
    "active powerbar": "powerbar",
    "powerbar": "powerbar",
    "prozis": "prozis",
    "weider": "weider",
    "multipower": "multipower",
    "foodspring": "foodspring",
    "qnt": "qnt",
    "usn": "usn",
    "eafit": "eafit",
    "eric favre": "eric favre",
    "olimp": "olimp",
    "ostrovit": "ostrovit",
    "cellucor": "cellucor",
    "body & fit": "body fit",
    "body and fit": "body fit",
    "bodyandfit": "body fit",
    "quamtrax": "quamtrax",
    "life pro": "life pro",
    "amix": "amix",
    "ironmaxx": "ironmaxx",
    "nutrend": "nutrend",
    "inkospor": "inkospor",
    "all stars": "all stars",
    "frey": "frey",
}

# Single-brand shop ids used as fallback brand when an offer omits brand.
SHOP_BRANDS: dict[str, str] = {
    "myprotein-es": "Myprotein",
    "myprotein-fr": "Myprotein",
    "bulk-es": "Bulk",
    "bulk-fr": "Bulk",
    "esn": "ESN",
    "crown": "Crown Sport Nutrition",
    "226ers": "226ERS",
    "nutrimuscle": "Nutrimuscle",
    "bodyandfit": "Body & Fit",
    "prozis-es": "Prozis",
    "prozis-fr": "Prozis",
    "novoma": "Novoma",
    "nutrimea": "Nutrimea",
    "eiyolab": "Eiyolab",
    "quamtrax": "Quamtrax",
    "hsn": "HSN",
}

_SYNONYMS: dict[str, str] = {
    "creatina": "creatine",
    "kreatin": "creatine",
    "monohidrato": "monohydrate",
    "monohidratada": "monohydrate",
    "monohydratee": "monohydrate",
    "monohydrat": "monohydrate",
    "micronizada": "micronized",
    "micronisee": "micronized",
    "micronised": "micronized",
    "proteina": "protein",
    "proteinas": "protein",
    "proteine": "protein",
    "proteines": "protein",
    "proteins": "protein",
    "suero": "whey",
    "lactoserum": "whey",
    "molkenprotein": "whey",
    "aislado": "isolate",
    "aislada": "isolate",
    "isolat": "isolate",
    "isolado": "isolate",
    "isolated": "isolate",
    "concentrado": "concentrate",
    "concentrada": "concentrate",
    "concentre": "concentrate",
    "concentree": "concentrate",
    "hidrolizado": "hydrolysed",
    "hidrolizada": "hydrolysed",
    "hydrolysee": "hydrolysed",
    "hydrolyse": "hydrolysed",
    "hydrolyzed": "hydrolysed",
    "hydrolysate": "hydrolysed",
    "nativa": "native",
    "natif": "native",
    "clara": "clear",
    "transparente": "clear",
    "puro": "pure",
    "pura": "pure",
    "pur": "pure",
}

_STOPWORDS = {
    "a", "an", "and", "au", "aux", "con", "de", "del", "des", "du", "en", "et", "for", "in", "la",
    "le", "les", "mit", "of", "para", "per", "por", "pour", "sans", "sin", "the", "with", "y",
    "powder", "polvo", "poudre", "pulver", "suplemento", "supplement", "supplements", "sabor",
    "saveur", "flavour", "flavor", "arome", "aroma", "geschmack", "tomas", "dosis", "servings",
    "serving", "portions", "portion", "doses", "dose", "pack", "bote", "pot", "bolsa", "sachet",
    "tub", "bag", "jar", "pouch", "eu", "uk", "es", "fr", "us", "new", "formula", "edition",
    "chocolate", "chocolat", "schoko", "cocoa", "cacao", "vainilla", "vanilla", "vanille",
    "fresa", "strawberry", "fraise", "erdbeere", "neutro", "neutral", "natural", "nature",
    "unflavoured", "unflavored", "plain", "cookies", "cream", "crema", "creme", "banana",
    "banane", "platano", "caramel", "caramelo", "salted", "coffee", "cafe", "mango", "lemon",
    "limon", "citron", "peach", "melocoton", "peche", "berry", "berries", "orange", "naranja",
    "apple", "manzana", "pomme", "watermelon", "sandia", "pasteque", "double", "rich", "extreme",
    "milk", "leche", "lait", "french", "ice", "delicious", "white", "dark", "negro", "noir",
    "peanut", "butter", "cacahuete", "hazelnut", "avellana", "noisette", "cinnamon", "canela",
    "cannelle", "coconut", "coco", "matcha", "mint", "menta", "menthe", "pistachio", "pistacho",
    "pistache", "raspberry", "frambuesa", "framboise", "blueberry", "arandano", "myrtille",
    "cherry", "cereza", "cerise", "pineapple", "pina", "ananas", "mojito", "cola", "tropical",
    "citrus", "citricos", "agrumes", "toffee", "fudge", "brownie", "cake", "cookie", "biscuit",
    "galleta", "speculoos", "stracciatella", "tiramisu", "mocha", "moka", "latte", "espresso",
    "yogurt", "yoghurt", "cheesecake", "lemonade", "lime", "lima", "citronnade", "cranberry",
    "passion", "fruit", "maracuya", "kiwi", "melon", "grape", "uva", "raisin", "bitter", "sweet",
    "iced", "tea", "chai", "honey", "miel", "almond", "almendra", "amande", "walnut", "nuez",
    "smooth", "creamy", "classic", "original",
}

_SIZE_RX = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:kg|kilos?|g|gr|grs|mg|ml|l|lbs?|oz|caps?|tabs?)\b", re.I)

_CREATINE_REJECT = re.compile(
    r"\b(gumm|caps|capsule|tablet|tab|chew|bar|gel|shot|drink|pre[- ]?work|gainer|mass|whey|"
    r"protein|bcaa|eaa|amino|electrolyte|hydration|recovery|hcl|kre[- ]?alk|nitrate|malate|"
    r"citrate|caffeine|beta[- ]?alanine|glutamine|collagen|stack|complex|blend|plus)\b",
    re.I,
)
_WHEY_REJECT = re.compile(
    r"\b(vegan|plant|soy|soja|pea|rice|hemp|egg|beef|casein|collagen|gainer|mass|bar|cookie|"
    r"brownie|pancake|oats|porridge|pudding|spread|rtd|ready[- ]?to[- ]?drink|shake\b|shot|"
    r"gel|capsule|tablet|gumm|creatine|bcaa|eaa|pre[- ]?work|electrolyte|hydration|recovery|"
    r"caffeine|glutamine|vitamin|omega|meal|diet|slim|keto)\b",
    re.I,
)


def _ascii(text: str | None) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()


def norm_brand(name: str | None) -> str:
    """Normalize a brand or company name and resolve known aliases."""
    s = _ascii(re.sub(r"[™®]", "", name or ""))
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"\b(?:s\.?\s*l\.?\s*u?|s\.?\s*a\.?|b\.?\s*v\.?|co\.?\s*kg)\b", " ", s, flags=re.I)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = _LEGAL.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        return ""
    if s in ALIASES:
        return ALIASES[s]
    compact = s.replace(" ", "")
    if compact in ALIASES:
        return ALIASES[compact]
    return s


def _safe_registry_url(url: str | None, program: str) -> str | None:
    if not url or not is_http_url(url):
        return None
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https":
        return None
    allowed = _EXPECTED_HOSTS.get(program)
    if allowed and parsed.netloc.lower() not in allowed:
        return None
    return url


def slug_to_label(slug: str) -> str:
    """Turn a URL slug like 'clear-whey-isolate' into 'Clear Whey Isolate'."""
    parts = [p for p in re.split(r"[-_]+", slug.strip("/")) if p]
    out = []
    for p in parts:
        if p.lower() in {"esn", "hsn", "usn", "qnt", "sis", "wpi", "wpc", "cfm", "100", "226ers"}:
            out.append(p.upper())
        else:
            out.append(p.capitalize())
    return " ".join(out)


def parse_informed_sitemap(xml_text: str, program: str) -> list[dict]:
    """Parse Informed Sport / Informed Choice sitemap.xml into registry entries."""
    entries: list[dict] = []
    seen: set[str] = set()
    for block in re.findall(r"<url>(.*?)</url>", xml_text, re.S):
        loc_m = re.search(r"<loc>([^<]+)</loc>", block)
        if not loc_m:
            continue
        url = _safe_registry_url(htmllib.unescape(loc_m.group(1).strip()), program)
        if not url:
            continue
        path = unquote(urlsplit(url).path).strip("/")
        parts = path.split("/")
        # Only English canonical /supplement-search/<brand>/<product>
        if len(parts) != 3 or parts[0] != "supplement-search":
            continue
        if url in seen:
            continue
        seen.add(url)
        brand_slug, prod_slug = parts[1], parts[2]
        lastmod_m = re.search(r"<lastmod>([^<]+)</lastmod>", block)
        brand_label = slug_to_label(brand_slug)
        prod_label = slug_to_label(prod_slug)
        entries.append(
            {
                "program": program,
                "brand": brand_label,
                "brand_norm": norm_brand(brand_label),
                "product": prod_label,
                "url": url,
                "lot": None,
                "updated_at": lastmod_m.group(1)[:10] if lastmod_m else None,
            }
        )
    return entries


def parse_cologne_list(payload: dict) -> list[dict]:
    """Parse Cologne List JSON product database payload into registry entries."""
    items = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        return []
    entries: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        prod = " ".join((item.get("produkt") or "").split())
        company = " ".join((item.get("unternehmen") or "").split())
        rel_link = (item.get("product_link") or "").strip()
        if not prod or not company or not rel_link:
            continue
        url = _safe_registry_url(safe_urljoin(COLOGNE_LIST_BASE, rel_link), "Cologne List")
        if not url or url in seen:
            continue
        seen.add(url)
        entries.append(
            {
                "program": "Cologne List",
                "brand": company,
                "brand_norm": norm_brand(company),
                "product": prod,
                "url": url,
                "lot": None,
                "category": (item.get("kategorie") or "").strip() or None,
            }
        )
    return entries


def _is_ts_fresh(ts: str | None, max_age: timedelta) -> bool:
    if not ts:
        return False
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - dt < max_age
    except ValueError:
        return False


def _is_fresh(data: dict, max_age: timedelta = MAX_AGE) -> bool:
    programs = data.get("programs") or {}
    if not all(
        (programs.get(p) or {}).get("status") == "ok"
        and _is_ts_fresh((programs.get(p) or {}).get("checked_at"), max_age)
        for p in PROGRAM_PRIORITY
    ):
        return False
    return _is_ts_fresh(data.get("fetched_at"), max_age)


def load_cached_registry(path: Path = REGISTRY_PATH) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:  # noqa: BLE001
            pass
    return {"fetched_at": None, "programs": {}, "entries": []}


def sync_registry(
    fetch: Fetcher | None = None,
    path: Path = REGISTRY_PATH,
    force: bool = False,
    max_age: timedelta = MAX_AGE,
) -> dict:
    """Fetch public registry listings with HTTP caching and per-program fallback."""
    previous = load_cached_registry(path)
    if not force and previous.get("entries") and _is_fresh(previous, max_age=max_age):
        return previous

    owns_fetcher = fetch is None
    if owns_fetcher:
        fetch = Fetcher(delay=1.0, timeout=25)

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    prev_by_program: dict[str, list[dict]] = {}
    for e in previous.get("entries", []):
        prev_by_program.setdefault(e["program"], []).append(e)

    sources = [
        ("Informed Sport", INFORMED_SPORT_SITEMAP, lambda f, u: parse_informed_sitemap(f.text(u), "Informed Sport")),
        ("Informed Choice", INFORMED_CHOICE_SITEMAP, lambda f, u: parse_informed_sitemap(f.text(u), "Informed Choice")),
        ("Cologne List", COLOGNE_LIST_URL, lambda f, u: parse_cologne_list(f.json(u))),
    ]

    entries: list[dict] = []
    programs_meta: dict[str, dict] = {}
    try:
        for prog, url, loader in sources:
            try:
                got = loader(fetch, url)
                if not got:
                    raise RuntimeError("empty registry response")
                entries.extend(got)
                programs_meta[prog] = {"status": "ok", "count": len(got), "checked_at": now, "url": url}
            except Exception as e:  # noqa: BLE001 - retain cached snapshot if a registry fails
                kept = prev_by_program.get(prog, [])
                entries.extend(kept)
                prev_meta = (previous.get("programs") or {}).get(prog, {})
                programs_meta[prog] = {
                    "status": "cached",
                    "count": len(kept),
                    "checked_at": prev_meta.get("checked_at"),
                    "error": f"{type(e).__name__}: {e}"[:200],
                    "url": url,
                }
    finally:
        if owns_fetcher:
            fetch.close()

    snapshot = {
        "fetched_at": now if any(m["status"] == "ok" for m in programs_meta.values()) else previous.get("fetched_at"),
        "programs": programs_meta,
        "entries": entries,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=1) + "\n")
    return snapshot


def _is_non_eu_only(product_name: str) -> bool:
    """True for region-locked non-EU listings like 'Impact Whey Isolate Usa' (not 'Global Excl Usa')."""
    low = _ascii(product_name)
    if "global" in low or "excl" in low or re.search(r"\b(eu|europe|emea)\b", low):
        return False
    return bool(_NON_EU_REGIONS.search(low))


def product_tokens(text: str, brand_norm: str = "") -> list[str]:
    """Extract canonical, flavour-free tokens from a product title."""
    s = _ascii(text)
    s = _SIZE_RX.sub(" ", s)
    s = re.sub(r"[^a-z0-9+ ]", " ", s)
    brand_words = set(brand_norm.split()) if brand_norm else set()
    tokens: list[str] = []
    for raw in s.split():
        tok = _SYNONYMS.get(raw, raw)
        if tok in _STOPWORDS or tok in _REGION_TOKENS or tok in brand_words:
            continue
        if tok.isdigit() and tok not in {"100", "90", "80", "2"}:
            continue
        if len(tok) == 1 and tok != "2":
            continue
        if tok not in tokens:
            tokens.append(tok)
    return tokens


def _entry_kind(entry: dict) -> str | None:
    """Classify a registry entry as 'creatine', 'whey', or None."""
    if _is_non_eu_only(entry.get("product") or ""):
        return None
    text = f"{entry.get('product', '')} {entry.get('category', '')}"
    low = _ascii(text)
    if re.search(r"\b(creatine|creatina|kreatin|creapure)\b", low):
        if _CREATINE_REJECT.search(low):
            return None
        return "creatine"
    if re.search(
        r"\b(whey|isoclear|iso100|iso\s*whey|isolate|isolat|hydro\s*whey|designer\s*whey|"
        r"gold\s*standard|pro\s*whey|impact\s*whey|clear\s*whey)\b",
        low,
    ):
        if _WHEY_REJECT.search(low):
            return None
        return "whey"
    return None


def _whey_subkind(tokens: set[str]) -> str | None:
    if "clear" in tokens or "isoclear" in tokens:
        return "clear"
    if "hydrolysed" in tokens or "hydro" in tokens or "hydrowhey" in tokens:
        return "hydrolysed"
    if "isolate" in tokens or "iso" in tokens or "iso100" in tokens:
        return "isolate"
    if "concentrate" in tokens:
        return "concentrate"
    return None


class RegistryIndex:
    """In-memory index of registry entries grouped by canonical brand and supplement kind."""

    def __init__(self, snapshot: dict):
        self.checked_at: str = (snapshot.get("fetched_at") or datetime.now(timezone.utc).isoformat())[:10]
        self.program_checked: dict[str, str] = {
            prog: meta["checked_at"][:10]
            for prog, meta in (snapshot.get("programs") or {}).items()
            if isinstance(meta, dict) and meta.get("checked_at")
        }
        self.by_brand_kind: dict[tuple[str, str], list[dict]] = {}
        self.brand_patterns: list[tuple[str, re.Pattern]] = []
        known_brands: dict[str, set[str]] = {}

        for e in snapshot.get("entries", []):
            kind = _entry_kind(e)
            if not kind:
                continue
            bn = norm_brand(e.get("brand_norm") or e.get("brand"))
            if not bn or len(bn) < 2:
                continue
            toks = product_tokens(e["product"], bn)
            if not toks:
                continue
            rec = {**e, "brand_norm": bn, "kind": kind, "tokens": set(toks)}
            self.by_brand_kind.setdefault((bn, kind), []).append(rec)
            known_brands.setdefault(bn, set())
            if bn not in _BRAND_TITLE_STOP and (len(bn) >= 4 or bn in _SHORT_TITLE_BRANDS):
                known_brands[bn].add(bn)
            raw_b = _ascii(re.sub(r"[™®]", "", e.get("brand") or ""))
            raw_b = re.sub(r"[^a-z0-9 ]", " ", raw_b)
            raw_b = re.sub(r"\s+", " ", raw_b).strip()
            if raw_b and raw_b not in _BRAND_TITLE_STOP and (len(raw_b) >= 4 or raw_b in _SHORT_TITLE_BRANDS):
                known_brands[bn].add(raw_b)

        for alias, canon in ALIASES.items():
            if canon in known_brands and alias not in _BRAND_TITLE_STOP and (
                len(alias) >= 4 or alias in _SHORT_TITLE_BRANDS
            ):
                known_brands[canon].add(alias)

        # Sort longest brand phrase first so "optimum nutrition" beats shorter names.
        phrases: list[tuple[str, str]] = []
        for canon, names in known_brands.items():
            for phrase in names:
                phrases.append((phrase, canon))
        phrases.sort(key=lambda x: -len(x[0]))
        seen_p: set[str] = set()
        for phrase, canon in phrases:
            if phrase in seen_p:
                continue
            seen_p.add(phrase)
            self.brand_patterns.append((canon, re.compile(rf"(?<!\w){re.escape(phrase)}(?!\w)")))

    def infer_brand(self, offer: dict) -> str:
        """Resolve canonical brand from offer.brand, offer.shop, or (only if missing) product title."""
        for candidate in (offer.get("brand"), SHOP_BRANDS.get(offer.get("shop") or "")):
            if candidate:
                bn = norm_brand(candidate)
                if bn:
                    return bn
        title = re.sub(r"[^a-z0-9 ]", " ", _ascii(offer.get("product")))
        title = re.sub(r"\s+", " ", title).strip()
        for canon, rx in self.brand_patterns:
            if rx.search(title):
                return canon
        return ""

    def match(self, offer: dict) -> dict | None:
        """Return best matching registry entry for an offer, or None."""
        kind = offer.get("kind")
        if kind not in ("creatine", "whey"):
            return None
        bn = self.infer_brand(offer)
        if not bn:
            return None
        candidates = self.by_brand_kind.get((bn, kind))
        if not candidates:
            return None

        o_title_low = _ascii(offer.get("product"))
        if kind == "creatine" and re.search(r"\b(chew|chews|gomme|gommes|gumm|caps|capsule|tablet)\b", o_title_low):
            return None

        o_tokens = set(product_tokens(offer.get("product") or "", bn))
        if not o_tokens:
            return None
        o_sub = _whey_subkind(o_tokens) if kind == "whey" else None
        o_creapure = bool(offer.get("creapure")) or "creapure" in o_tokens

        best: tuple[tuple, dict] | None = None
        for rec in candidates:
            r_tokens = rec["tokens"]
            common = o_tokens & r_tokens
            if not common:
                continue

            # Special product lines (Elite, Professional, Platinum, etc.) must appear in the offer title.
            missing_qualifiers = (r_tokens & _REQUIRED_QUALIFIERS) - o_tokens
            if missing_qualifiers:
                continue

            if kind == "whey":
                r_sub = _whey_subkind(r_tokens)
                # Prevent Clear Whey matching regular whey, or Isolate/Hydrolysed matching plain Whey.
                if (o_sub == "clear") != (r_sub == "clear"):
                    continue
                if (o_sub == "hydrolysed") != (r_sub == "hydrolysed"):
                    continue
                if (o_sub == "isolate") != (r_sub == "isolate"):
                    continue
                if o_sub == "concentrate" and r_sub in ("isolate", "hydrolysed", "clear"):
                    continue
            else:
                r_creapure = "creapure" in r_tokens
                # A Creapure-only registry entry should only match Creapure offers.
                if r_creapure and not o_creapure:
                    continue
                # Generic creatine monohydrate entries must not absorb distinct named sub-lines (e.g. "Crealite").
                if r_tokens <= {"creatine", "monohydrate", "micronized"} and (o_tokens - r_tokens) - _CREATINE_EXTRA_OK:
                    continue

            # Compute token coverage of the registry product name and offer name.
            cov_reg = len(common) / len(r_tokens)
            cov_off = len(common) / len(o_tokens)

            # Matching rules:
            # 1) Full containment of registry product tokens (e.g. "Clear Whey Isolate" in offer title)
            #    with >=2 shared tokens, or 1 distinguishing non-generic token like "isoclear"/"creapure".
            generic_only = common <= {"whey", "protein", "creatine", "monohydrate", "100"}
            if cov_reg == 1.0 and (len(common) >= 2 or not generic_only):
                score = (1.0, cov_off, len(common))
            elif len(common) >= 2 and cov_reg >= 0.75 and cov_off >= 0.5 and not (kind == "whey" and generic_only):
                score = (cov_reg, cov_off, len(common))
            elif kind == "creatine" and "creatine" in common and "monohydrate" in common and cov_reg >= 0.66:
                score = (cov_reg, cov_off, len(common))
            else:
                continue

            prio = -PROGRAM_PRIORITY.get(rec["program"], 9)
            rank = (score[0], score[1], score[2], prio)
            if best is None or rank > best[0]:
                best = (rank, rec)

        return best[1] if best else None


def detect_claim_program(text: str | None) -> str | None:
    if not text:
        return None
    low = _ascii(text)
    if re.search(r"informed[- ]?sport", low):
        return "Informed Sport"
    if re.search(r"informed[- ]?choice", low):
        return "Informed Choice"
    if re.search(r"kolner liste|koelner liste|cologne list", low):
        return "Cologne List"
    return None


def enrich_offers(
    offers: list[dict],
    snapshot: dict,
    *,
    clean_legacy_html_claims: bool = False,
) -> list[dict]:
    """Attach structured `lab` metadata to every offer and keep `tested: bool` consistent."""
    index = RegistryIndex(snapshot)
    checked_at = index.checked_at

    for o in offers:
        hit = index.match(o)
        if hit:
            matched_name = hit["product"]
            if hit["brand"] and hit["brand"].lower() not in matched_name.lower():
                matched_name = f"{hit['brand']} {matched_name}"
            o["lab"] = {
                "status": "verified",
                "program": hit["program"],
                "matched_name": matched_name,
                "registry_url": hit["url"],
                "lot": hit.get("lot"),
                "checked_at": index.program_checked.get(hit["program"]) or checked_at,
            }
            o["tested"] = True
            continue

        title_claim = bool(TESTED.search(o.get("product") or ""))
        prev_lab = o.get("lab") if isinstance(o.get("lab"), dict) else None
        lab_status = prev_lab.get("status") if prev_lab else None
        # Only treat tested=True as a retailer claim when no prior lab status exists;
        # a previously-verified offer that loses its registry match must not become a false claim.
        prev_claim = (lab_status == "claim") or (lab_status is None and bool(o.get("tested")))
        if clean_legacy_html_claims and o.get("shop") in _LEGACY_HTML_SHOPS:
            has_claim = title_claim
        else:
            has_claim = title_claim or prev_claim

        if has_claim:
            prev_prog = prev_lab.get("program") if lab_status == "claim" else None
            o["lab"] = {
                "status": "claim",
                "program": detect_claim_program(o.get("product")) or prev_prog,
                "matched_name": None,
                "registry_url": None,
                "lot": None,
                "checked_at": checked_at,
            }
            o["tested"] = False
        else:
            o.pop("lab", None)
            o["tested"] = False

    return offers


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Sync anti-doping registries and optionally enrich data/latest.json.")
    ap.add_argument("--force", action="store_true", help="Refresh registries even if data/registry.json is fresh")
    ap.add_argument("--enrich-latest", action="store_true", help="Re-match and update data/latest.json in place")
    args = ap.parse_args(argv)

    snapshot = sync_registry(force=args.force)
    print(f"registry: {len(snapshot['entries'])} total entries")
    for prog, meta in snapshot["programs"].items():
        print(f"  {prog:16} {meta['status']:6} {meta['count']:5}  {meta.get('error', '')}")

    if args.enrich_latest and LATEST_PATH.exists():
        data = json.loads(LATEST_PATH.read_text())
        enrich_offers(data["offers"], snapshot, clean_legacy_html_claims=True)
        LATEST_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n")
        verified = sum(1 for o in data["offers"] if (o.get("lab") or {}).get("status") == "verified")
        claims = sum(1 for o in data["offers"] if (o.get("lab") or {}).get("status") == "claim")
        print(f"enriched {len(data['offers'])} offers: {verified} verified, {claims} claims")

    return 0


if __name__ == "__main__":
    sys.exit(main())
