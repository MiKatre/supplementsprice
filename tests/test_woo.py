import tracemalloc

import pytest

from supps.adapters import woo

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
        ({"price": "", "currency_minor_unit": 500_000}, None),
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
