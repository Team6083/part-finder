import time
from unittest.mock import patch

import pytest
import requests
from fastapi.testclient import TestClient

from formatters import format_human
from rules import build_rules, resolve
from server import create_app
from store import MemoryStore
from tools import error_kind

BASE = "https://firstchoicebyandymark.com"
PRODUCT = """
<div class="product-name"><h1>Battery (CAREFUL!)</h1></div>
<div class="manufacturer-part-number"><span class="value" id="mpn-11">CAREFUL!</span></div>
<div class="sku"><span class="value">fc-blowdup</span></div>
<div class="availability">
    <div class="stock onhand"><span class="value">573</span></div>
    <div class="stock available"><span class="value">{quantity}</span></div>
</div>
<div class="product-price">
    <span class="label">FIRST Choice Credits:</span>
    <span class="value" id="mpn-11">100</span>
</div>
<!-- <div class="product-price">$6.99</div> -->
"""


def page(html, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = html.encode()
    response._content_consumed = True
    return response


@patch("netguard.http_get")
def test_sku_verifies_first_choice_number_and_displays_credits(get):
    get.return_value = page(PRODUCT.format(quantity="573"))
    search, query = resolve("FC-BlowDup", build_rules(), allow_generic=False)
    result, error = search(query)
    assert error is None
    assert get.call_args.args == (BASE + "/fc-blowdup",)
    assert result == {
        "name": "Battery (CAREFUL!)", "sku": "fc-blowdup", "price": "100",
        "in_stock": True, "stock_status": "in_stock", "source": "first_choice", "url": BASE + "/fc-blowdup",
    }
    assert "100 FIRST Choice Credits" in format_human(result, None, query)
    result, error = search("FC-OTHER")
    assert result is None and error_kind(error) == "not_found"


@pytest.mark.parametrize("quantity, expected, status", [
    ("-2", False, "out_of_stock"), ("0", False, "out_of_stock"),
    ("1,000", True, "in_stock"), ("", None, "unknown"),
])
@patch("netguard.http_get")
def test_product_url_uses_available_quantity(get, quantity, expected, status):
    get.return_value = page(PRODUCT.format(quantity=quantity))
    search, url = resolve(BASE + "/fc-blowdup", build_rules(), allow_generic=False)
    items, error = search(url)
    assert error is None
    assert items[0]["in_stock"] is expected
    assert items[0]["stock_status"] == status


@pytest.mark.parametrize("html", [
    "<html>Maintenance</html>",
    PRODUCT.replace("Battery (CAREFUL!)", " "),
    PRODUCT.replace("fc-blowdup", ""),
])
@patch("netguard.http_get")
def test_incomplete_product_page_is_unavailable(get, html):
    get.return_value = page(html)
    search, query = resolve("fc-blowdup", build_rules(), allow_generic=False)
    result, error = search(query)
    assert result is None and error_kind(error) == "unavailable"


@patch("netguard.http_get")
def test_incomplete_page_preserves_cached_product_until_a_real_404(get):
    store = MemoryStore()
    rules = build_rules(store, ttl=60, max_stale=600)
    search, query = resolve("fc-blowdup", rules, allow_generic=False)
    store.put_products(BASE, {query: {"price": "100"}}, time.time() - 120)
    get.side_effect = [page("Maintenance"), page("Not found", status=404)]

    result, error = search(query)
    assert error is None and result["stale"] and result["price"] == "100"
    assert not store.get_misses(BASE, [query])
    assert store.get_products(BASE, [query])

    result, error = search(query)
    assert result is None and error_kind(error) == "not_found"
    assert store.get_misses(BASE, [query])
    assert not store.get_products(BASE, [query])


@patch("netguard.http_get")
def test_product_api_caches_the_result(get):
    get.return_value = page(PRODUCT.format(quantity="573"))
    client = TestClient(create_app(store=MemoryStore()))
    url = BASE + "/fc-blowdup"
    for _ in range(2):
        response = client.get("/api/v1/lookup", params={"q": url})
        assert response.status_code == 200
        item, = response.json()["items"]
        assert item["sku"] == "fc-blowdup"
        assert item["price"] == "100"
        assert item["inStock"] is True
        assert item["source"] == "first_choice"
    assert get.call_count == 1
