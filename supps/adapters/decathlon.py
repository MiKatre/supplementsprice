"""Decathlon (ES/FR): search result cards carry title, price, crossed-out price and marketplace seller.
Whey product pages are enriched incrementally via ENRICH (own-brand first, then marketplace)."""

import re

from ..cache import ENRICH, enrich_whey_browser
from ..model import Offer
from ..netsec import host_matches, is_http_url
from ..normalize import (
    FLAVOURLESS,
    SWEETENER_FREE,
    TESTED,
    classify,
    is_creapure,
    is_native,
    parse_grams,
    safe_http_url,
    whey_type,
)

CARDS_JS = r"""() => [...document.querySelectorAll('article.product-card')].map(c => ({
  brand: (c.querySelector('img') || {}).alt || '',
  title: (c.querySelector('h2') || {}).innerText || '',
  href: (c.querySelector('h2 a') || {}).href || '',
  text: c.innerText,
}))"""

PRICE = re.compile(r"(\d{1,4}(?:[.\s]\d{3})*,\d{2})\s*€(?!\s*/)")
LIST = re.compile(
    r"(?:PVPR|Prix conseillé|Precio anterior|Prix de référence|Ancien prix)\D{0,20}(\d{1,4},\d{2})\s*€", re.I
)
SELLER = re.compile(r"(?:Vendido y enviado por|Vendu et expédié par)\s+([^\n]+)", re.I)


def _eur(s: str) -> float:
    return float(s.replace(".", "").replace(" ", "").replace(",", "."))


def collect(src: dict, browser, now: str) -> list[Offer]:
    allowed_hosts = [h for h in (src.get("base"), src.get("url"), *src["categories"]) if h]
    seen, offers = set(), []
    for cat in src["categories"]:
        for start in range(0, src.get("max_results", 160), 40):
            browser.goto(cat if start == 0 else f"{cat}?from={start}&size=40", settle=1.5)
            cards = browser.eval(CARDS_JS)
            if not cards:
                break
            for c in cards:
                href = (c.get("href") or "").split("#")[0].split("?")[0]
                if not is_http_url(href) or not host_matches(href, allowed_hosts):
                    continue
                if href in seen:
                    continue
                seen.add(href)
                o = _card(src, c, now)
                if o:
                    offers.append(o)
            if len(cards) < 40:
                break
    # Cached protein enrichment for all whey offers, prioritizing own-brand before marketplace.
    whey = sorted((o for o in offers if o.kind == "whey"), key=lambda o: bool(o.seller))
    enrich_whey_browser(whey, browser, src.get("enrich_budget", src.get("protein_pages", 30)), cache=ENRICH)
    return offers


def _card(src, c, now) -> Offer | None:
    url = safe_http_url((c.get("href") or "").split("#")[0].split("?")[0])
    if not url:
        return None
    allowed_hosts = [h for h in (src.get("base"), src.get("url"), *(src.get("categories") or ())) if h]
    if allowed_hosts and not host_matches(url, allowed_hosts):
        return None
    title = " ".join(c["title"].split())
    brand = c["brand"].replace(" picture", "").strip()
    name = title[len(brand):].strip(" -") if brand and title.upper().startswith(brand.upper()) else title
    kind = classify(title)
    if not kind:
        return None
    grams = parse_grams(title)
    text = c["text"]
    prices = PRICE.findall(text.split("€/kg")[0] if "€/kg" in text else text)
    if not grams or not prices:
        return None
    price = _eur(prices[0])
    lst = LIST.search(text)
    seller = SELLER.search(text)
    return Offer(
        shop=src["id"],
        market=src["market"],
        kind=kind,
        product=name or title,
        url=url,
        grams=grams,
        price=price,
        list_price=_eur(lst.group(1)) if lst and _eur(lst.group(1)) > price else None,
        available=True,
        brand=brand.title() if brand else None,
        seller=seller.group(1).strip() if seller else None,
        creapure=is_creapure(title),
        whey_type=whey_type(title) if kind == "whey" else None,
        native=kind == "whey" and is_native(title),
        unflavoured=bool(FLAVOURLESS.search(title)),
        sweetener_free=bool(SWEETENER_FREE.search(title)),
        tested=bool(TESTED.search(f"{title} {text}")),
        method="browser",
        captured_at=now,
    )
