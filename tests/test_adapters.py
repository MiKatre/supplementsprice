import tracemalloc

import pytest

from supps.adapters import decathlon, jsonld, shopify, woo
from supps.normalize import safe_http_url

NOW = "2026-12-17T04:00:00+00:00"


@pytest.mark.parametrize(
    "prices, expected",
    [
        ({"price": "1999", "currency_minor_unit": 0}, 1999.0),
        ({"price": "1999", "currency_minor_unit": 2}, 19.99),
        ({"price": "1999", "currency_minor_unit": 3}, 1.999),
        ({"price": "1999", "currency_minor_unit": "2"}, 19.99),
        ({"price": "1999"}, 19.99),
        ({"price": "1999", "currency_minor_unit": -5}, None),
        ({"price": "1999", "currency_minor_unit": 7}, None),
        ({"price": "1999", "currency_minor_unit": 500_000}, None),
        ({"price": "1999", "currency_minor_unit": None}, None),
        ({"price": "1999", "currency_minor_unit": True}, None),
        ({"price": "1999", "currency_minor_unit": False}, None),
        ({"price": "1999", "currency_minor_unit": 2.5}, None),
        ({"price": "1999", "currency_minor_unit": "bad"}, None),
        ({"price": 19.99, "currency_minor_unit": 2}, None),
        ({"price": "0", "currency_minor_unit": 2}, None),
        ({"price": "-1999", "currency_minor_unit": 2}, None),
        ({"price": "9" * 400, "currency_minor_unit": 2}, None),
        ({"price": "", "currency_minor_unit": 500_000}, None),
        (None, None),
    ],
)
def test_woo_price_bounds_currency_minor_unit(prices, expected):
    assert woo._price(prices, "price") == expected


def test_woo_collect_large_currency_minor_unit_does_not_allocate_bigint():
    src = {"id": "woo-es", "market": "ES", "base": "https://woo.example", "brand": "WooBrand"}

    class FakeFetch:
        def json(self, url):
            return [
                {
                    "id": 100,
                    "name": "Creatina Monohidrato 500 g",
                    "permalink": "https://woo.example/product/creatina-500g",
                    "type": "simple",
                    "categories": [{"name": "Creatina"}],
                    "description": "",
                    "short_description": "",
                    "prices": {"price": "1999", "currency_minor_unit": 500_000, "currency_code": "EUR"},
                    "is_in_stock": True,
                }
            ]

    tracemalloc.start()
    try:
        offers = woo.collect(src, FakeFetch(), NOW)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert offers == []
    assert peak < 200_000


def test_shopify_product_parses_creatine_and_skips_samples():
    src = {"id": "shop-es", "market": "ES", "base": "https://shop.example", "pages": False}
    product = {
        "title": "Creatina Monohidrato Creapure 500 g",
        "handle": "creatina-creapure",
        "vendor": "BrandX",
        "product_type": "Creatina",
        "tags": ["creatine"],
        "body_html": "<p>100% Creapure sin edulcorantes</p>",
        "options": [{"name": "Formato"}, {"name": "Sabor"}],
        "variants": [
            {"title": "500 g / Neutro", "option1": "500 g", "option2": "Neutro", "price": "19.90", "available": True},
            {
                "title": "Sobre de 5 g / Neutro",
                "option1": "Sobre de 5 g",
                "option2": "Neutro",
                "price": "1.00",
                "available": True,
            },
        ],
    }

    offers = shopify._product(src, src["base"], product, NOW, fetch=None)
    assert len(offers) == 1
    row = offers[0].to_dict()
    assert row["shop"] == "shop-es"
    assert row["market"] == "ES"
    assert row["kind"] == "creatine"
    assert row["grams"] == 500
    assert row["price"] == 19.9
    assert row["eur_kg"] == 39.8
    assert row["creapure"] is True
    assert row["unflavoured"] is True
    assert row["url"] == "https://shop.example/products/creatina-creapure"


def test_woo_product_parses_variable_whey_variations():
    src = {"id": "woo-fr", "market": "FR", "base": "https://woo.example", "brand": "WooBrand"}
    api = "https://woo.example/wp-json/wc/store/v1/products"

    class FakeFetch:
        def json(self, url):
            if url.endswith("/101"):
                return {
                    "prices": {"price": "3490", "regular_price": "3990", "currency_minor_unit": 2},
                    "is_in_stock": True,
                }
            if url.endswith("/102"):
                return {
                    "prices": {"price": "3290", "regular_price": "", "currency_minor_unit": 2},
                    "is_in_stock": False,
                }
            raise AssertionError(f"unexpected url {url}")

    product = {
        "id": 100,
        "name": "Whey Native Isolate",
        "permalink": "https://woo.example/product/whey-native-isolate",
        "type": "variable",
        "categories": [{"name": "Protéines"}],
        "description": "Valeurs nutritionnelles pour 100 g : Protéines 84 g",
        "short_description": "",
        "variations": [
            {"id": 101, "attributes": [{"value": "1 kg"}, {"value": "Neutre"}]},
            {"id": 102, "attributes": [{"value": "1 kg"}, {"value": "Chocolat"}]},
        ],
    }

    offers = woo._product(src, api, FakeFetch(), product, NOW)
    assert len(offers) == 1
    row = offers[0].to_dict()
    assert row["shop"] == "woo-fr"
    assert row["market"] == "FR"
    assert row["kind"] == "whey"
    assert row["whey_type"] == "isolate"
    assert row["native"] is True
    assert row["protein_100g"] == 84.0
    assert row["price"] == 34.9
    assert row["list_price"] == 39.9
    assert row["available"] is True
    assert row["flavours"] == 2
    assert row["eur_kg"] == 34.9
    assert row["eur_kg_protein"] == round(34.9 / 0.84, 2)


def test_jsonld_product_parses_product_group(monkeypatch):
    class MemoryEnrich:
        def __init__(self):
            self.store = {}

        def get(self, url):
            return self.store.get(url)

        def put(self, url, **kw):
            self.store[url] = kw
            return kw

    monkeypatch.setattr(jsonld, "ENRICH", MemoryEnrich())
    src = {"id": "ld-es", "market": "ES"}
    html = """
    <html><body>
      <script type="application/ld+json">
      {
        "@type": "ProductGroup",
        "name": "Impact Whey Isolate",
        "brand": {"name": "Myprotein"},
        "hasVariant": [
          {
            "name": "Impact Whey Isolate 1 kg Unflavoured",
            "offers": {"@type": "Offer", "price": "36.00", "availability": "https://schema.org/InStock"}
          }
        ]
      }
      </script>
      <p>Información nutricional Por 100 g Proteínas 90 g</p>
    </body></html>
    """
    offers = jsonld._product(src, "https://ld.example/p/whey", html, NOW)
    assert len(offers) == 1
    row = offers[0].to_dict()
    assert row["shop"] == "ld-es"
    assert row["market"] == "ES"
    assert row["kind"] == "whey"
    assert row["brand"] == "Myprotein"
    assert row["grams"] == 1000
    assert row["price"] == 36.0
    assert row["protein_100g"] == 90.0
    assert row["eur_kg_protein"] == 40.0
    assert row["available"] is True


def test_safe_http_url_and_adapters_reject_non_http_schemes():
    assert safe_http_url("https://shop.example/p") == "https://shop.example/p"
    assert safe_http_url(" http://shop.example/p ") == "http://shop.example/p"
    for bad in (
        "javascript:alert(1)",
        "data:text/html,hi",
        "vbscript:msgbox(1)",
        "https://user:pass@shop.example/p",
        "https://evil.com\\.shop.example/p",
        "/relative",
        "",
        None,
    ):
        assert safe_http_url(bad) is None

    src_woo = {"id": "woo-fr", "market": "FR", "base": "https://woo.example"}
    bad_woo_product = {
        "id": 100,
        "name": "Creatine Monohydrate 500 g",
        "permalink": "javascript:alert(1)",
        "type": "simple",
        "categories": [{"name": "Creatine"}],
        "description": "",
        "short_description": "",
        "prices": {"price": "1500", "regular_price": "", "currency_minor_unit": 2},
        "is_in_stock": True,
    }
    assert woo._product(src_woo, "https://woo.example/wp-json/wc/store/v1/products", None, bad_woo_product, NOW) == []

    off_origin_woo = {**bad_woo_product, "permalink": "https://evilwoo.example/p/creatine"}
    assert woo._product(src_woo, "https://woo.example/wp-json/wc/store/v1/products", None, off_origin_woo, NOW) == []

    src_dec = {"id": "decathlon-es", "market": "ES"}
    bad_card = {
        "brand": "Domyos",
        "title": "Creatina Monohidrato 500 g",
        "href": "javascript:alert(1)",
        "text": "Creatina Monohidrato 500 g\n15,99 €",
    }
    assert decathlon._card(src_dec, bad_card, NOW) is None

    good_card = {**bad_card, "href": "https://www.decathlon.es/es/p/creatina/_/R-p-123?mc=1"}
    offer = decathlon._card(src_dec, good_card, NOW)
    assert offer is not None
    assert offer.url == "https://www.decathlon.es/es/p/creatina/_/R-p-123"
