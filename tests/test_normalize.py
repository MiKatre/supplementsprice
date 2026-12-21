import pytest

from supps.model import Variant, group_variants
from supps.normalize import classify, clean, is_sample, net_weight, parse_grams, protein_per_100g, whey_type


@pytest.mark.parametrize(
    "title, kind",
    [
        ("Créatine (Creapure®) en poudre", "creatine"),
        ("Créatine Monohydrate Creapure® en Poudre 500 g", "creatine"),
        ("Creatina y electrolitos", None),
        ("Creatina Celular (Creapure®) - 500g Cítricos - Nutrisport", None),
        ("BigMan Forza Protein Whey + Soja con Creatina, 2 kg, Choco Avellana", None),
        ("Café con proteína de suero", None),
        ("Creatina monohidrato en polvo (200 mesh)", "creatine"),
        ("Créatine (Creapure®) en gélules", None),
        ("WEIDER Gummies creatina micronizada cereza x60", None),
        ("Activ'énergie Complexe Créatine", None),
        ("Evowhey protein", "whey"),
        ("Whey Native Isolate (Low lactose)", "whey"),
        ("Lean Gainer Whey Avoine", None),
        ("Isolat de Caséine Micellaire Native", None),
        ("Recuperador muscular (3:1 Recovery+ con aislado de Whey)", None),
        ("Proteína de guisante aislada 2.0", None),
        ("Nutrimuscle Recovery Duo - Whey Protimuscle + Creatine Creapure", None),
    ],
)
def test_classify(title, kind):
    assert classify(title) == kind


@pytest.mark.parametrize(
    "text, grams",
    [
        ("Bote de 300 g / 60 tomas / Neutro", 300),
        ("2Kg", 2000),
        ("1,5 kg", 1500),
        ("5 lbs", 2268.0),
        ("Pot de 433g / Myrtille", 433),
        ("Sobre de 5 g / Neutro", None),
        ("22 g de protéines par portion", None),
        ("2 x 1 kg", 2000),
        ("Whey 30 g/serving 900 g", 900),
    ],
)
def test_parse_grams(text, grams):
    assert parse_grams(text) == grams


def test_net_weight():
    assert net_weight("le sachet de 180 g équivaut à 60 portions") == 180
    assert net_weight("Poids net : 1 kg") == 1000


@pytest.mark.parametrize(
    "text, protein",
    [
        # per-serving column only (Nutrimuscle)
        ("Par portion (30g) Pour 100g Apports de référence | Énergie | 471 kJ | Protéines | 24,4 g | Sel", 81.3),
        # dry matter must be skipped in favour of "as sold" (Novoma)
        ("Proteínas (materia seca) | Natural: 90,7 g / 100 g | Proteínas (materia húmeda) (producto terminado) | "
         "Natural: 85,45 g / 100 g", 85.45),
        ("Valeurs nutritionnelles pour 100 g par dose de 30 g Energie 1600 kJ Protéines 80 g 24 g Glucides", 80),
        ("Información nutricional Por 100 g Por dosis (30 g) Proteínas 78,5 g 23,6 g", 78.5),
        # HSN: serving first, then 100 g
        ("Tamaño de la dosis: 1 dosificador de 70ml (30g) Por servicio Por 100g Valor Energético 496kJ "
         "Proteínas 24 g 78g Sal 0,30 g 1g", 78),
        ("con un 75% de proteínas de suero", 75),
        ("Protein 22 g per 30 g serving", 73.3),
        # German nutrition tables, percentages, and per-serving rows (ESN / DE labels)
        ("Nährwerte pro 100 g pro Portion (30 g) Energie 1620 kJ Eiweiß 76,5 g 23,0 g Salz 0,5 g", 76.5),
        ("Nährwerte pro Portion (30 g) pro 100 g Energie 486 kJ Eiweiss 24 g 80 g Salz", 80),
        ("Nährwerte pro Portion (30 g) Energie 480 kJ Eiweiß 24,3 g Salz 0,2 g", 81.0),
        ("Nährwerte pro 30 g Portion Energie 470 kJ Eiweiss 23,4 g Fett 1,5 g", 78.0),
        ("Eiweiß 79 g pro 100 g", 79),
        ("Eiweiß 24 g pro Portion (30 g)", 80.0),
        ("24 g Eiweiß pro Portion (30 g)", 80.0),
        ("23,4 g Eiweiss je 30 g Portion", 78.0),
        ("mit 80 % Eiweiß aus Molke", 80),
        ("Eiweißgehalt: 78,5%", 78.5),
        ("Eiweiß (Trockenmasse): 86%", None),
        ("Eiweiß i. Tr. 88%", None),
        ("Eiweiß i.d.Tr. 88%", None),
        ("Nährwerte pro Portion (30 g) Inhalt 450 g Dose Energie 480 kJ Eiweiß 25 g", 83.3),
        ("Nährwerte pro 100 g Inhalt 2270 g Dose Energie 1500 kJ Eiweiß 60 g", 60.0),
        ("Proteínas 24 g por dosis de 30 g", 80.0),
        ("Ideal para ganar masa muscular", None),
    ],
)
def test_protein(text, protein):
    assert protein_per_100g(text) == protein


def test_whey_type():
    assert whey_type("Evolate 2.0 (whey isolate CFM)") == "isolate"
    assert whey_type("Evoexcel (whey protein isolate + concentrate)") == "blend"
    assert whey_type("Evohydro 2.0 (hydro whey)") == "hydrolysed"
    assert whey_type("Evowhey protein") == "concentrate"


def test_group_variants_prefers_in_stock_and_counts_flavours():
    sizes = group_variants(
        [
            Variant("Chocolate", 1000, 30.0, 40.0, True),
            Variant("Vanilla", 1000, 28.0, None, False),
            Variant("Neutral", 1000, 31.0, None, True),
            Variant("Neutral", 2000, 55.0, None, False),
        ]
    )
    assert sizes[1000]["price"] == 30.0 and sizes[1000]["available"] is True and sizes[1000]["flavours"] == 3
    assert sizes[1000]["list_price"] == 40.0
    assert sizes[2000]["available"] is False


@pytest.mark.parametrize(
    "label, sample",
    [("Sachet de 1 kg", False), ("Sobre de 5 g / Neutro", True), ("Caja (24 monodosis) / Neutro", True),
     ("Bote de 300 g / 60 tomas", False), ("Monodosis (30g)", True), ("2Kg", False)],
)
def test_is_sample(label, sample):
    assert is_sample(label) is sample


def test_amazon_prices():
    from supps.adapters.amazon import _eur

    assert _eur("24,98 €") == 24.98
    assert _eur("1\u202f249,99\xa0€") == 1249.99
    assert _eur("€24.98") == 24.98
    assert _eur("17 €") == 17.0


def test_aggregate_offer_sizes():
    from supps.adapters.jsonld import variants_from

    page = """<script type="application/ld+json">{"@type": "Product", "name": "Hydro Whey Zero 1816g",
      "offers": {"@type": "AggregateOffer", "lowPrice": "30.90", "highPrice": "89.90", "offers": [
        {"@type": "Offer", "price": "30.90", "name": "Chocolate", "availability": "InStock"},
        {"@type": "Offer", "price": "89.90", "name": "1816 g", "availability": "InStock"}]}}</script>"""
    name, vs = variants_from(page)
    assert [(v.grams, v.price) for v in vs] == [(None, 30.9), (1816, 89.9)]


@pytest.mark.parametrize(
    "title, kind",
    [
        ("Applied Nutrition Creatine Chews, 90 Gommes à Mâcher, Orange Burst", None),
        ("Creatine Chewables 60 tabs", None),
        ("Creatina Magna Power 100 gr VITOBEST", None),
        ("Creatine Xplode Powder (500g)", None),
        ("HYDRAZERO CREATINE 225g - Bebida hipotónica", None),
        ("Creatine Water", None),
        ("Platinum Creatine Plus - 350g", None),
        ("Clear Protein 100% Plant Protein Isolate", None),
        ("VITOBEST Milk Protein Isolate 80 - 2Kg Vainilla", None),
        ("Grass-Fed Impact Milk Protein Isolate", None),
        ("BIOFAIR NUTRITION Protéine de lait bio Cacao | 500g", None),
        ("Whey Native Protimuscle®", None),
        ("Whey Choco Butter 400 g NutChoc", None),
        ("Whey Choco", None),
        # Pharmacy cosmetic/saline/oral "suero" & bath lactoserum false positives
        ("Suero Nutri Revitalizante Nuxuriance Gold Nuxe 30ml", None),
        ("Suero Fisiológico 30 monodosis", None),
        ("Normon Suero Oral Naranja 2x250ml", None),
        ("Champú Suero Fitomarino 300 ml", None),
        ("Cattier Moussant Familial au Lactosérum 1L", None),
        # Positive controls
        ("Myprotein Proteína de Suero Impact Vainilla Natural 1 Kilo", "whey"),
        ("OPTIMUM NUTRITION Proteína 100% suero vainilla, Gold Standard 2,04 kg", "whey"),
        ("proteina 100percent suero gold standard", "whey"),
        ("Concentrado de suero 1 kg", "whey"),
        ("Suero lácteo chocolate 1 kg", "whey"),
        ("Artesanía Agrícola Lindaren Suero de Leche Chocolate 500 g", "whey"),
        ("Lactosuero Oro 100 Cacao 1.5 kg", "whey"),
        ("Créatine Monohydrate Creapure® 500g", "creatine"),
        ("WEIDER Premium Creatina 100% Creapure - Watermelon", "creatine"),
        ("MASMUSCULO Isolate 90 CFM - 500 g Peanut Butter Cups", "whey"),
        ("Whey Isolate 1kg Salted Butter Caramel", "whey"),
        ("Pure Whey Choco 1kg", "whey"),
        ("DYMATIZE Whey Hydrolysée | Iso-100 Hydrolyzed (2264g) | Chocolate Peanut Butter", "whey"),
        ("LIFE PRO WHEY CHOCO MONKY 1KG", "whey"),
        ("DECATHLON Proteína Whey Chocolate 900 g", "whey"),
        ("Impact Whey Isolate Milkshake", "whey"),
        ("OPTIMUM NUTRITION Platinum Hydrowhey - Chocolat au Lait 1600g", "whey"),
    ],
)
def test_classify_format_filters(title, kind):
    assert classify(title) == kind


def test_site_build_filters_leaked_offers_and_recounts_shops(tmp_path, monkeypatch):
    import importlib.util
    import json
    from pathlib import Path

    build_path = Path(__file__).resolve().parent.parent / "site" / "build.py"
    spec = importlib.util.spec_from_file_location("site_build", build_path)
    site_build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(site_build)

    (tmp_path / "data").mkdir()
    (tmp_path / "site").mkdir()
    (tmp_path / "sources.json").write_text(json.dumps({"sources": []}))
    (tmp_path / "site" / "template.html").write_text('<div class="wrap">__DATA__</div>')
    latest = {
        "generated_at": "2026-01-01T00:00:00+00:00",
        "sources": {
            "s1": {"name": "Shop 1", "market": "ES", "url": "https://s1.test", "status": "ok", "offers": 4},
            "s2": {"name": "Shop 2", "market": "ES", "url": "https://s2.test", "status": "blocked", "kept_offers": 2},
        },
        "offers": [
            {"shop": "s1", "market": "ES", "kind": "creatine", "product": "Creatina Monohidrato 500g",
             "url": "https://s1.test/c1", "grams": 500, "price": 15.0, "available": True, "eur_kg": 30.0},
            {"shop": "s1", "market": "ES", "kind": "creatine", "product": "Platinum Creatine Plus (350g)",
             "url": "https://s1.test/c2", "grams": 350, "price": 20.0, "available": True, "eur_kg": 57.1},
            {"shop": "s1", "market": "ES", "kind": "whey", "product": "Whey Native Protimuscle®",
             "url": "https://s1.test/w1", "grams": 1000, "price": 40.0, "available": True, "eur_kg": 40.0},
            {"shop": "s1", "market": "ES", "kind": "whey", "product": "Clear Protein",
             "url": "https://s1.test/w2", "grams": 500, "price": 25.0, "available": True, "eur_kg": 50.0},
            {"shop": "s2", "market": "ES", "kind": "whey", "product": "Whey Choco",
             "url": "https://s2.test/w3", "grams": 400, "price": 15.0, "available": True, "eur_kg": 37.5},
            {"shop": "s2", "market": "ES", "kind": "creatine", "product": "Creatina Creapure 500g",
             "url": "https://s2.test/c3", "grams": 500, "price": 18.0, "available": True, "eur_kg": 36.0},
        ],
    }
    (tmp_path / "data" / "latest.json").write_text(json.dumps(latest))
    monkeypatch.setattr(site_build, "ROOT", tmp_path)

    site_build.build()
    exported = json.loads((tmp_path / "data" / "site.json").read_text())
    assert [o["product"] for o in exported["offers"]] == [
        "Creatina Monohidrato 500g",
        "Clear Protein",
        "Creatina Creapure 500g",
    ]
    assert exported["shops"]["s1"]["offers"] == 2
    assert exported["shops"]["s2"]["kept_offers"] == 1


def test_collect_carryover_drops_excluded_offers(tmp_path, monkeypatch):
    import json
    from datetime import datetime, timezone

    from supps import collect

    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "history").mkdir()
    (tmp_path / "runs").mkdir()
    (tmp_path / "reviewed").mkdir()
    (tmp_path / "sources.json").write_text(
        json.dumps({"sources": [{"id": "s1", "name": "S1", "market": "ES", "url": "https://s1.test",
                                 "adapter": "shopify", "paused": "simulated"}]})
    )
    fresh_ts = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    prev = {
        "generated_at": fresh_ts,
        "sources": {},
        "offers": [
            {"shop": "s1", "market": "ES", "kind": "creatine", "product": "Creatine Water",
             "url": "https://s1.test/bad1", "grams": 300, "price": 15.0, "available": True,
             "captured_at": fresh_ts, "eur_kg": 50.0},
            {"shop": "s1", "market": "ES", "kind": "whey", "product": "Designer Protein Extra Creamy",
             "url": "https://s1.test/ok1", "grams": 1000, "price": 35.0, "available": True,
             "captured_at": fresh_ts, "eur_kg": 35.0},
        ],
    }
    manual = {
        "offers": [
            {"shop": "m1", "market": "FR", "kind": "whey", "product": "Whey Choco",
             "url": "https://m1.test/bad2", "grams": 400, "price": 12.0, "available": True, "eur_kg": 30.0},
            {"shop": "m1", "market": "FR", "kind": "creatine", "product": "Créatine Creapure 500g",
             "url": "https://m1.test/ok2", "grams": 500, "price": 20.0, "available": True, "eur_kg": 40.0},
        ]
    }
    (tmp_path / "data" / "latest.json").write_text(json.dumps(prev))
    (tmp_path / "reviewed" / "manual.json").write_text(json.dumps(manual))

    monkeypatch.setattr(collect, "ROOT", tmp_path)
    monkeypatch.setattr(collect, "SOURCES", tmp_path / "sources.json")
    monkeypatch.setattr(collect, "LATEST", tmp_path / "data" / "latest.json")
    monkeypatch.setattr(collect, "HISTORY", tmp_path / "data" / "history")
    monkeypatch.setattr(collect, "REVIEWED", tmp_path / "reviewed" / "manual.json")
    monkeypatch.setattr(collect, "REPORT", tmp_path / "runs" / "report.json")
    monkeypatch.setattr(collect.ENRICH, "save", lambda: None)
    monkeypatch.setattr(collect, "sync_registry", lambda **kw: {"fetched_at": "2026-12-20", "entries": []})

    collect.run()
    out = json.loads((tmp_path / "data" / "latest.json").read_text())
    assert [o["product"] for o in out["offers"]] == ["Créatine Creapure 500g", "Designer Protein Extra Creamy"]


def test_clean_strips_scripts_styles_preserves_block_newlines_and_unescapes():
    raw = (
        "<html><head><style>body { color: red; }</style>"
        "<script>var protein = '99 g';</script></head>"
        "<body><h1>Whey&nbsp;Isolate</h1>"
        "<div><p>Valeurs &amp; nutrition</p>"
        "<table><tr><td>Pour 100 g</td><td>Par dose (30 g)</td></tr>"
        "<tr><td>Prot&eacute;ines</td><td>82 g</td></tr></table>"
        "<br/>Fin<!-- hidden -->texto</div></body></html>"
    )
    cleaned = clean(raw)
    assert "color: red" not in cleaned
    assert "99 g" not in cleaned
    assert "hidden" not in cleaned
    assert "Whey Isolate" in cleaned
    assert "Valeurs & nutrition" in cleaned
    assert "Protéines" in cleaned
    assert "\n" in cleaned
    assert "Fin texto" in cleaned
    assert protein_per_100g(raw) == 82.0


def test_clean_linear_time_on_unclosed_script_and_style_tags():
    import time

    t0 = time.perf_counter()
    assert clean("<script>" * 10000) == ""
    assert clean("<style>" * 10000) == ""
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.25, f"clean() took too long on unclosed tags: {elapsed:.3f}s"

