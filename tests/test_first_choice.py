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
LISTING = """
<div class="product-item">
    <div class="picture stock-zero"></div>
    <h2 class="product-title"><a href="/fc-audio">Audio &amp; Cable</a></h2>
    <span class="price actual-price">FIRST Choice Credits: 12</span>
</div>
<div class="product-item">
    <div class="picture"></div>
    <h2 class="product-title"><a href="/motor-winding">Winding (fc-1/2motor)</a></h2>
    <span class="price actual-price">FIRST Choice Credits: 0</span>
</div>
"""


def page(html):
    response = requests.Response()
    response.status_code = 200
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
    ("0", False, "out_of_stock"), ("1,000", True, "in_stock"), ("", None, "unknown"),
])
@patch("netguard.http_get")
def test_product_url_uses_available_quantity(get, quantity, expected, status):
    get.return_value = page(PRODUCT.format(quantity=quantity))
    search, url = resolve(BASE + "/fc-blowdup", build_rules(), allow_generic=False)
    items, error = search(url)
    assert error is None
    assert items[0]["in_stock"] is expected
    assert items[0]["stock_status"] == status


@patch("netguard.http_get")
def test_everything_api_returns_and_caches_the_page_in_order(get):
    get.return_value = page(LISTING)
    client = TestClient(create_app(store=MemoryStore()))
    url = BASE + "/everything"
    for _ in range(2):
        response = client.get("/api/v1/lookup", params={"q": url})
        assert response.status_code == 200
        audio, winding = response.json()["items"]
        assert audio["name"] == "Audio & Cable"
        assert audio["sku"] == "fc-audio" and audio["price"] == "12"
        assert audio["stockStatus"] == "out_of_stock"
        assert winding["sku"] == "" and winding["price"] == "0"
        assert winding["inStock"] is True
        assert winding["url"] == BASE + "/motor-winding"
        assert winding["source"] == "first_choice"
    assert get.call_count == 1
