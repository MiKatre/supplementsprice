import json
from datetime import datetime, timezone

from supps.adapters import amazon, decathlon, jsonld, shopify
from supps.model import Offer
from supps.registry import (
    RegistryIndex,
    enrich_offers,
    norm_brand,
    parse_cologne_list,
    parse_informed_sitemap,
    sync_registry,
)

SAMPLE_SPORT_XML = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://sport.wetestyoutrust.com/</loc></url>
  <url>
    <loc>https://sport.wetestyoutrust.com/supplement-search/crown-sport-nutrition/creatine-monohydrate-creapure</loc>
    <lastmod>2026-12-01T10:00Z</lastmod>
  </url>
  <url>
    <loc>https://sport.wetestyoutrust.com/supplement-search/myprotein/impact-whey-protein-elite</loc>
    <lastmod>2026-12-02T10:00Z</lastmod>
  </url>
  <url>
    <loc>https://sport.wetestyoutrust.com/supplement-search/podium/creatine-monohydrate</loc>
    <lastmod>2026-12-03T10:00Z</lastmod>
  </url>
</urlset>
"""

SAMPLE_CHOICE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://choice.wetestyoutrust.com/supplement-search/myprotein/clear-whey-protein-global-excl-usa-can</loc>
    <lastmod>2026-12-05T10:00Z</lastmod>
  </url>
  <url>
    <loc>https://choice.wetestyoutrust.com/supplement-search/optimum-nutrition/gold-standard-100-whey-eu</loc>
    <lastmod>2026-12-05T10:00Z</lastmod>
  </url>
  <url>
    <loc>https://choice.wetestyoutrust.com/supplement-search/optimum-nutrition/gold-standard-100-isolate-eu</loc>
    <lastmod>2026-12-05T10:00Z</lastmod>
  </url>
  <url>
    <loc>https://choice.wetestyoutrust.com/supplement-search/myprotein/impact-whey-isolate-usa</loc>
  </url>
</urlset>
"""

SAMPLE_COLOGNE_JSON = {
    "success": True,
    "data": [
        {
            "produkt": "ESN Designer Whey Protein Milk Chocolate",
            "kategorie": "Protein",
            "unternehmen": "Fitmart GmbH & Co. KG",
            "product_link": "/en/product/esn-designer-whey-protein",
        },
        {
            "produkt": "ESN Ultrapure Creatine Monohydrate",
            "kategorie": "Creatine",
            "unternehmen": "Fitmart GmbH & Co. KG",
            "product_link": "/en/product/esn-ultrapure-creatine",
        },
    ],
}


def _snapshot():
    entries = (
        parse_informed_sitemap(SAMPLE_SPORT_XML, "Informed Sport")
        + parse_informed_sitemap(SAMPLE_CHOICE_XML, "Informed Choice")
        + parse_cologne_list(SAMPLE_COLOGNE_JSON)
    )
    return {"fetched_at": "2026-12-12T00:00:00+00:00", "programs": {}, "entries": entries}


def test_parsers_extract_public_urls_and_normalize_brands():
    sport = parse_informed_sitemap(SAMPLE_SPORT_XML, "Informed Sport")
    assert len(sport) == 3
    assert sport[0]["brand_norm"] == "crown"
    assert sport[0]["url"].startswith("https://sport.wetestyoutrust.com/supplement-search/")
    assert sport[0]["updated_at"] == "2026-12-01"

    cologne = parse_cologne_list(SAMPLE_COLOGNE_JSON)
    assert len(cologne) == 2
    assert cologne[0]["brand_norm"] == "esn"
    assert cologne[0]["url"] == "https://www.koelnerliste.com/en/product/esn-designer-whey-protein"


def test_brand_aliases():
    assert norm_brand("Fitmart GmbH & Co. KG") == "esn"
    assert norm_brand("226ERS SPORT THINGS, S.L.") == "226ers"
    assert norm_brand("Optimum Nutrition") == "optimum"
    assert norm_brand("Bulk Powders Ltd.") == "bulk"


def test_match_amazon_and_decathlon_offers_without_brand_field():
    idx = RegistryIndex(_snapshot())
    amz = {
        "shop": "amazon-es",
        "kind": "whey",
        "brand": None,
        "product": "Optimum Nutrition Gold Standard 100% Whey, Double Rich Chocolate 2.27 kg",
    }
    hit = idx.match(amz)
    assert hit is not None
    assert hit["program"] == "Informed Choice"
    assert hit["url"].endswith("/gold-standard-100-whey-eu")

    dec = {
        "shop": "decathlon-es",
        "kind": "creatine",
        "brand": "Crown Sport Nutrition",
        "creapure": True,
        "product": "CROWN SPORT NUTRITION Creatina Monohidrato Creapure 300g",
    }
    hit2 = idx.match(dec)
    assert hit2 is not None
    assert hit2["program"] == "Informed Sport"


def test_qualifier_subline_and_region_guards_prevent_false_matches():
    idx = RegistryIndex(_snapshot())
    # Regular Impact Whey Protein must NOT match Impact Whey Protein Elite
    regular = {"shop": "myprotein-es", "kind": "whey", "brand": "Myprotein", "product": "Impact Whey Protein"}
    assert idx.match(regular) is None

    # Non-EU "Usa" entry must NOT match EU Impact Whey Isolate when no EU entry is in the sample snapshot
    iso = {"shop": "myprotein-es", "kind": "whey", "brand": "Myprotein", "product": "Impact Whey Isolate"}
    assert idx.match(iso) is None

    # Distinct named creatine sub-line ("Crealite") must NOT match generic "Podium Creatine Monohydrate"
    crealite = {
        "shop": "decathlon-es",
        "kind": "creatine",
        "brand": "Podium",
        "product": "PODIUM Podium Crealite 300gr | Creatina Monohidrato",
    }
    assert idx.match(crealite) is None

    # Isolate offer matches Isolate registry entry, not regular Whey
    on_iso = {
        "shop": "decathlon-es",
        "kind": "whey",
        "brand": "Optimum Nutrition",
        "product": "Gold Standard 100% Whey Isolate 930g",
    }
    hit = idx.match(on_iso)
    assert hit is not None
    assert hit["url"].endswith("/gold-standard-100-isolate-eu")


def test_enrich_offers_distinguishes_verified_claim_and_none():
    offers = [
        {"shop": "esn", "kind": "whey", "brand": "ESN", "product": "Designer Whey Protein", "tested": False},
        {
            "shop": "hsn",
            "kind": "whey",
            "brand": "HSN",
            "product": "Evowhey Protein Informed Choice",
            "tested": True,
        },
        {"shop": "bulk-es", "kind": "whey", "brand": "Bulk", "product": "Pure Whey Protein", "tested": False},
    ]
    enrich_offers(offers, _snapshot())

    assert offers[0]["tested"] is True
    assert offers[0]["lab"]["status"] == "verified"
    assert offers[0]["lab"]["program"] == "Cologne List"
    assert offers[0]["lab"]["registry_url"].startswith("https://www.koelnerliste.com/")

    assert offers[1]["tested"] is False
    assert offers[1]["lab"]["status"] == "claim"
    assert offers[1]["lab"]["program"] == "Informed Choice"
    assert offers[1]["lab"]["registry_url"] is None

    assert offers[2]["tested"] is False
    assert "lab" not in offers[2]


def test_sync_registry_retains_cached_entries_on_failure(tmp_path):
    cache_path = tmp_path / "registry.json"
    initial = {
        "fetched_at": datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat(),
        "programs": {"Informed Sport": {"status": "ok", "count": 1, "checked_at": "2026-01-01T00:00:00+00:00"}},
        "entries": [
            {
                "program": "Informed Sport",
                "brand": "Crown",
                "brand_norm": "crown",
                "product": "Creatine",
                "url": "https://sport.wetestyoutrust.com/supplement-search/crown/creatine",
                "lot": None,
            }
        ],
    }
    cache_path.write_text(json.dumps(initial))

    class FailingFetcher:
        def text(self, url):
            raise RuntimeError("blocked")

        def json(self, url):
            raise RuntimeError("blocked")

    result = sync_registry(fetch=FailingFetcher(), path=cache_path, force=True)
    assert len(result["entries"]) == 1
    assert result["programs"]["Informed Sport"]["status"] == "cached"


def test_offer_to_dict_includes_lab_when_present():
    o = Offer(
        shop="esn",
        market="EU",
        kind="whey",
        product="Designer Whey",
        url="https://esn.com/p/1",
        grams=1000,
        price=35.0,
        tested=True,
        lab={"status": "verified", "program": "Cologne List", "registry_url": "https://www.koelnerliste.com/x"},
    )
    d = o.to_dict()
    assert d["lab"]["status"] == "verified"
    assert d["tested"] is True

    o2 = Offer(
        shop="esn", market="EU", kind="whey", product="Plain Whey", url="https://esn.com/p/2", grams=1000, price=30.0
    )
    assert "lab" not in o2.to_dict()


def test_jsonld_and_shopify_ignore_footer_tested_mentions():
    page = """<html><head>
      <script type="application/ld+json">{"@type": "Product", "name": "Pure Whey Protein 1kg",
      "description": "Delicious whey protein concentrate.",
      "offers": {"@type": "Offer", "price": "25.00", "availability": "InStock"}}</script>
      </head><body><footer>Shop our Informed Sport and Cologne List ranges!</footer></body></html>"""
    offers = jsonld._product(
        {"id": "bulk-es", "market": "ES", "brand": "Bulk"}, "https://bulk.com/p/1", page, "2026-12-12"
    )
    assert len(offers) == 1
    assert offers[0].tested is False

    page_claim = page.replace("Delicious whey protein concentrate.", "Certified Informed Choice whey protein.")
    offers_claim = jsonld._product(
        {"id": "bulk-es", "market": "ES", "brand": "Bulk"}, "https://bulk.com/p/2", page_claim, "2026-12-12"
    )
    assert offers_claim[0].tested is True

    class FakeFetch:
        def text(self, url):
            return "<html><body><div>Protéines 80 g / 100 g</div><footer>Kölner Liste partner</footer></body></html>"

    p = {
        "title": "Designer Whey",
        "handle": "designer-whey",
        "vendor": "ESN",
        "body_html": "<p>High quality whey protein.</p>",
        "options": [{"name": "Size"}],
        "variants": [{"option1": "1000g", "price": "35.00", "available": True}],
    }
    s_offers = shopify._product(
        {"id": "esn", "market": "EU", "pages": True}, "https://www.esn.com", p, "2026-12-12", FakeFetch()
    )
    assert len(s_offers) == 1
    assert s_offers[0].tested is False


def test_amazon_and_decathlon_extract_tested_claims():
    amz_offer = amazon._card(
        {"id": "amazon-es", "market": "ES", "base": "https://www.amazon.es"},
        {
            "asin": "B001234567",
            "title": "Optimum Nutrition Gold Standard 100% Whey Informed Choice 900g",
            "price": "32,99 €",
            "list": "",
        },
        "2026-12-12",
    )
    assert amz_offer is not None
    assert amz_offer.tested is True

    dec_offer = decathlon._card(
        {"id": "decathlon-es", "market": "ES"},
        {
            "brand": "CROWN",
            "title": "CROWN Creatina Monohidrato 300g",
            "href": "https://www.decathlon.es/p/creatina",
            "text": "CROWN Creatina Monohidrato 300g Informed Sport 19,99 €",
        },
        "2026-12-12",
    )
    assert dec_offer is not None
    assert dec_offer.tested is True


def test_registry_security_brand_hijacking_and_idempotency():
    # 1. Non-https or off-host URLs (e.g. javascript:) are rejected by parsers
    bad_cologne = {
        "data": [
            {"produkt": "Whey", "unternehmen": "ESN", "product_link": "javascript:alert(1)"},
            {"produkt": "Whey", "unternehmen": "ESN", "product_link": "https://evil.example/x"},
        ]
    }
    assert parse_cologne_list(bad_cologne) == []

    # 2. Explicit brand is never hijacked by generic title tokens ("usa", "raw", "pas")
    snap = {
        "fetched_at": "2026-12-21T00:00:00+00:00",
        "programs": {"Informed Sport": {"status": "ok", "checked_at": "2026-12-21T00:00:00+00:00"}},
        "entries": [
            {
                "program": "Informed Sport",
                "brand": "Lab Nutrition Usa",
                "brand_norm": norm_brand("Lab Nutrition Usa"),
                "product": "100 Isolate Whey Protein",
                "url": "https://sport.wetestyoutrust.com/supplement-search/lab-nutrition-usa/100-isolate-whey-protein",
                "lot": None,
            },
            {
                "program": "Informed Sport",
                "brand": "Raw Sport",
                "brand_norm": norm_brand("Raw Sport"),
                "product": "Pure Creatine",
                "url": "https://sport.wetestyoutrust.com/supplement-search/raw-sport/pure-creatine",
                "lot": None,
            },
            {
                "program": "Informed Sport",
                "brand": "Pas",
                "brand_norm": norm_brand("Pas"),
                "product": "Clear Whey Isolate",
                "url": "https://sport.wetestyoutrust.com/supplement-search/pas/clear-whey-isolate",
                "lot": None,
            },
        ],
    }
    idx = RegistryIndex(snap)
    assert idx.match({"shop": "nutri9", "kind": "whey", "brand": "BioTech USA",
                      "product": "BioTech USA 100% Isolate Whey Protein 1kg"}) is None
    assert idx.match({"shop": "hsn", "kind": "creatine", "brand": "HSN", "product": "Raw Pure Creatine 500g"}) is None
    assert idx.match({"shop": "x", "kind": "whey", "brand": None, "product": "Clear Whey Isolate pas cher 1kg"}) is None

    # 3. Previously-verified offer losing its registry match does NOT become a fabricated "claim"
    offers = [{"shop": "esn", "kind": "whey", "brand": "ESN", "product": "Designer Whey Protein", "tested": False}]
    enrich_offers(offers, _snapshot())
    assert offers[0]["lab"]["status"] == "verified"
    assert offers[0]["lab"]["checked_at"] == "2026-12-12"
    enrich_offers(offers, {"fetched_at": "2026-12-21T00:00:00+00:00", "programs": {}, "entries": []})
    assert "lab" not in offers[0]
    assert offers[0]["tested"] is False
