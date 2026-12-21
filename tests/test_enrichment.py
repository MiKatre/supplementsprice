from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from supps.adapters import amazon, decathlon, jsonld, shopify
from supps.cache import MAX_AGE, NULL_MAX_AGE, Enrich
from supps.http import Blocked


def test_enrich_ttl_separates_positive_and_null(tmp_path):
    cache = Enrich(tmp_path / "enrich.json")
    today = date.today()
    pos_url = "https://shop.example/positive"
    net_only_url = "https://shop.example/net-only"
    null_fresh_url = "https://shop.example/null-fresh"
    null_expired_url = "https://shop.example/null-expired"
    pos_expired_url = "https://shop.example/pos-expired"

    cache.data[pos_url] = {"protein": 78.0, "tested": False, "checked": (today - timedelta(days=20)).isoformat()}
    cache.data[net_only_url] = {
        "protein": None, "net": 500, "tested": False, "checked": (today - timedelta(days=20)).isoformat(),
    }
    cache.data[null_fresh_url] = {"protein": None, "tested": False, "checked": (today - timedelta(days=2)).isoformat()}
    cache.data[null_expired_url] = {
        "protein": None, "tested": False, "checked": (today - NULL_MAX_AGE - timedelta(days=1)).isoformat(),
    }
    cache.data[pos_expired_url] = {
        "protein": 80.0, "tested": False, "checked": (today - MAX_AGE - timedelta(days=1)).isoformat(),
    }

    assert cache.get(pos_url)["protein"] == 78.0
    # protein=None expires at NULL_MAX_AGE even when net is populated so whey retries within 5 days
    assert cache.get(net_only_url) is None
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
    assert cache.data["https://www.esn.com/products/designer-whey"]["protein"] is None


def test_jsonld_rendered_fallback_and_budget(tmp_path, monkeypatch):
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

    src_render = {"id": "prozis-es", "market": "ES", "render": True}
    url1 = "https://www.prozis.com/es/es/prozis/real-whey"
    browser = FakeBrowser("Información nutricional Por 100 g Proteínas 76 g")
    offers = jsonld._product(src_render, url1, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser)
    assert offers[0].protein_100g == 76.0
    assert browser.goto_calls == [url1]
    assert cache.get(url1)["protein"] == 76.0

    # Cached URL does not call goto again
    browser2 = FakeBrowser("Información nutricional Por 100 g Proteínas 99 g")
    offers2 = jsonld._product(src_render, url1, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser2)
    assert offers2[0].protein_100g == 76.0
    assert browser2.goto_calls == []

    # Static HTML with protein does not call goto
    url2 = "https://www.prozis.com/es/es/prozis/real-whey-isolate"
    browser3 = FakeBrowser("Por 100 g Proteínas 90 g")
    offers3 = jsonld._product(src_render, url2, html_with_protein, "2026-12-20T00:00:00+00:00", fetch=browser3)
    assert offers3[0].protein_100g == 85.0
    assert browser3.goto_calls == []

    # render=False does not call goto
    src_static = {"id": "fitadium", "market": "FR", "render": False}
    url3 = "https://www.fitadium.com/123-whey.html"
    browser4 = FakeBrowser("Pour 100 g Protéines 80 g")
    offers4 = jsonld._product(src_static, url3, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser4)
    assert offers4[0].protein_100g is None
    assert browser4.goto_calls == []
    assert cache.get(url3)["protein"] is None

    # Transient error during rendered fallback does not cache protein: null
    url4 = "https://www.prozis.com/es/es/prozis/timeout-whey"
    browser5 = FakeBrowser(fail_with=RuntimeError("timeout"))
    offers5 = jsonld._product(src_render, url4, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser5)
    assert offers5[0].protein_100g is None
    assert url4 not in cache.data

    # Blocked on standalone _product re-raises and does not cache
    url5 = "https://www.prozis.com/es/es/prozis/blocked-whey"
    browser6 = FakeBrowser(fail_with=Blocked("HTTP 403"))
    with pytest.raises(Blocked):
        jsonld._product(src_render, url5, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser6)
    assert url5 not in cache.data

    # Deferred render mode (used by collect) leaves unrendered whey uncached for the second pass
    url6 = "https://www.prozis.com/es/es/prozis/deferred-whey"
    browser7 = FakeBrowser("Por 100 g Proteínas 82 g")
    offers7 = jsonld._product(
        src_render, url6, html_no_protein, "2026-12-20T00:00:00+00:00", fetch=browser7, defer_render=True,
    )
    assert offers7[0].protein_100g is None and browser7.goto_calls == [] and url6 not in cache.data


def test_jsonld_collect_defers_rendered_enrichment_so_blocked_preserves_all_offers(tmp_path, monkeypatch):
    cache = Enrich(tmp_path / "enrich.json")
    monkeypatch.setattr(jsonld, "ENRICH", cache)

    u1 = "https://www.prozis.com/es/es/p/whey-1"
    u2 = "https://www.prozis.com/es/es/p/whey-2"
    u3 = "https://www.prozis.com/es/es/p/whey-3"

    def _html(name, price):
        return (
            f'<script type="application/ld+json">'
            f'{{"@type":"Product","name":"{name} 1000g",'
            f'"offers":{{"@type":"Offer","price":"{price}","availability":"InStock"}}}}'
            f"</script><div>No nutrition table in SSR</div>"
        )

    class TwoPassBrowser:
        def __init__(self, block_render_on=None):
            self.block_render_on = block_render_on
            self.events = []
            self._current = ""

        def allowed(self, url):
            return True

        def goto(self, url, settle=1.0):
            self._current = url
            self.events.append(("goto", url))
            if url == self.block_render_on:
                raise Blocked("time budget exhausted")

        def scroll(self, times=6):
            pass

        def eval(self, js):
            return [u1, u2, u3]

        def text(self, url):
            self.events.append(("text", url))
            return _html(f"Prozis Whey {url[-1]}", 25.0)

        def page_text(self):
            return "Información nutricional Por 100 g Proteínas 77 g"

    src = {
        "id": "prozis-es", "market": "ES", "render": True,
        "categories": ["https://www.prozis.com/es/es/proteinas"],
        "link_pattern": r'href="([^"]*/p/[^"?#]+)',
        "enrich_budget": 2,
    }
    br = TwoPassBrowser(block_render_on=u2)
    offers = jsonld.collect(src, br, "2026-12-20T00:00:00+00:00")
    assert len(offers) == 3
    # All fetch.text calls finished before any product goto call!
    text_indices = [i for i, (ev, _) in enumerate(br.events) if ev == "text"]
    prod_goto_indices = [i for i, (ev, u) in enumerate(br.events) if ev == "goto" and "/p/" in u]
    assert max(text_indices) < min(prod_goto_indices)
    by_url = {o.url: o for o in offers}
    assert by_url[u1].protein_100g == 77.0
    assert by_url[u2].protein_100g is None
    assert by_url[u3].protein_100g is None
    assert u2 not in cache.data


def test_decathlon_cached_budgeted_enrichment_and_blocked(tmp_path, monkeypatch):
    cache = Enrich(tmp_path / "enrich.json")
    monkeypatch.setattr(decathlon, "ENRICH", cache)

    cached_url = "https://www.decathlon.es/p/cached-whey"
    own_url = "https://www.decathlon.es/p/own-whey"
    mkt1_url = "https://www.decathlon.es/p/mkt-whey-1"
    mkt2_url = "https://www.decathlon.es/p/mkt-whey-2"
    cache.put(cached_url, protein=81.0, tested=True)

    cards = [
        {"brand": "Optimum", "title": "Optimum Gold Standard Whey 900g", "href": mkt1_url,
         "text": "39,99 €\nVendido y enviado por MarketShop"},
        {"brand": "Scitec", "title": "Scitec Whey Professional 920g", "href": mkt2_url,
         "text": "34,99 €\nVendido y enviado por MarketShop"},
        {"brand": "Corength", "title": "Corength Whey Protein 900g", "href": own_url, "text": "24,99 €"},
        {"brand": "Corength", "title": "Corength Whey Isolate 900g", "href": cached_url, "text": "32,99 €"},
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
        "id": "decathlon-es", "market": "ES",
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

    assert browser.visited == [own_url, mkt1_url]
    assert by_url[own_url].protein_100g == 74.0
    assert by_url[mkt1_url].protein_100g == 79.0
    assert by_url[mkt2_url].protein_100g is None
    assert by_url[cached_url].protein_100g == 81.0
    assert by_url[cached_url].tested is False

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
    assert by_url_blocked[cached_url].protein_100g == 81.0
    assert own_url not in cache2.data


def test_amazon_cached_budgeted_enrichment_and_sorry_wall(tmp_path, monkeypatch):
    cache = Enrich(tmp_path / "enrich.json")
    monkeypatch.setattr(amazon, "ENRICH", cache)

    cached_url = "https://www.amazon.es/dp/B00CACHED1"
    u1 = "https://www.amazon.es/dp/B00WHEY001"
    u2 = "https://www.amazon.es/dp/B00WHEY002"
    u3 = "https://www.amazon.es/dp/B00WHEY003"
    cache.put(cached_url, protein=82.5, tested=False)

    cards = [
        {"asin": "B00CREAT01", "title": "Creatina Monohidrato 500 g",
         "price": "19,99 €", "list": "", "sponsored": False},
        {"asin": "B00CACHED1", "title": "Whey Isolate 1 kg", "price": "39,99 €", "list": "", "sponsored": False},
        {"asin": "B00WHEY001", "title": "Optimum Whey 900 g", "price": "34,99 €", "list": "", "sponsored": False},
        {"asin": "B00WHEY002", "title": "Scitec Whey 920 g", "price": "31,99 €", "list": "", "sponsored": False},
        {"asin": "B00WHEY003", "title": "Amix Whey 1 kg", "price": "35,99 €", "list": "", "sponsored": False},
    ]

    class FakeBrowser:
        def __init__(self, pages, block_on=None, sorry_on=None):
            self.pages = pages
            self.block_on = block_on
            self.sorry_on = sorry_on
            self.visited = []
            self._current = ""
            self.page = SimpleNamespace(title=lambda: "Lo sentimos." if self._current == self.sorry_on else "Amazon.es")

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
        "id": "amazon-es", "market": "ES", "base": "https://www.amazon.es",
        "queries": ["proteina whey"], "pages": 1, "enrich_budget": 2,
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

    # Amazon soft bot wall ('Lo sentimos.') stops enrichment without poisoning ENRICH with protein: null
    cache2 = Enrich(tmp_path / "enrich2.json")
    cache2.put(cached_url, protein=82.5, tested=False)
    monkeypatch.setattr(amazon, "ENRICH", cache2)

    browser_sorry = FakeBrowser(pages, sorry_on=u1)
    offers_sorry = amazon.collect(src, browser_sorry, "2026-12-20T00:00:00+00:00")
    by_url_sorry = {o.url: o for o in offers_sorry}
    assert len(offers_sorry) == 5
    assert browser_sorry.visited == [u1]
    assert by_url_sorry[u1].protein_100g is None
    assert by_url_sorry[u2].protein_100g is None
    assert u1 not in cache2.data
    assert by_url_sorry[cached_url].protein_100g == 82.5


def test_staged_recovery_across_adapters(tmp_path, monkeypatch):
    cache_path = tmp_path / "enrich.json"
    cache = Enrich(cache_path)
    esn_url = "https://www.esn.com/products/designer-whey"
    cache.data[esn_url] = {
        "protein": None, "net": None, "tested": False,
        "checked": (date.today() - NULL_MAX_AGE - timedelta(days=1)).isoformat(),
    }
    monkeypatch.setattr(shopify, "ENRICH", cache)
    monkeypatch.setattr(jsonld, "ENRICH", cache)

    class EsnFetch:
        def text(self, url):
            return ("<table><tr><th>Nährwerte</th><th>pro 100 g</th><th>pro Portion (30 g)</th></tr>"
                    "<tr><td>Eiweiß</td><td>76,0 g</td><td>22,8 g</td></tr></table>")

    esn_offers = shopify._product(
        {"id": "esn", "market": "EU", "base": "https://www.esn.com"},
        "https://www.esn.com",
        {
            "title": "Designer Whey Protein 1000g", "handle": "designer-whey", "vendor": "ESN", "body_html": "",
            "options": [{"name": "Size"}],
            "variants": [{"option1": "1000 g", "title": "1000 g", "price": "34.90", "available": True}],
        },
        "2026-12-20T00:00:00+00:00",
        EsnFetch(),
    )
    assert esn_offers[0].protein_100g == 76.0
    assert esn_offers[0].to_dict()["eur_kg_protein"] == round(34.90 / 0.76, 2)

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
        bulk_url, bulk_html, "2026-12-20T00:00:00+00:00", fetch=BulkBrowser(),
    )
    assert bulk_offers[0].protein_100g == 78.0

    cache.save()
    reloaded = Enrich(cache_path)
    assert reloaded.get(esn_url)["protein"] == 76.0
    assert reloaded.get(bulk_url)["protein"] == 78.0
