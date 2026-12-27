import json
import logging
import os
import re
import requests
from decimal import Decimal, InvalidOperation
from bs4 import BeautifulSoup
from urllib.parse import urlparse, urljoin, parse_qs, unquote
from urllib3.util import parse_url

import netguard
import throttle

log = logging.getLogger(__name__)

STOREFRONT_API_VERSION = os.environ.get("SHOPIFY_STOREFRONT_API_VERSION") or "2026-07"
MAX_VARIANT_PAGES = 25  # 100 variants per page

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}


class NoProductError(ValueError):
    """The page loaded but holds no product data (e.g. a removed product's redirect page)."""


MAX_BODY_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
_REDIRECT_CODES = (301, 302, 303, 307, 308)

_allowed_hosts: frozenset[str] | None = None


class FetchError(ValueError):
    """A request was refused (disallowed host or scheme, too many redirects, oversized body)."""


def set_allowed_hosts(hosts) -> None:
    """Restrict every fetch (and each redirect hop) to exactly these hostnames, and connect only to
    public IP addresses (see netguard). None lifts both (CLI with generic URL fallback)."""
    global _allowed_hosts
    _allowed_hosts = None if hosts is None else frozenset(h.lower() for h in hosts)
    netguard.set_guard(hosts is not None)


def host_matches(host: str, domains) -> bool:
    """Exact hostname match; a subdomain of a listed host is not the listed host."""
    return host in domains


def url_host(url: str) -> str | None:
    """Lowercased hostname of an http(s) URL, or None. Uses the parser requests connects with."""
    try:
        parsed = parse_url(url)
    except Exception:
        return None
    if (parsed.scheme or "").lower() not in ("http", "https") or not parsed.host:
        return None
    return parsed.host.lower()


def _check_url(url: str) -> None:
    host = url_host(url)
    if host is None:
        raise FetchError("unsupported URL")
    if _allowed_hosts is not None:
        if not host_matches(host, _allowed_hosts):
            raise FetchError(f"host not allowed: {host}")
        if parse_url(url).port not in (None, 80, 443):
            raise FetchError(f"port not allowed: {host}")


def read_capped(r, max_bytes: int) -> None:
    length = r.headers.get("Content-Length", "")
    if length.isdigit() and int(length) > max_bytes:
        r.close()
        raise FetchError("response too large")
    body = bytearray()
    for chunk in r.iter_content(65536):
        body += chunk
        if len(body) > max_bytes:
            r.close()
            raise FetchError("response too large")
    r._content = bytes(body)


def safe_get(url, max_bytes=MAX_BODY_BYTES, timeout=10):
    """GET with manual redirects (each hop host-checked) and a response size cap. No status check."""
    for _ in range(MAX_REDIRECTS + 1):
        _check_url(url)
        r = throttle.send(netguard.http_get, url, headers=HEADERS, timeout=timeout, allow_redirects=False, stream=True)
        if r.status_code in _REDIRECT_CODES:
            location = r.headers.get("Location")
            r.close()
            if not location:
                raise FetchError("redirect without Location")
            url = urljoin(url, location)
            continue
        read_capped(r, max_bytes)
        return r
    raise FetchError("too many redirects")


def _raise_for_status(r) -> None:
    """r.raise_for_status(), with the store's Retry-After (e.g. on a 429) in the error the server logs."""
    try:
        r.raise_for_status()
    except requests.HTTPError as e:
        retry_after = (r.headers.get("Retry-After") or "")[:64]
        if retry_after:
            raise requests.HTTPError(f"{e} (Retry-After: {retry_after})", response=r) from e
        raise


def _fetch(url, **kwargs):
    r = safe_get(url, **kwargs)
    _raise_for_status(r)
    return r


def format_price(amount) -> str:
    """Normalize a decimal amount (str/int/Decimal) to a 2-decimal string."""
    try:
        return str(Decimal(str(amount)).quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError):
        return str(amount)


def format_cents(cents) -> str:
    """Convert integer cents (Shopify .js prices) to a 2-decimal string, e.g. 999 -> '9.99'."""
    try:
        return str((Decimal(int(cents)) / 100).quantize(Decimal("0.01")))
    except (TypeError, ValueError):
        return ""


def variant_name(title: str, variant_title: str) -> str:
    if not variant_title or variant_title == "Default Title":
        return title
    return f"{title} – {variant_title}"


def variant_id(url) -> str | None:
    """The numeric ``?variant=`` id of a Shopify product URL, or None."""
    values = parse_qs(urlparse(url).query).get("variant", [])
    v = values[0] if values else ""
    # isascii(): str.isdigit() also accepts digits like "²" or "١٢".
    return v if v.isascii() and v.isdigit() else None


def storefront_graphql(base: str, query: str, variables: dict,
                       api_version: str = STOREFRONT_API_VERSION) -> dict:
    """POST to a Shopify store's unauthenticated Storefront GraphQL API and return ``data``.

    Shopify's documented API for programs, so stores' bot protection lets it through
    where the theme's /products/{handle}.js answers 429 (seen from datacenter IPs).
    """
    endpoint = f"{base}/api/{api_version}/graphql.json"
    _check_url(endpoint)
    r = throttle.send(
        netguard.http_post, endpoint,
        json={"query": query, "variables": variables},
        headers={**HEADERS, "Content-Type": "application/json"},
        timeout=10,
        allow_redirects=False,
        stream=True,
    )
    if r.status_code in _REDIRECT_CODES:
        r.close()
        raise FetchError(f"unexpected redirect from {endpoint}")
    _raise_for_status(r)
    read_capped(r, MAX_BODY_BYTES)
    body = r.json()
    if body.get("errors"):
        raise ValueError(f"GraphQL errors: {body['errors']}")
    return body["data"]


PRODUCT_QUERY = """
query ($handle: String!, $after: String) {
  product(handle: $handle) {
    title
    variants(first: 100, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { id sku title availableForSale price { amount } }
    }
  }
}
"""


def _storefront_product(base: str, handle: str):
    """(title, variants) of a product through the Storefront API, or None if the store has
    no product with that handle. Variants are normalized dicts (id, title, sku, price, available)."""
    title, variants, after = "", [], None
    for _ in range(MAX_VARIANT_PAGES):
        product = storefront_graphql(base, PRODUCT_QUERY, {"handle": handle, "after": after}).get("product")
        if product is None:
            return None
        title = product.get("title", "")
        page = product["variants"]
        for n in page["nodes"]:
            variants.append({
                "id":        str(n.get("id") or "").rsplit("/", 1)[-1],
                "title":     n.get("title", ""),
                "sku":       n.get("sku") or "",
                "price":     format_price(n["price"]["amount"]),
                "available": bool(n.get("availableForSale")),
            })
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    else:
        log.warning("%s/products/%s has over %d variants; showing the first %d",
                    base, handle, MAX_VARIANT_PAGES * 100, len(variants))
    return title, variants


def _rest_product(clean: str):
    """(title, variants) from the theme's /products/{handle}.js, variants normalized as above."""
    product = _fetch(f"{clean}.js").json()
    return product.get("title", ""), [{
        "id":        str(v.get("id") or ""),
        "title":     v.get("title", ""),
        "sku":       v.get("sku") or "",
        "price":     format_cents(v.get("price")),
        "available": bool(v.get("available", False)),
    } for v in product.get("variants", [])]


def parse_shopify_rest(url, variant_urls: bool = True) -> list[dict]:
    """Fetch the variants of a Shopify product page URL.

    Tries the Storefront GraphQL API first: /products/{handle}.js is rate limited for
    datacenter IPs. Only when the API itself fails (disabled, errors, unreachable) does it
    read .js. The API answering that no such product exists is final: a NoProductError,
    without a .js request. ``source`` is "shopify_rest" either way, so a lookup's output
    doesn't depend on which of the two answered (the debug log says).

    A ``?variant=<id>`` URL returns only that variant (all of them if the id isn't on the
    product). ``variant_urls=False`` keeps ``url`` as given for every variant; SKU lookups use
    it so their url matches a fresh Storefront search's ``/products/{handle}``.
    """
    parsed = urlparse(url)
    # rstrip: /products/h/ is the same product; "or '/'" keeps a bare host from becoming host.js
    clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/') or '/'}"
    for suffix in (".json", ".js"):
        if clean.endswith(suffix):
            clean = clean[:-len(suffix)]
            break
    _, sep, handle = clean.rpartition("/products/")
    # The path is still percent-encoded (non-ASCII handles copied from a browser), and
    # product(handle:) doesn't decode: "wcp%2D1838" is null where "wcp-1838" is found.
    handle = unquote(handle)
    product = None
    if sep and handle and "/" not in handle:
        try:
            # Always https: Shopify 301s http:// API calls to https, and redirects are refused.
            product = _storefront_product(f"https://{parsed.netloc}", handle)
        except Exception as e:
            # Warning, not debug: if the API breaks for every lookup, the error that reaches the
            # server log is the .js 429 that follows, which hides this cause.
            log.warning("Storefront API failed for %s (%s); trying .js", url, e)
        else:
            if product is None:
                raise NoProductError(f"product {handle} not found on {parsed.netloc}")
            log.debug("Storefront API hit for %s", url)
    if product is not None:
        title, variants = product
    else:
        title, variants = _rest_product(clean)
        log.debug(".js hit for %s", url)
    if not variants:
        raise NoProductError("No variants found")
    # With several variants, each result links to its own ?variant= URL (SDS has no SKUs,
    # so the URL is the only thing telling them apart).
    multi = variant_urls and len(variants) > 1
    wanted = variant_id(url)
    if wanted:
        variants = [v for v in variants if v["id"] == wanted] or variants
    results = []
    for v in variants:
        results.append({
            "name":         variant_name(title, v["title"]),
            "sku":          v["sku"],
            "price":        v["price"],
            "in_stock":     v["available"],
            "stock_status": "in_stock" if v["available"] else "out_of_stock",
            "source":       "shopify_rest",
            "url":          f"{clean}?variant={v['id']}" if multi and v["id"] else url,
        })
    return results


def _first_choice_result(url, name, sku, credits, available):
    return {
        "name": name, "sku": sku, "price": credits,
        "in_stock": available,
        "stock_status": "unknown" if available is None else ("in_stock" if available else "out_of_stock"),
        "source": "first_choice", "url": url,
    }


def _first_choice_credits(node) -> str:
    # The list puts the label and value in one span. The detail page uses two.
    text = node.get_text(" ", strip=True) if node else ""
    match = re.fullmatch(r"FIRST Choice Credits:\s*(\d+(?:,\d{3})*(?:\.\d+)?)", text, re.IGNORECASE)
    return match[1].replace(",", "") if match else ""


def _first_choice_listing(url: str, soup: BeautifulSoup) -> list[dict]:
    results = []
    host = url_host(url)
    for card in soup.select(".product-item"):
        link = card.select_one(".product-title a[href]")
        if not link or not link["href"]:
            continue
        product_url = urljoin(url, link["href"])
        if url_host(product_url) != host:
            continue
        # Cards omit the FIRST Choice number. Only fc-* handles double as SKUs.
        handle = urlparse(product_url).path.strip("/")
        sku = handle if handle.lower().startswith("fc-") else ""
        picture = card.select_one(".picture")
        available = "stock-zero" not in picture["class"] if picture else None
        credits = _first_choice_credits(card.select_one(".actual-price"))
        results.append(_first_choice_result(product_url, link.get_text(" ", strip=True), sku, credits, available))
    if not results:
        raise NoProductError("No FIRST Choice products found")
    return results


def parse_first_choice(url: str, html: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    if urlparse(url).path.rstrip("/").lower() == "/everything":
        return _first_choice_listing(url, soup)

    title = soup.select_one(".product-name h1")
    sku = soup.select_one(".sku .value")
    if not title or not sku:
        raise NoProductError("FIRST Choice product not found")
    # On-hand stock includes units reserved in other teams' carts.
    stock = soup.select_one(".availability .stock.available .value")
    quantity = stock.get_text(strip=True).replace(",", "") if stock else ""
    available = int(quantity) > 0 if quantity.isdecimal() else None
    if available is None and soup.select_one(".availability .outofstock"):
        available = False
    credits = _first_choice_credits(soup.select_one(".product-price"))
    return [_first_choice_result(url, title.get_text(" ", strip=True), sku.get_text(strip=True), credits, available)]


def _parse_offer(offer: dict) -> tuple:
    availability = offer.get("availability", "")
    if "InStock" in availability:
        return "in_stock", True
    if "OutOfStock" in availability:
        return "out_of_stock", False
    if "PreOrder" in availability:
        return "preorder", False
    return "unknown", None


def parse_json_ld(url, html) -> list[dict]:
    """Parse all product offers from a page via Schema.org JSON-LD."""
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            if not script.string:
                continue
            data = json.loads(script.string)
            items = [data] if isinstance(data, dict) else data
            for item in items:
                if item.get("@type") != "Product":
                    continue
                offers = item.get("offers", {})
                if not isinstance(offers, list):
                    offers = [offers] if offers else []
                results = []
                for offer in offers:
                    if not isinstance(offer, dict):
                        continue
                    stock_status, in_stock = _parse_offer(offer)
                    results.append({
                        "name":         item.get("name", ""),
                        "sku":          offer.get("sku") or item.get("sku", ""),
                        "price":        str(offer.get("price", "")),
                        "in_stock":     in_stock,
                        "stock_status": stock_status,
                        "source":       "json_ld",
                        "url":          offer.get("url") or url,
                    })
                if results:
                    return results
        except json.JSONDecodeError:
            continue
    raise NoProductError("No JSON-LD Product found")
