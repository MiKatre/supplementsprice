from datetime import date, timedelta

import pytest

from supps.adapters import amazon, decathlon, jsonld, shopify
from supps.cache import MAX_AGE, NULL_MAX_AGE, Enrich
from supps.http import Blocked


def test_enrich_ttl_separates_positive_and_null(tmp_path):
    cache = Enrich(tmp_path / "enrich.json")
    today = date.today()
    pos_url = "https://shop.example/positive"
    null_fresh_url = "https://shop.example/null-fresh"
    null_expired_url = "https://shop.example/null-expired"
    pos_expired_url = "https://shop.example/pos-expired"

    cache.data[pos_url] = {
        "protein": 78.0,
        "tested": False,
        "checked": (today - timedelta(days=20)).isoformat(),
    }
    cache.data[null_fresh_url] = {
        "protein": None,
        "tested": False,
        "checked": (today - timedelta(days=2)).isoformat(),
    }
    cache.data[null_expired_url] = {
        "protein": None,
        "tested": False,
        "checked": (today - NULL_MAX_AGE - timedelta(days=1)).isoformat(),
    }
    cache.data[pos_expired_url] = {
        "protein": 80.0,
        "tested": False,
        "checked": (today - MAX_AGE - timedelta(days=1)).isoformat(),
    }

    assert cache.get(pos_url) is not None and cache.get(pos_url)["protein"] == 78.0
    assert cache.get(null_fresh_url) is not None and cache.get(null_fresh_url)["protein"] is None
    assert cache.get(null_expired_url) is None
    assert cache.get(pos_expired_url) is None


def test_shopify_fetch_error_not_cached(tmp_path, monkeypatch):
    cache = Enrich(tmp_path / "enrich.json")
    monkeypatch.setattr(shopify, "ENRICH", cache)

    src = {"id": "esn", "market": "EU", "base": "https://www.esn.com"}
    product = {
        "title": "ESN Designer Whey Protein 1000g",
        "handle": "designer-whey",
        "vendor": "ESN",
        "body_html": "<p>Great taste whey protein</p>",
        "options": [{"name": "Size"}],
        "variants": [{"option1": "1000 g", "title": "1000 g", "price": "34.90", "available": True}],
    }

    class FailingFetch:
        def text(self, url):
            raise RuntimeError("HTTP 502")

    offers = shopify._product(src, src["base"], product, "2026-12-20T00:00:00+00:00", FailingFetch())
    assert len(offers) == 1
    assert offers[0].protein_100g is None
    assert "https://www.esn.com/products/designer-whey" not in cache.data

    class EmptyPageFetch:
        def text(self, url):
            return "<html><body><p>Nutrition label is an image</p></body></html>"

    offers = shopify._product(src, src["base"], product, "2026-12-20T00:00:00+00:00", EmptyPageFetch())
    assert len(offers) == 1
    assert offers[0].protein_100g is None
    assert "https://www.esn.com/products/designer-whey" in cache.data
    assert cache.data["https://www.esn.com/products/designer-whey"]["protein"] is None


def test_jsonld_rendered_fallback(tmp_path, monkeypatch):
    cache = Enrich(tmp_path / "enrich.json")
    monkeypatch.setattr(jsonld, "ENRICH", cache)

    html_no_protein = """
    <script type="application/ld+json">
    {"@type": "Product", "name": "Prozis 100% Real Whey Protein 1000g",
     "offers": {"@type": "Offer", "price": "25.99", "availability": "InStock"}}
    </script>
    <div>Description without nutrition table</div>
    """
    html_with_protein = """
    <script type="application/ld+json">
    {"@type": "Product", "name": "Prozis 100% Real Whey Isolate 1000g",
     "offers": {"@type": "Offer", "price": "35.99", "availability": "InStock"}}
    </script>
    <div>Por 100 g: Proteínas 85 g</div>
    """

    class FakeBrowser:
        def __init__(self, rendered_text="", fail_with=None):
            self.goto_calls = []
            self._rendered_text = rendered_text
            self._fail_with = fail_with

        def goto(self, url, settle=1.0):
            self.goto_calls.append(url)
            if self._fail_with:
                raise self._fail_with

        def page_text(self):
            return self._rendered_text

    # 1. render: true, uncached, static HTML lacks protein -> falls back to goto + page_text
    src_render = {"id": "prozis-es", "market": "ES", "render": True}
    url1 = "https://www.prozis.com/es/es/prozis/real-whey"
    browser = FakeBrowser("Información nutricional Por 100 g Proteínas 76 g")
    offers = jsonld._product(src_render, url1, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser)
    assert len(offers) == 1
    assert offers[0].protein_100g == 76.0
    assert browser.goto_calls == [url1]
    assert cache.get(url1)["protein"] == 76.0

    # 2. Cached URL -> does NOT call goto again
    browser2 = FakeBrowser("Información nutricional Por 100 g Proteínas 99 g")
    offers2 = jsonld._product(src_render, url1, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser2)
    assert offers2[0].protein_100g == 76.0
    assert browser2.goto_calls == []

    # 3. Static HTML already has protein -> does NOT call goto
    url2 = "https://www.prozis.com/es/es/prozis/real-whey-isolate"
    browser3 = FakeBrowser("Por 100 g Proteínas 90 g")
    offers3 = jsonld._product(src_render, url2, html_with_protein, "2026-12-20T00:00:00+00:00", fetch=browser3)
    assert offers3[0].protein_100g == 85.0
    assert browser3.goto_calls == []

    # 4. render: false -> does NOT call goto
    src_static = {"id": "fitadium", "market": "FR", "render": False}
    url3 = "https://www.fitadium.com/123-whey.html"
    browser4 = FakeBrowser("Pour 100 g Protéines 80 g")
    offers4 = jsonld._product(src_static, url3, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser4)
    assert offers4[0].protein_100g is None
    assert browser4.goto_calls == []
    assert cache.get(url3)["protein"] is None

    # 5. Transient error during rendered fallback -> does NOT cache protein: null
    url4 = "https://www.prozis.com/es/es/prozis/timeout-whey"
    browser5 = FakeBrowser(fail_with=RuntimeError("timeout"))
    offers5 = jsonld._product(src_render, url4, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser5)
    assert offers5[0].protein_100g is None
    assert url4 not in cache.data

    # 6. Blocked during rendered fallback -> re-raised and not cached
    url5 = "https://www.prozis.com/es/es/prozis/blocked-whey"
    browser6 = FakeBrowser(fail_with=Blocked("HTTP 403"))
    with pytest.raises(Blocked):
        jsonld._product(src_render, url5, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser6)
    assert url5 not in cache.data


def test_decathlon_cached_budgeted_enrichment_and_blocked(tmp_path, monkeypatch):
    cache = Enrich(tmp_path / "enrich.json")
    monkeypatch.setattr(decathlon, "ENRICH", cache)

    cached_url = "https://www.decathlon.es/p/cached-whey"
    own_url = "https://www.decathlon.es/p/own-whey"
    mkt1_url = "https://www.decathlon.es/p/mkt-whey-1"
    mkt2_url = "https://www.decathlon.es/p/mkt-whey-2"
    cache.put(cached_url, protein=81.0, tested=True)

    cards = [
        # Marketplace listed before own-brand to verify own-brand priority
        {
            "brand": "Optimum",
            "title": "Optimum Gold Standard Whey 900g",
            "href": mkt1_url,
            "text": "39,99 €\nVendido y enviado por MarketShop",
        },
        {
            "brand": "Scitec",
            "title": "Scitec Whey Professional 920g",
            "href": mkt2_url,
            "text": "34,99 €\nVendido y enviado por MarketShop",
        },
        {
            "brand": "Corength",
            "title": "Corength Whey Protein 900g",
            "href": own_url,
            "text": "24,99 €",
        },
        {
            "brand": "Corength",
            "title": "Corength Whey Isolate 900g",
            "href": cached_url,
            "text": "32,99 €",
        },
    ]

    class FakeBrowser:
        def __init__(self, pages, block_on=None):
            self.pages = pages
            self.block_on = block_on
            self.visited = []
            self._current = ""

        def goto(self, url, settle=1.0):
            self._current = url
            if url == self.block_on:
                raise Blocked("HTTP 429")
            if "/p/" in url:
                self.visited.append(url)

        def eval(self, js):
            return cards if "from=" not in self._current else []

        def page_text(self):
            return self.pages.get(self._current, "")

    src = {
        "id": "decathlon-es",
        "market": "ES",
        "categories": ["https://www.decathlon.es/es/proteina-whey"],
        "enrich_budget": 2,
    }
    pages = {
        own_url: "Información nutricional Por 100 g Proteínas 74 g",
        mkt1_url: "Información nutricional Por 100 g Proteínas 79 g",
        mkt2_url: "Información nutricional Por 100 g Proteínas 73 g",
    }
    browser = FakeBrowser(pages)
    offers = decathlon.collect(src, browser, "2026-12-20T00:00:00+00:00")
    by_url = {o.url: o for o in offers}

    # Own-brand fetched first, then mkt1; budget=2 stops before mkt2; cached_url reused without goto
    assert browser.visited == [own_url, mkt1_url]
    assert by_url[own_url].protein_100g == 74.0
    assert by_url[mkt1_url].protein_100g == 79.0
    assert by_url[mkt2_url].protein_100g is None
    assert by_url[cached_url].protein_100g == 81.0
    assert by_url[cached_url].tested is True

    # Now test Blocked during enrichment: keeps all search-card offers and stops further product fetches
    cache2 = Enrich(tmp_path / "enrich2.json")
    cache2.put(cached_url, protein=81.0, tested=False)
    monkeypatch.setattr(decathlon, "ENRICH", cache2)

    browser_blocked = FakeBrowser(pages, block_on=own_url)
    offers_blocked = decathlon.collect(src, browser_blocked, "2026-12-20T00:00:00+00:00")
    by_url_blocked = {o.url: o for o in offers_blocked}
    assert len(offers_blocked) == 4
    assert browser_blocked.visited == []
    assert by_url_blocked[own_url].price == 24.99
    assert by_url_blocked[own_url].protein_100g is None
    assert by_url_blocked[mkt1_url].protein_100g is None
    assert by_url_blocked[cached_url].protein_100g == 81.0
    assert own_url not in cache2.data


def test_amazon_cached_budgeted_enrichment_and_blocked(tmp_path, monkeypatch):
    cache = Enrich(tmp_path / "enrich.json")
    monkeypatch.setattr(amazon, "ENRICH", cache)

    cached_url = "https://www.amazon.es/dp/B00CACHED1"
    u1 = "https://www.amazon.es/dp/B00WHEY001"
    u2 = "https://www.amazon.es/dp/B00WHEY002"
    u3 = "https://www.amazon.es/dp/B00WHEY003"
    cache.put(cached_url, protein=82.5, tested=False)

    cards = [
        {
            "asin": "B00CREAT01",
            "title": "Creatina Monohidrato 500 g",
            "price": "19,99 €",
            "list": "",
            "sponsored": False,
        },
        {"asin": "B00CACHED1", "title": "Whey Isolate 1 kg", "price": "39,99 €", "list": "", "sponsored": False},
        {"asin": "B00WHEY001", "title": "Optimum Whey 900 g", "price": "34,99 €", "list": "", "sponsored": False},
        {"asin": "B00WHEY002", "title": "Scitec Whey 920 g", "price": "31,99 €", "list": "", "sponsored": False},
        {"asin": "B00WHEY003", "title": "Amix Whey 1 kg", "price": "35,99 €", "list": "", "sponsored": False},
    ]

    class FakeBrowser:
        def __init__(self, pages, block_on=None):
            self.pages = pages
            self.block_on = block_on
            self.visited = []
            self._current = ""

        def goto(self, url, settle=1.0):
            self._current = url
            if url == self.block_on:
                raise Blocked("captcha")
            if "/dp/" in url:
                self.visited.append(url)

        def eval(self, js):
            return cards if "page=2" not in self._current else []

        def page_text(self):
            return self.pages.get(self._current, "")

    src = {
        "id": "amazon-es",
        "market": "ES",
        "base": "https://www.amazon.es",
        "queries": ["proteina whey"],
        "pages": 1,
        "enrich_budget": 2,
    }
    pages = {
        u1: "Información nutricional Por 100 g Proteínas 78 g",
        u2: "Información nutricional Por 100 g Proteínas 73 g",
        u3: "Información nutricional Por 100 g Proteínas 75 g",
    }
    browser = FakeBrowser(pages)
    offers = amazon.collect(src, browser, "2026-12-20T00:00:00+00:00")
    by_url = {o.url: o for o in offers}

    assert browser.visited == [u1, u2]
    assert by_url[cached_url].protein_100g == 82.5
    assert by_url[u1].protein_100g == 78.0
    assert by_url[u2].protein_100g == 73.0
    assert by_url[u3].protein_100g is None
    assert cache.get(u1)["protein"] == 78.0
    assert cache.get(u2)["protein"] == 73.0
    assert u3 not in cache.data

    # Test Blocked on first uncached product page: keeps all search-card offers intact
    cache2 = Enrich(tmp_path / "enrich2.json")
    cache2.put(cached_url, protein=82.5, tested=False)
    monkeypatch.setattr(amazon, "ENRICH", cache2)

    browser_blocked = FakeBrowser(pages, block_on=u1)
    offers_blocked = amazon.collect(src, browser_blocked, "2026-12-20T00:00:00+00:00")
    by_url_blocked = {o.url: o for o in offers_blocked}
    assert len(offers_blocked) == 5
    assert browser_blocked.visited == []
    assert by_url_blocked[cached_url].protein_100g == 82.5
    assert by_url_blocked[u1].price == 34.99
    assert by_url_blocked[u1].protein_100g is None
    assert by_url_blocked[u2].protein_100g is None
    assert u1 not in cache2.data


def test_staged_recovery_across_adapters(tmp_path, monkeypatch):
    """End-to-end staged run verifying ESN, Prozis, Bulk-FR, expired Shopify null, Decathlon, and Amazon."""
    cache_path = tmp_path / "enrich.json"
    cache = Enrich(cache_path)
    # Seed an expired protein: null entry for a previously failed/unparsed Shopify product
    esn_url = "https://www.esn.com/products/designer-whey"
    cache.data[esn_url] = {
        "protein": None,
        "net": None,
        "tested": False,
        "checked": (date.today() - NULL_MAX_AGE - timedelta(days=1)).isoformat(),
    }
    monkeypatch.setattr(shopify, "ENRICH", cache)
    monkeypatch.setattr(jsonld, "ENRICH", cache)
    monkeypatch.setattr(decathlon, "ENRICH", cache)
    monkeypatch.setattr(amazon, "ENRICH", cache)

    # 1. ESN (German Shopify) recovers from expired protein: null
    class EsnFetch:
        def text(self, url):
            return "<table><tr><th>Nährwerte</th><th>pro 100 g</th><th>pro Portion (30 g)</th></tr>" \
                   "<tr><td>Eiweiß</td><td>76,0 g</td><td>22,8 g</td></tr></table>"

    esn_offers = shopify._product(
        {"id": "esn", "market": "EU", "base": "https://www.esn.com"},
        "https://www.esn.com",
        {
            "title": "Designer Whey Protein 1000g",
            "handle": "designer-whey",
            "vendor": "ESN",
            "body_html": "",
            "options": [{"name": "Size"}],
            "variants": [{"option1": "1000 g", "title": "1000 g", "price": "34.90", "available": True}],
        },
        "2026-12-20T00:00:00+00:00",
        EsnFetch(),
    )
    assert esn_offers[0].protein_100g == 76.0
    assert esn_offers[0].to_dict()["eur_kg_protein"] == round(34.90 / 0.76, 2)

    # 2. Bulk-FR (render: true JSON-LD) recovers via rendered DOM fallback
    class BulkBrowser:
        def goto(self, url, settle=1.0):
            pass

        def page_text(self):
            return "Valeurs nutritionnelles Pour 100 g Protéines 78 g"

    bulk_url = "https://www.bulk.com/fr/products/pure-whey-protein"
    bulk_html = """<script type="application/ld+json">
    {"@type": "Product", "name": "Pure Whey Protein 1kg",
     "offers": {"@type": "Offer", "price": "24.99", "availability": "InStock"}}
    </script>"""
    bulk_offers = jsonld._product(
        {"id": "bulk-fr", "market": "FR", "render": True, "brand": "Bulk"},
        bulk_url,
        bulk_html,
        "2026-12-20T00:00:00+00:00",
        fetch=BulkBrowser(),
    )
    assert bulk_offers[0].protein_100g == 78.0

    # Save and reload cache to verify persistence
    cache.save()
    reloaded = Enrich(cache_path)
    assert reloaded.get(esn_url)["protein"] == 76.0
    assert reloaded.get(bulk_url)["protein"] == 78.0
