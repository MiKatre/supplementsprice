import gzip
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from supps.adapters import jsonld
from supps.http import Blocked

PRODUCT_HTML = """<!doctype html>
<html><head>
<script type="application/ld+json">
{
  "@type": "Product",
  "name": "Creatine Monohydrate Creapure 500 g",
  "brand": {"name": "Nutripure"},
  "offers": {"@type": "Offer", "price": "19.90", "availability": "https://schema.org/InStock"}
}
</script>
</head><body><p>100% Creapure powder 500 g</p></body></html>
"""


class FakeFetch:
    def __init__(self, responses, disallowed=None, sitemaps=None, blocked_urls=None):
        self.responses = responses
        self.disallowed = set(disallowed or [])
        self._sitemaps = list(sitemaps or [])
        self.blocked_urls = set(blocked_urls or [])
        self.seen = []

    def allowed(self, url: str) -> bool:
        return url not in self.disallowed

    def robots(self, url: str):
        return SimpleNamespace(sitemaps=self._sitemaps) if self._sitemaps else None

    def get(self, url: str):
        self.seen.append(url)
        if url in self.blocked_urls:
            raise Blocked(f"HTTP 429 for {url}")
        val = self.responses[url]
        if isinstance(val, bytes):
            return SimpleNamespace(content=val, text="", raise_for_status=lambda: None)
        return SimpleNamespace(content=val.encode("utf-8"), text=val, raise_for_status=lambda: None)

    def text(self, url: str) -> str:
        return self.get(url).text


def test_jsonld_collect_supports_explicit_urls_and_respects_robots():
    u1 = "https://www.nutripure.fr/fr/musculation/12-produit.html"
    u2 = "https://www.nutripure.fr/fr/musculation/blocked-by-robots.html"
    fetch = FakeFetch({u1: PRODUCT_HTML, u2: PRODUCT_HTML}, disallowed={u2})
    src = {
        "id": "nutripure",
        "market": "FR",
        "url": "https://www.nutripure.fr",
        "urls": [u1, u2],
    }

    offers = jsonld.collect(src, fetch, "2026-12-20T00:00:00+00:00")
    assert len(offers) == 1
    assert offers[0].shop == "nutripure"
    assert offers[0].kind == "creatine"
    assert offers[0].grams == 500
    assert offers[0].price == 19.90
    assert fetch.seen == [u1]


def test_jsonld_collect_discovers_urls_from_sitemapindex_and_gzip():
    idx_url = "https://shop.example/sitemap-index.xml"
    prod_sm = "https://shop.example/sitemap-products.xml.gz"
    blog_sm = "https://shop.example/sitemap-blog.xml"
    p_match = "https://shop.example/es/creatina-monohidrato-500g"
    p_other_locale = "https://shop.example/it/creatina-monohidrato-500g"
    p_non_supp = "https://shop.example/es/shaker-botella"

    idx_xml = f"""<sitemapindex>
      <sitemap><loc>{blog_sm}</loc></sitemap>
      <sitemap><loc>{prod_sm}</loc></sitemap>
    </sitemapindex>"""
    prod_xml = f"""<urlset>
      <url><loc>{p_match}</loc></url>
      <url><loc>{p_other_locale}</loc></url>
      <url><loc>{p_non_supp}</loc></url>
    </urlset>"""

    fetch = FakeFetch(
        {
            idx_url: idx_xml,
            prod_sm: gzip.compress(prod_xml.encode("utf-8")),
            p_match: PRODUCT_HTML,
        },
        sitemaps=[idx_url],
    )
    src = {
        "id": "shop-es",
        "market": "ES",
        "base": "https://shop.example",
        "url": "https://shop.example/es/",
        "sitemap": True,
        "include": "/es/",
    }

    offers = jsonld.collect(src, fetch, "2026-12-20T00:00:00+00:00")
    assert len(offers) == 1
    assert offers[0].url == p_match
    assert blog_sm not in fetch.seen
    assert p_other_locale not in fetch.seen
    assert p_non_supp not in fetch.seen


def test_jsonld_collect_propagates_blocked_from_sitemap():
    sm_url = "https://shop.example/sitemap.xml"
    fetch = FakeFetch({}, blocked_urls={sm_url})
    src = {
        "id": "shop-es",
        "market": "ES",
        "url": "https://shop.example",
        "sitemap": sm_url,
    }
    with pytest.raises(Blocked):
        jsonld.collect(src, fetch, "2026-12-20T00:00:00+00:00")


def test_sources_json_includes_onboarded_retailers():
    root = Path(__file__).resolve().parent.parent
    sources = json.loads((root / "sources.json").read_text())["sources"]
    by_id = {s["id"]: s for s in sources}

    assert by_id["nutripure"]["browser"] is True
    assert by_id["nutripure"]["adapter"] == "jsonld"
    assert len(by_id["nutripure"]["urls"]) >= 2

    for sid in ("belevels", "planetahuerto"):
        assert by_id[sid]["adapter"] == "shopify"
        assert by_id[sid]["market"] == "ES"

    for sid, market in (
        ("bulevip", "ES"),
        ("atida-es", "ES"),
        ("atida-fr", "FR"),
        ("promofarma", "ES"),
        ("naturitas", "ES"),
        ("docmorris-fr", "FR"),
    ):
        assert by_id[sid]["adapter"] == "jsonld"
        assert by_id[sid]["market"] == market
        assert by_id[sid]["sitemap"]
