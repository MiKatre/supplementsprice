"""Shops whose product pages publish schema.org Product / ProductGroup JSON-LD (Myprotein, many
PrestaShop and Magento stores). Category pages give the product links; product pages give
variants, prices, availability and the nutrition table."""

import gzip
import html as htmllib
import inspect
import io
import json
import re
from html.parser import HTMLParser
from itertools import zip_longest
from urllib.parse import unquote, urlsplit

from ..cache import ENRICH, enrich_whey_browser
from ..http import Blocked, ResponseTooLarge
from ..model import Offer, Variant, group_variants
from ..netsec import UnsafeURLError, host_matches, is_http_url, safe_http_url, safe_urljoin
from ..normalize import (
    FLAVOURLESS,
    SWEETENER_FREE,
    TESTED,
    classify,
    clean,
    is_creapure,
    is_native,
    is_sample,
    parse_grams,
    protein_per_100g,
    whey_type,
)

BROWSER_FALLBACK = True
SITEMAP_MAX_BYTES = 25 * 1024 * 1024  # Large pharmacy sitemaps (e.g. naturitas) exceed 10 MiB.
LOC_RX = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\s\]]+)\s*(?:\]\]>)?\s*</loc>", re.I)
SITEMAP_SKIP = re.compile(r"image|blog|post|categor|page-sitemap|cms|brand|marque|video", re.I)
SITEMAP_PROD = re.compile(r"product|produit|producto|article", re.I)


class _JsonLdExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self._in_ld = False
        self._buf: list[str] = []
        self.blocks: list[str] = []

    def handle_starttag(self, tag: str, attrs):
        if tag == "script":
            for k, v in attrs:
                if k.lower() == "type" and v and "application/ld+json" in v.lower():
                    self._in_ld = True
                    self._buf = []
                    return

    def handle_endtag(self, tag: str):
        if tag == "script" and self._in_ld:
            self.blocks.append("".join(self._buf))
            self._in_ld = False
            self._buf = []

    def handle_data(self, data: str):
        if self._in_ld:
            self._buf.append(data)


def _nodes(html: str):
    parser = _JsonLdExtractor()
    parser.feed(html)
    parser.close()
    for block in parser.blocks:
        block = re.sub(r"/\*\s*<!\[CDATA\[\s*\*/|/\*\s*\]\]>\s*\*/", "", block).strip()
        try:
            data = json.loads(block, strict=False)
        except json.JSONDecodeError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            n = stack.pop()
            if isinstance(n, dict):
                if "@graph" in n:
                    stack += n["@graph"]
                yield n
            elif isinstance(n, list):
                stack += n


def _types(n) -> set:
    t = n.get("@type", [])
    return set(t if isinstance(t, list) else [t])


def _offers(o) -> list[dict]:
    if not o:
        return []
    return o if isinstance(o, list) else [o]


def _price(offer: dict) -> float | None:
    for k in ("price", "lowPrice"):
        if offer.get(k) not in (None, ""):
            try:
                return float(str(offer[k]).replace(",", "."))
            except ValueError:
                pass
    spec = offer.get("priceSpecification")
    if isinstance(spec, list) and spec:
        spec = spec[0]
    if isinstance(spec, dict) and spec.get("price") is not None:
        return float(spec["price"])
    return None


def _weight(n: dict) -> float | None:
    w = n.get("weight")
    if isinstance(w, dict) and w.get("value"):
        unit = (w.get("unitText") or w.get("unitCode") or "g").lower()
        return parse_grams(f"{w['value']} {'kg' if unit in ('kg', 'kgm') else 'g' if unit in ('g', 'grm') else unit}")
    return None


def _in_stock(offer: dict) -> bool | None:
    a = str(offer.get("availability", ""))
    if not a:
        return None
    return bool(re.search(r"InStock|LimitedAvailability|OnlineOnly|PreOrder", a))


def _list_price(offer: dict) -> float | None:
    spec = offer.get("priceSpecification")
    for sp in spec if isinstance(spec, list) else [spec]:
        if isinstance(sp, dict) and "ListPrice" in str(sp.get("priceType", "")) and sp.get("price"):
            return float(sp["price"])
    return None


def _min_qty(offer: dict) -> float | None:
    """Minimum purchase quantity from schema.org eligibleQuantity (for bulk tier offers)."""
    specs = [offer]
    ps = offer.get("priceSpecification")
    if isinstance(ps, list):
        specs += [x for x in ps if isinstance(x, dict)]
    elif isinstance(ps, dict):
        specs.append(ps)
    for sp in specs:
        eq = sp.get("eligibleQuantity")
        if isinstance(eq, dict) and eq.get("minValue") not in (None, ""):
            try:
                return float(eq["minValue"])
            except (TypeError, ValueError):
                pass
    return None


def _sku_grams(offer: dict, rx: re.Pattern | None) -> float | None:
    m = rx.search(str(offer.get("sku", ""))) if rx else None
    return float(m.group(1)) if m and 100 <= float(m.group(1)) <= 10000 else None


META = re.compile(r'<meta[^>]+(?:property|itemprop|name)="([^"]+)"[^>]+content="([^"]*)"', re.I)


def _meta_variant(html: str) -> tuple[str, list[Variant]]:
    """Open Graph / microdata fallback: one price for the page's own size (PrestaShop, Magento)."""
    meta = {}
    for k, v in META.findall(html):
        meta.setdefault(k.lower(), v)
    name = meta.get("og:title") or meta.get("name") or ""
    raw = meta.get("og:price:amount") or meta.get("product:price:amount") or meta.get("price")
    if not raw:
        return name, []
    try:
        price = float(raw.replace(",", "."))
    except ValueError:
        return name, []
    avail = meta.get("availability") or meta.get("product:availability") or meta.get("og:availability") or ""
    stock = None if not avail else bool(re.search(r"instock|in stock|available|limited", avail, re.I))
    return name, [Variant(name, parse_grams(name), price, None, stock)]


def variants_from(html: str, sku_rx: re.Pattern | None = None) -> tuple[str, list[Variant]]:
    """Product name and variants from a product page's JSON-LD (Open Graph price as fallback)."""
    name, variants = "", []
    for n in _nodes(html):
        types = _types(n)
        if "ProductGroup" in types:
            name = n.get("name") or name
            for v in n.get("hasVariant", []):
                for off in _offers(v.get("offers")):
                    if (_min_qty(off) or 1) > 1:
                        continue
                    p = _price(off)
                    if p:
                        label = v.get("name", "")
                        variants.append(Variant(label, _weight(v) or parse_grams(label), p, None, _in_stock(off)))
        elif "Product" in types and not variants:
            name = name or n.get("name", "")
            label = n.get("name", "")
            for off in _offers(n.get("offers")):
                if off.get("@type") == "AggregateOffer" and off.get("offers"):
                    subs = [x for x in _offers(off["offers"]) if _price(x) and (_min_qty(x) or 1) <= 1]
                    one_price = len({_price(x) for x in subs}) == 1
                    for sub in subs:
                        sub_label = sub.get("name") or ""
                        # A sub-offer without its own size only inherits the title's size when every
                        # sub-offer costs the same (flavours of one size); otherwise sizes are unknown.
                        grams = parse_grams(sub_label) or (parse_grams(label) if one_price else None)
                        variants.append(
                            Variant(sub_label or label, grams, _price(sub), _list_price(sub), _in_stock(sub))
                        )
                    continue
                if (_min_qty(off) or 1) > 1:
                    continue
                p = _price(off)
                if p and not (off.get("@type") == "AggregateOffer" and off.get("highPrice")
                              and float(off["highPrice"]) != p):
                    grams = _sku_grams(off, sku_rx) or _weight(n) or parse_grams(off.get("name") or "", label)
                    variants.append(Variant(str(off.get("sku") or label), grams, p, _list_price(off), _in_stock(off)))
    if not variants:
        meta_name, variants = _meta_variant(html)
        name = name or meta_name
    return name, variants


def _allowed(fetch, url: str) -> bool:
    if hasattr(fetch, "allowed"):
        return fetch.allowed(url)
    robots = getattr(fetch, "robots", None)
    return robots.allowed(url) if robots is not None else True


def _gunzip_bounded(content: bytes, max_bytes: int, url: str) -> str:
    with gzip.GzipFile(fileobj=io.BytesIO(content)) as gz:
        data = gz.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ResponseTooLarge(f"decompressed sitemap exceeded limit of {max_bytes} bytes for {url}")
    return data.decode("utf-8", "ignore")


def _accepts_kw(fn, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.name == name or p.kind == inspect.Parameter.VAR_KEYWORD for p in params)


def _fetch_xml(fetch, url: str) -> str:
    getter = fetch.get if hasattr(fetch, "get") else getattr(getattr(fetch, "robots", None), "get", None)
    if callable(getter):
        try:
            resp = getter(url, max_bytes=SITEMAP_MAX_BYTES) if _accepts_kw(getter, "max_bytes") else getter(url)
            resp.raise_for_status()
            content = getattr(resp, "content", None)
            if isinstance(content, (bytes, bytearray)) and content[:2] == b"\x1f\x8b":
                return _gunzip_bounded(bytes(content), SITEMAP_MAX_BYTES, url)
            return resp.text
        except ResponseTooLarge:
            raise
        except Blocked as e:
            if hasattr(fetch, "get") or "robots" in str(e) or "budget" in str(e):
                raise
        except Exception:  # noqa: BLE001 - fall back to browser fetch if HTTP sitemap fails
            if hasattr(fetch, "get"):
                raise
    return fetch.text(url)


def _discover_sitemaps(src: dict, fetch) -> list[str]:
    cfg = src.get("sitemap")
    if isinstance(cfg, str):
        return [cfg]
    if isinstance(cfg, list):
        return list(cfg)
    base = (src.get("base") or src["url"]).rstrip("/")
    robots_owner = fetch.robots if hasattr(fetch, "robots") and hasattr(fetch.robots, "robots") else fetch
    if hasattr(robots_owner, "sitemaps") and callable(robots_owner.sitemaps):
        found = list(robots_owner.sitemaps(base + "/") or [])
        if found:
            return found
    if hasattr(robots_owner, "robots") and callable(robots_owner.robots):
        rp = robots_owner.robots(base + "/")
        if rp is not None:
            found = list(getattr(rp, "sitemaps", []) or [])
            if found:
                return found
    return [base + "/sitemap.xml"]


def _sitemap_urls(src: dict, fetch) -> tuple[list[str], Exception | None]:
    base = (src.get("base") or src["url"]).rstrip("/")
    cfg_sm = src.get("sitemap")
    extra_hosts = [cfg_sm] if isinstance(cfg_sm, str) else list(cfg_sm) if isinstance(cfg_sm, list) else []
    allowed_hosts = [base, *extra_hosts]
    include = re.compile(src["include"]) if src.get("include") else None
    sub_filter = re.compile(src["sitemap_filter"]) if src.get("sitemap_filter") else None
    queue = [
        sm for sm in dict.fromkeys(_discover_sitemaps(src, fetch))
        if is_http_url(sm) and host_matches(sm, allowed_hosts)
    ]
    seen: set[str] = set()
    by_kind: dict[str, list[str]] = {"creatine": [], "whey": [], "other": []}
    last_err: Exception | None = None
    max_sitemaps = src.get("max_sitemaps", 40)

    while queue and len(seen) < max_sitemaps:
        sm = queue.pop(0)
        if sm in seen:
            continue
        seen.add(sm)
        if not is_http_url(sm) or not host_matches(sm, allowed_hosts):
            continue
        if not _allowed(fetch, sm):
            continue
        try:
            xml = _fetch_xml(fetch, sm)
        except Exception as e:  # noqa: BLE001 - a missing sitemap shouldn't drop the rest
            if isinstance(e, (Blocked, UnsafeURLError)):
                raise
            last_err = e
            print(f"  {src['id']}: sitemap unavailable {sm}: {e}"[:160])
            continue
        locs = [htmllib.unescape(u) for u in LOC_RX.findall(xml or "")]
        if "<sitemapindex" in (xml or ""):
            locs.sort(key=lambda u: 0 if SITEMAP_PROD.search(u) else 1)
            for u in locs:
                if SITEMAP_SKIP.search(u):
                    continue
                if sub_filter and not sub_filter.search(u):
                    continue
                if not is_http_url(u) or not host_matches(u, allowed_hosts):
                    continue
                queue.append(u)
        else:
            for u in locs:
                if include and not include.search(u):
                    continue
                if not is_http_url(u) or not host_matches(u, allowed_hosts):
                    continue
                slug = re.sub(r"[-_/.]+", " ", unquote(urlsplit(u).path))
                kind = classify(slug)
                if not kind and not src.get("open_all"):
                    continue
                by_kind[kind or "other"].append(u)
    # Interleave creatine and whey URLs so max_products slicing never starves either category.
    interleaved = [u for pair in zip_longest(by_kind["creatine"], by_kind["whey"]) for u in pair if u]
    interleaved.extend(by_kind["other"])
    return list(dict.fromkeys(interleaved)), last_err


def collect(src: dict, fetch, now: str) -> list[Offer]:
    link_rx = re.compile(src.get("link_pattern", r'href="([^"]*/p/[^"?#]+)'))
    links: dict[str, bool] = {}
    explicit_urls: set[str] = set()
    last_err: Exception | None = None
    for url in src.get("urls", []):
        clean_url = safe_http_url(url.split("#")[0]) if isinstance(url, str) else None
        if not clean_url:
            continue
        links[clean_url] = links.get(clean_url, False)
        explicit_urls.add(clean_url)
    if src.get("sitemap"):
        sm_urls, sm_err = _sitemap_urls(src, fetch)
        if sm_err is not None:
            last_err = sm_err
        for url in sm_urls:
            clean_url = url.split("#")[0]
            links[clean_url] = links.get(clean_url, False)
    for cat in src.get("categories", []):
        try:
            if src.get("render") and hasattr(fetch, "goto"):
                fetch.goto(cat, settle=2.0)
                fetch.scroll(src.get("scrolls", 6))
                rendered = fetch.eval("() => [...document.querySelectorAll('a[href]')].map(a => a.href)")
                bare = ['href="' + h.split("?")[0].split("#")[0] + '"' for h in rendered]
                hrefs = [m.group(1) for h in bare if (m := link_rx.search(h))]
            else:
                hrefs = []
                for page in range(1, src.get("pages", 1) + 1):
                    sep = "&" if "?" in cat else "?"
                    url = cat if page == 1 else f"{cat}{sep}{src.get('page_param', 'page')}={page}"
                    if page > 1 and not _allowed(fetch, url):
                        break
                    found = link_rx.findall(fetch.text(url))
                    if page > 1 and not set(found) - set(hrefs):
                        break
                    hrefs += found
        except Exception as e:  # noqa: BLE001 - a moved category shouldn't drop the others
            if isinstance(e, (Blocked, UnsafeURLError)):
                raise
            last_err = e
            print(f"  {src['id']}: category unavailable {cat}: {e}"[:160])
            continue
        tested_cat = bool(re.search(r"informed", cat))
        allowed_hosts = [h for h in (src.get("base"), src.get("url"), cat) if h]
        for href in hrefs:
            joined = safe_urljoin(cat, href)
            if not joined:
                continue
            url = joined.split("#")[0]
            if not is_http_url(url) or not host_matches(url, allowed_hosts):
                continue
            links[url] = links.get(url, False) or tested_cat
    offers = []
    for url, tested_cat in list(links.items())[: src.get("max_products", 120)]:
        slug = re.sub(r"[-_/.]+", " ", unquote(urlsplit(url).path))
        if url not in explicit_urls and not classify(slug) and not src.get("open_all"):
            continue
        if not _allowed(fetch, url):
            continue
        try:
            html = fetch.text(url)
        except Exception as e:  # noqa: BLE001 - one broken page shouldn't drop the shop
            if isinstance(e, (Blocked, UnsafeURLError)):
                raise
            last_err = e
            continue
        offers += _product(src, url, html, now, tested_cat, fetch, defer_render=True)
    if not offers and last_err is not None:
        raise RuntimeError(f"{type(last_err).__name__}: {last_err}") from last_err
    # Second pass: rendered DOM protein fallback for uncached whey offers without risking collected prices.
    if src.get("render") and hasattr(fetch, "goto"):
        need_render = [o for o in offers if o.kind == "whey" and o.protein_100g is None]
        if need_render:
            enrich_whey_browser(need_render, fetch, src.get("enrich_budget", 20), settle=1.5, cache=ENRICH)
    return offers


def _brand(html: str) -> str | None:
    for n in _nodes(html):
        if _types(n) & {"Product", "ProductGroup"}:
            b = n.get("brand")
            b = b.get("name") if isinstance(b, dict) else b
            if isinstance(b, str) and b.strip():
                return clean(b).strip()
    return None


def _description(html: str) -> str:
    """Product description from JSON-LD or meta tags, excluding site navigation and footer HTML."""
    for n in _nodes(html):
        if _types(n) & {"Product", "ProductGroup"}:
            desc = n.get("description")
            if isinstance(desc, str) and desc.strip():
                return clean(desc)
    meta = {}
    for k, v in META.findall(html):
        meta.setdefault(k.lower(), v)
    return clean(meta.get("og:description") or meta.get("description") or "")


def _product(src, url, html, now, tested_cat=False, fetch=None, defer_render: bool = False) -> list[Offer]:
    name, variants = variants_from(html, re.compile(src["sku_grams"]) if src.get("sku_grams") else None)
    name = re.split(r"\s+[|→]\s+|\s+-\s+(?:Nutritienda|Fitadium|Prozis)\b", name)[0]
    brand = src.get("brand") or _brand(html)
    name = clean(name)
    kind = classify(name)
    if not kind:
        return []
    variants = [v for v in variants if not is_sample(v.label.replace(name, ""))]
    grouped = group_variants(variants)
    if not grouped:
        return []
    text = clean(html)
    description = _description(html)
    protein = None
    tested_claim = tested_cat or bool(TESTED.search(f"{name} {description}"))
    if kind == "whey":
        facts = ENRICH.get(url)
        if facts is None:
            protein = protein_per_100g(text)
            if protein is None and src.get("render"):
                if not defer_render and fetch is not None and hasattr(fetch, "goto"):
                    try:
                        fetch.goto(url, settle=1.5)
                        rendered_text = fetch.page_text()
                    except Blocked:
                        raise
                    except Exception:  # noqa: BLE001 - rendered fallback is best effort
                        rendered_text = None
                    if rendered_text is not None:
                        protein = protein_per_100g(rendered_text)
                        facts = ENRICH.put(url, protein=protein)
            else:
                facts = ENRICH.put(url, protein=protein)
        if facts is not None:
            protein = facts.get("protein")
    out = []
    for grams, s in grouped.items():
        out.append(
            Offer(
                shop=src["id"],
                market=src["market"],
                kind=kind,
                product=name,
                url=url,
                grams=grams,
                price=s["price"],
                list_price=s["list_price"],
                available=s["available"],
                flavours=s["flavours"],
                brand=brand,
                creapure=is_creapure(name),
                whey_type=whey_type(name) if kind == "whey" else None,
                native=kind == "whey" and is_native(name),
                protein_100g=protein,
                unflavoured=any(FLAVOURLESS.search(lbl) for lbl in s["labels"]),
                sweetener_free=bool(SWEETENER_FREE.search(name)),
                tested=tested_claim,
                method="page",
                captured_at=now,
            )
        )
    return out
