import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_site_build():
    spec = importlib.util.spec_from_file_location("site_build", ROOT / "site" / "build.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_site_build_outputs_valid_snapshot_schema(tmp_path, monkeypatch):
    site_build = _load_site_build()
    (tmp_path / "data").mkdir()
    (tmp_path / "site").mkdir()

    sources = {
        "sources": [
            {"id": "hsn", "name": "HSN", "market": "ES", "url": "https://www.hsnstore.com"},
            {"id": "manualshop", "name": "Manual Shop", "market": "FR", "url": "https://manual.example"},
        ]
    }
    latest = {
        "generated_at": "2026-12-17T04:00:00+00:00",
        "sources": {
            "hsn": {"status": "ok", "offers": 2, "kept_offers": None},
        },
        "offers": [
            {
                "shop": "hsn",
                "market": "ES",
                "kind": "creatine",
                "product": "Creatina Monohidrato 1kg </script>",
                "url": "https://www.hsnstore.com/creatina",
                "grams": 1000,
                "price": 15.0,
                "list_price": None,
                "available": False,
                "flavours": 1,
                "brand": "HSN",
                "creapure": False,
                "note": "",
                "captured_at": "2026-12-17T04:00:00+00:00",
                "eur_kg": 15.0,
                "extra_dropped_field": "ignored",
            },
            {
                "shop": "manualshop",
                "market": "FR",
                "kind": "whey",
                "product": "Whey Native Isolate 1kg",
                "url": "https://manual.example/whey",
                "grams": 1000,
                "price": 32.0,
                "available": True,
                "flavours": 3,
                "whey_type": "isolate",
                "native": True,
                "protein_100g": 85.0,
                "captured_at": "2026-12-17T04:00:00+00:00",
                "eur_kg": 32.0,
                "eur_kg_protein": 37.65,
            },
        ],
    }
    (tmp_path / "sources.json").write_text(json.dumps(sources))
    (tmp_path / "data" / "latest.json").write_text(json.dumps(latest))
    (tmp_path / "site" / "template.html").write_text(
        "<style></style><div class=\"wrap\"><script>const DATA = __DATA__;</script></div>"
    )
    monkeypatch.setattr(site_build, "ROOT", tmp_path)

    out_path = site_build.build()
    assert out_path == tmp_path / "dist" / "index.html"
    assert out_path.exists()
    assert (tmp_path / "dist" / "artifact.html").exists()

    site_data = json.loads((tmp_path / "data" / "site.json").read_text())
    assert site_data["generated_at"] == "2026-12-17T04:00:00+00:00"
    assert set(site_data["shops"].keys()) == {"hsn", "manualshop"}
    assert site_data["shops"]["hsn"]["name"] == "HSN"
    assert site_data["shops"]["hsn"]["status"] == "ok"
    assert site_data["shops"]["manualshop"]["name"] == "Manual Shop"
    assert site_data["shops"]["manualshop"]["status"] == "reviewed"

    assert len(site_data["offers"]) == 2
    creatine, whey = site_data["offers"]
    for offer in (creatine, whey):
        for req in ("shop", "market", "kind", "product", "url", "eur_kg"):
            assert offer[req]
    assert creatine["available"] is False
    assert creatine["flavours"] == 1
    assert "list_price" not in creatine
    assert "creapure" not in creatine
    assert "note" not in creatine
    assert "extra_dropped_field" not in creatine
    assert whey["kind"] == "whey"
    assert whey["native"] is True
    assert whey["eur_kg_protein"] == 37.65

    html = out_path.read_text()
    assert "<\\/script>" in html
    assert "Creatina Monohidrato 1kg </script>" not in html


def test_site_template_sanitizes_external_hrefs():
    tpl = (ROOT / "site" / "template.html").read_text()
    assert "safeHttpUrl" in tpl
    assert 'href="${esc(r.url)}"' not in tpl
    assert 'href="${esc(s.url)}"' not in tpl
