import gzip
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from protego import Protego

from supps.adapters import jsonld
from supps.http import Blocked, Fetcher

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


def test_jsonld_collect_discovers_urls_from_sitemapindex_gzip_and_filters():
    idx_url = "https://shop.example/sitemap-index.xml"
    prod_sm = "https://shop.example/sitemap-products-sport.xml.gz"
    cosmetic_sm = "https://shop.example/sitemap-products-beauty.xml"
    blog_sm = "https://shop.example/sitemap-blog.xml"
    p_match = "https://shop.example/es/creatina-monohidrato-500g"
    p_other_locale = "https://shop.example/it/creatina-monohidrato-500g"
    p_other_host = "https://evil-shop.example/es/creatina-monohidrato-500g"
    p_non_supp = "https://shop.example/es/shaker-botella"

    idx_xml = f"""<sitemapindex>
      <sitemap><loc>{blog_sm}</loc></sitemap>
      <sitemap><loc>{cosmetic_sm}</loc></sitemap>
      <sitemap><loc>{prod_sm}</loc></sitemap>
    </sitemapindex>"""
    prod_xml = f"""<urlset>
      <url><loc>{p_match}</loc></url>
      <url><loc>{p_other_locale}</loc></url>
      <url><loc>{p_other_host}</loc></url>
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
        "sitemap_filter": "sport",
        "include": "/es/",
    }

    offers = jsonld.collect(src, fetch, "2026-12-20T00:00:00+00:00")
    assert len(offers) == 1
    assert offers[0].url == p_match
    assert blog_sm not in fetch.seen
    assert cosmetic_sm not in fetch.seen
    assert p_other_locale not in fetch.seen
    assert p_other_host not in fetch.seen
    assert p_non_supp not in fetch.seen


def test_jsonld_collect_propagates_blocked_and_errors_from_sitemap():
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

    # Non-blocked sitemap error with 0 offers raises RuntimeError instead of silently returning []
    fetch_err = FakeFetch({})
    with pytest.raises(RuntimeError, match="KeyError"):
        jsonld.collect(src, fetch_err, "2026-12-20T00:00:00+00:00")


def test_fetcher_sitemaps_caches_protego_iterator():
    f = Fetcher()
    try:
        f._robots["https://shop.example"] = Protego.parse(
            "User-agent: *\nSitemap: https://shop.example/sm-index.xml\n"
        )
        assert f.sitemaps("https://shop.example/") == ["https://shop.example/sm-index.xml"]
        # Second call must not return [] from an exhausted Protego list_iterator.
        assert f.sitemaps("https://shop.example/es/") == ["https://shop.example/sm-index.xml"]
    finally:
        f.close()


def test_variants_from_aggregate_offer_keeps_single_unit_volume_tier():
    html = """<!doctype html><html><head><script type="application/ld+json">
    {
      "@type": "Product",
      "name": "226ERS Whey Protein Chocolate 1000 gr",
      "offers": {
        "@type": "AggregateOffer",
        "lowPrice": 43.69,
        "highPrice": 45.99,
        "offers": [
          {
            "@type": "Offer",
            "price": 45.99,
            "availability": "https://schema.org/InStock",
            "priceSpecification": {
              "@type": "UnitPriceSpecification",
              "price": 45.99,
              "eligibleQuantity": {"@type": "QuantitativeValue", "minValue": 1, "maxValue": 2}
            }
          },
          {
            "@type": "Offer",
            "price": 44.61,
            "availability": "https://schema.org/InStock",
            "priceSpecification": {
              "@type": "UnitPriceSpecification",
              "price": 44.61,
              "eligibleQuantity": {"@type": "QuantitativeValue", "minValue": 3, "maxValue": 3}
            }
          }
        ]
      }
    }
    </script></head><body></body></html>"""
    name, variants = jsonld.variants_from(html)
    assert name == "226ERS Whey Protein Chocolate 1000 gr"
    assert len(variants) == 1
    assert variants[0].grams == 1000.0
    assert variants[0].price == 45.99
    assert variants[0].available is True

    # Direct Product.offers list with bulk tier + malformed non-dict priceSpecification must not crash or leak bulk tier
    direct_html = """<!doctype html><html><head><script type="application/ld+json">
    {
      "@type": "Product",
      "name": "Creatine 500 g",
      "offers": [
        {"@type": "Offer", "price": 20.00, "priceSpecification": [null, "bad"]},
        {"@type": "Offer", "price": 16.00, "eligibleQuantity": {"minValue": 4}}
      ]
    }
    </script></head><body></body></html>"""
    _, dvars = jsonld.variants_from(direct_html)
    assert len(dvars) == 1
    assert dvars[0].price == 20.0


def test_sitemap_handles_cdata_percent_encoding_interleaving_and_browser_gzip():
    sm_url = "https://shop.example/sitemap.xml.gz"
    c1 = "https://shop.example/es/cr%C3%A9atine-monohydrate-500g"
    c2 = "https://shop.example/es/creatina-creapure-500g"
    w1 = "https://shop.example/es/whey-isolate-1kg"
    xml = f"""<urlset>
      <url><loc><![CDATA[{c1}]]></loc></url>
      <url><loc>{c2}</loc></url>
      <url><loc><![CDATA[{w1}]]></loc></url>
    </urlset>"""

    # Simulate a Browser object (no .get, delegates XML HTTP fetch via .robots.get)
    http_fetch = FakeFetch({sm_url: gzip.compress(xml.encode("utf-8"))})
    browser_like = SimpleNamespace(
        robots=http_fetch,
        text=lambda u: (_ for _ in ()).throw(AssertionError(f"should not use browser.text for {u}")),
    )
    src = {"id": "shop-es", "market": "ES", "url": "https://shop.example", "sitemap": sm_url}
    urls, err = jsonld._sitemap_urls(src, browser_like)
    assert err is None
    # Interleaved: c1, w1, c2 so max_products=2 gets both creatine and whey
    assert urls == [c1, w1, c2]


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

    # Large pharmacy/multi-category sitemaps must filter to nutrition/product sub-sitemaps.
    for sid in ("promofarma", "docmorris-fr", "naturitas"):
        assert by_id[sid].get("sitemap_filter")


def test_variants_from_handles_charset_type_cdata_and_ignores_non_jsonld_scripts():
    html = """<!doctype html><html><head>
    <script type="text/javascript">window.foo = '<script type="application/ld+json">{}</script>';</script>
    <script type="application/ld+json; charset=utf-8">
    /* <![CDATA[ */
    {
      "@type": "Product",
      "name": "Creatine Monohydrate 500 g",
      "offers": {"@type": "Offer", "price": "18.50", "availability": "https://schema.org/InStock"}
    }
    /* ]]> */
    </script>
    </head><body></body></html>"""
    name, variants = jsonld.variants_from(html)
    assert name == "Creatine Monohydrate 500 g"
    assert len(variants) == 1
    assert variants[0].grams == 500.0
    assert variants[0].price == 18.50


def test_variants_from_linear_time_on_unclosed_jsonld_script_tags():
    import time

    t0 = time.perf_counter()
    name, variants = jsonld.variants_from('<script type="application/ld+json">' * 5000)
    elapsed = time.perf_counter() - t0
    assert name == ""
    assert variants == []
    assert elapsed < 0.25, f"variants_from() took too long on unclosed tags: {elapsed:.3f}s"


def test_gunzip_bounded_rejects_gzip_bomb():
    from supps.http import ResponseTooLarge

    bomb = gzip.compress(b"x" * 2048)
    with pytest.raises(ResponseTooLarge, match="decompressed sitemap"):
        jsonld._gunzip_bounded(bomb, 512, "https://shop.example/sitemap.xml.gz")


def test_fetch_xml_propagates_response_too_large_and_robots_blocked_under_browser():
    from supps.http import ResponseTooLarge

    def _too_big(url, max_bytes=None):
        raise ResponseTooLarge(f"too big {url}")

    def _robots_block(url, max_bytes=None):
        raise Blocked("robots.txt crawl-delay 600s exceeds max")

    browser_big = SimpleNamespace(
        robots=SimpleNamespace(get=_too_big),
        text=lambda u: (_ for _ in ()).throw(AssertionError("must not bypass ResponseTooLarge via browser")),
    )
    with pytest.raises(ResponseTooLarge):
        jsonld._fetch_xml(browser_big, "https://shop.example/sitemap.xml")

    browser_robots = SimpleNamespace(
        robots=SimpleNamespace(get=_robots_block),
        text=lambda u: (_ for _ in ()).throw(AssertionError("must not bypass robots Blocked via browser")),
    )
    with pytest.raises(Blocked, match="robots"):
        jsonld._fetch_xml(browser_robots, "https://shop.example/sitemap.xml")
