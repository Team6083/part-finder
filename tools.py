from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import requests
from abc import ABC, abstractmethod
from concurrent.futures import Future
from urllib.parse import urlparse, urlunparse
from bs4 import BeautifulSoup

from cache import UrlMap
import netguard
import throttle
from parsers import (
    HEADERS, MAX_BODY_BYTES, FetchError, _check_url, NoProductError, _fetch, read_capped, parse_shopify_rest, parse_json_ld,
    format_price, variant_name, variant_id, storefront_graphql, STOREFRONT_API_VERSION, parse_first_choice,
)
from store import MemoryStore

log = logging.getLogger(__name__)


def mapped_lookup(url_map: UrlMap | None, base: str, sku: str, fetch_match, name: str, on_drop=None):
    """Serve a SKU from its mapped product URL, skipping the search step.

    ``fetch_match(url)`` returns the matching variant dict or None (page loads but has
    no such SKU). The entry is dropped only when the product is really gone: a
    404/410, a page with no product data, or a page without the SKU. Timeouts,
    429s and 5xx keep it, since those say nothing about the mapping. ``on_drop()`` is
    called after an entry is dropped.

    Returns (variant, None), or (None, failure) to search. ``failure`` is the error of a page
    that could not be read: if the search finds nothing either, that is the answer, not "not found".
    """
    url = url_map.get(base, sku) if url_map else None
    if not url:
        return None, None
    try:
        match = fetch_match(url)
    except Exception as e:
        failure = describe(e)
        if failure.kind != "not_found":
            log.debug("%s: mapped URL %s transient failure for %s (%s); keeping entry", name, url, sku, e)
            return None, failure
    else:
        if match:
            log.debug("%s: URL map hit for %s -> %s", name, sku, url)
            return match, None
    log.debug("%s: dropping stale URL map entry for %s", name, sku)
    url_map.delete(base, sku)
    if on_drop:
        on_drop()
    return None, None


class SearchTool(ABC):
    @property
    def name(self) -> str:
        base = getattr(self, "base", "")
        host = urlparse(base).netloc if base else ""
        return f"{type(self).__name__}({host})" if host else type(self).__name__

    @abstractmethod
    def search(self, query: str) -> tuple:
        """Search by SKU. Return (result_dict | None, error_str | None)."""

    def search_url(self, url: str) -> tuple:
        """Search by URL. Return (list[dict] | None, error_str | None)."""
        try:
            r = _fetch(url)
            return parse_json_ld(url, r.text), None
        except Exception as e:
            return None, describe(e)


def normalize_url(url: str) -> str:
    """Cache key for a URL: scheme, lowercase host and path, plus a numeric Shopify
    ``variant`` id if present (no userinfo, other query parameters or fragment)."""
    p = urlparse(url)
    vid = variant_id(url)
    return urlunparse((p.scheme.lower(), p.netloc.rpartition("@")[2].lower(), p.path, "",
                       f"variant={vid}" if vid else "", ""))


def is_miss(error: str | None) -> bool:
    """Whether a tool's error means the item isn't there (vs. a fetch/upstream failure)."""
    low = (error or "").lower()
    return any(s in low for s in ("not found", "no variants", "no json-ld", "mismatch"))


class ErrorText(str):
    """A tool's error message that also says what kind of failure it was (``kind``:
    "not_found", "timeout" or "unavailable")."""
    kind: str | None = None

    def __new__(cls, text: str, kind: str | None = None):
        self = super().__new__(cls, text)
        self.kind = kind
        return self


class CatalogUnavailable(RuntimeError):
    """The catalog cannot be consulted right now, which says nothing about the SKU."""


def describe(e: Exception) -> ErrorText:
    """The error string for a failed fetch, classified by exception type."""
    if isinstance(e, (requests.Timeout, TimeoutError, UpcBudgetExceeded)):
        kind = "timeout"
    elif isinstance(e, NoProductError):
        kind = "not_found"
    elif isinstance(e, requests.HTTPError):
        kind = "not_found" if getattr(e.response, "status_code", None) in (404, 410) else "unavailable"
    else:  # includes GraphQL errors, whose text could otherwise be mistaken for a miss
        kind = "unavailable"
    return ErrorText(str(e), kind)


def error_kind(error: str | None) -> str:
    """"not_found", "timeout" or "unavailable" for a tool's error string."""
    return getattr(error, "kind", None) or ("not_found" if is_miss(error) else "unavailable")


class _SingleFlight:
    """Concurrent calls for one key share a single execution and its outcome."""

    def __init__(self):
        self._lock = threading.Lock()
        self._running: dict[str, Future] = {}

    def run(self, key, fn):
        with self._lock:
            future = self._running.get(key)
            leader = future is None
            if leader:
                future = self._running[key] = Future()
        if not leader:
            return future.result()
        try:
            outcome = fn()
        except BaseException as e:
            future.set_exception(e)
            raise
        else:
            future.set_result(outcome)
            return outcome
        finally:
            with self._lock:
                del self._running[key]


class Pruner:
    """Deletes records too old to be used, at most once an hour. Ages in seconds; None keeps all."""

    EVERY = 3600.0

    def __init__(self, store, product_age: float | None, miss_age: float | None, url_age: float | None):
        self._store = store
        self._ages = (product_age, miss_age, url_age)
        self._next = 0.0
        self._lock = threading.Lock()

    def maybe_prune(self):
        with self._lock:
            if time.monotonic() < self._next:
                return
            self._next = time.monotonic() + self.EVERY
        now = time.time()
        try:
            self._store.prune(*(None if age is None else now - age for age in self._ages))
        except Exception as e:
            log.warning("could not prune the store (%s)", e)


class CachedTool(SearchTool):
    """Decorator: serves a SearchTool's results from a store.Store while they are fresh.

    ``ttl``: how long a result is fresh (None: for ever). ``miss_ttl``: how long a "no such
    product" is remembered, so repeating an unknown query doesn't redo an expensive lookup;
    upstream failures never are. ``max_stale``: when the lookup fails upstream, an expired
    result up to this old is returned instead of the error. With ``max_stale`` set (server
    mode) every result also carries ``fetched_at`` (unix seconds) and ``stale``.

    Entries are kept per store, so two stores using the same SKU format cannot mix.
    """

    def __init__(self, tool: SearchTool, store, ttl: float | None = None,
                 miss_ttl: float | None = None, max_stale: float | None = None, pruner: Pruner | None = None):
        self._tool = tool
        self._store = store
        self._ttl = ttl
        self._miss_ttl = miss_ttl
        self._max_stale = max_stale
        self._pruner = pruner
        base = getattr(tool, "base", None)
        self._ns = base if isinstance(base, str) else tool.name
        self._flight = _SingleFlight()

    @property
    def name(self) -> str:
        return f"Cached[{self._tool.name}]"

    def _read(self, get, key):
        try:
            return get(self._ns, [key]).get(key)
        except Exception as e:
            log.warning("%s: store read failed (%s); treating as a miss", self.name, e)
            return None

    def _write(self, fn, *args):
        try:
            fn(self._ns, *args)
        except Exception as e:
            log.warning("%s: store write failed (%s); continuing", self.name, e)

    def _stamp(self, data, fetched_at, stale=False):
        if self._max_stale is None:
            return data
        if isinstance(data, list):
            return [{**d, "fetched_at": fetched_at, "stale": stale} for d in data]
        return {**data, "fetched_at": fetched_at, "stale": stale}

    def _lookup(self, key, fn):
        known = self._read(self._store.get_products, key)
        age = time.time() - known.fetched_at if known else None
        if known and (self._ttl is None or age <= self._ttl):
            log.debug("%s: cache hit for %s", self.name, key)
            return self._stamp(known.data, known.fetched_at), None
        if self._miss_ttl:
            miss = self._read(self._store.get_misses, key)
            if miss and time.time() - miss.fetched_at <= self._miss_ttl:
                log.debug("%s: cached not-found for %s", self.name, key)
                return None, ErrorText(miss.data, "not_found")

        log.debug("%s: cache miss for %s", self.name, key)
        result, error = fn()
        if result:
            now = time.time()
            self._write(self._store.put_products, {key: result}, now)
            result = self._stamp(result, now)
        elif error_kind(error) == "not_found":
            if self._miss_ttl:
                self._write(self._store.put_misses, {key: str(error)})
            if known:  # the store says it is gone: never offer the old record again
                self._write(self._store.delete_product, key)
        elif known and self._max_stale is not None and age <= self._max_stale:
            log.warning("%s: lookup failed for %s (%s); serving data %.0f min old", self.name, key, error, age / 60)
            return self._stamp(known.data, known.fetched_at, stale=True), None
        if self._pruner:
            self._pruner.maybe_prune()
        return result, error

    def search(self, query):
        return self._flight.run(query, lambda: self._lookup(query, lambda: self._tool.search(query)))

    def search_url(self, url):
        u = normalize_url(url)
        return self._flight.run(u, lambda: self._lookup(u, lambda: self._tool.search_url(u)))


class GenericUrlTool(SearchTool):
    """Fallback for unknown URLs: auto-detect platform."""

    def search(self, query):
        return self.search_url(query)

    def search_url(self, url):
        try:
            r = _fetch(url)
        except Exception as e:
            return None, describe(e)
        html = r.text
        if "cdn.shopify.com" in html or "window.Shopify" in html:
            try:
                results = parse_shopify_rest(url)
                log.debug("%s: Shopify product hit for %s", self.name, url)
                return results, None
            except Exception as e:
                log.debug("%s: Shopify product lookup failed for %s (%s); trying JSON-LD", self.name, url, e)
        try:
            results = parse_json_ld(url, html)
            log.debug("%s: JSON-LD hit for %s", self.name, url)
            return results, None
        except Exception as e:
            return None, describe(e)


class FirstChoiceTool(SearchTool):
    """FIRST Choice by AndyMark publishes credits and availability in the page HTML."""

    base = "https://firstchoicebyandymark.com"

    def search(self, sku):
        results, error = self.search_url(f"{self.base}/{sku.lower()}")
        if error:
            return None, error
        if results[0]["sku"].upper() != sku.upper():
            return None, f"SKU {sku} not found on {self.base}"
        log.debug("%s: direct page hit for %s", self.name, sku)
        return results[0], None

    def search_url(self, url):
        try:
            return parse_first_choice(url, _fetch(url).text), None
        except Exception as e:
            return None, describe(e)


class ShopifyHandleTool(SearchTool):
    """
    Shopify stores where the product handle == SKU (lowercased).
    Looks up /products/{handle} first (``parse_shopify_rest``: Storefront API, then .js);
    falls back to ``fallback`` (e.g. a ShopifyStorefrontTool) when the handle lookup misses.
    Example: WCP  →  /products/wcp-1838
    """

    def __init__(self, store_base_url: str, fallback: SearchTool | None = None):
        self.base = store_base_url
        self._fallback = fallback

    def search(self, sku):
        failure = None
        try:
            variants = parse_shopify_rest(f"{self.base}/products/{sku.lower()}", variant_urls=False)
            match = next((v for v in variants if v["sku"].upper() == sku.upper()), None)
            if match:
                log.debug("%s: handle hit for %s", self.name, sku)
                return match, None
            log.debug("%s: handle has no exact SKU match for %s", self.name, sku)
        except Exception as e:
            log.debug("%s: handle lookup failed for %s (%s)", self.name, sku, e)
            if error_kind(describe(e)) != "not_found":
                failure = describe(e)

        if self._fallback:
            log.debug("%s: falling back to %s", self.name, self._fallback.name)
            result, error = self._fallback.search(sku)
            if result or error_kind(error) != "not_found":
                return result, error
        # The page could not be read, so finding nothing elsewhere does not mean there is no such SKU.
        return None, failure or f"SKU {sku} not found on {self.base}"

    def search_url(self, url):
        try:
            results = parse_shopify_rest(url)
            log.debug("%s: product hit for %s", self.name, url)
            return results, None
        except Exception as e:
            return None, describe(e)


def storefront_result(base: str, product: dict, v: dict) -> dict:
    """A result from a Storefront API product and one of its variants."""
    available = bool(v.get("availableForSale"))
    return {
        "name":         variant_name(product["title"], v.get("title", "")),
        "sku":          v["sku"],
        "price":        format_price(v["price"]["amount"]),
        "in_stock":     available,
        "stock_status": "in_stock" if available else "out_of_stock",
        "source":       "shopify_storefront",
        "url":          f"{base}/products/{product['handle']}",
    }


class ShopifyStorefrontTool(SearchTool):
    """
    Shopify stores queried through the unauthenticated Storefront GraphQL API.
    SKU lookups use full-text ``search`` and require an exact SKU match on a
    variant (never the first hit). URL lookups use ``parse_shopify_rest`` (Storefront
    ``product(handle:)``, then the product's .js endpoint).
    A SKU the search does not find is delegated to ``fallback`` (the catalog) when provided. An
    API failure is not: the fallback uses the same API, and after a 429 more requests only
    make it worse.
    Example: AndyMark, ThriftyBot, CTRE
    """

    SEARCH_QUERY = """
    query ($q: String!) {
      search(first: 5, query: $q, types: PRODUCT) {
        nodes {
          ... on Product {
            handle
            title
            variants(first: 100) {
              pageInfo { hasNextPage endCursor }
              nodes { sku title availableForSale price { amount } }
            }
          }
        }
      }
    }
    """

    VARIANTS_QUERY = """
    query ($handle: String!, $after: String) {
      product(handle: $handle) {
        variants(first: 100, after: $after) {
          pageInfo { hasNextPage endCursor }
          nodes { sku title availableForSale price { amount } }
        }
      }
    }
    """

    def __init__(self, store_base_url: str, fallback: ShopifyCatalogTool | None = None,
                 api_version: str = STOREFRONT_API_VERSION, url_map: UrlMap | None = None):
        self.base = store_base_url
        self._fallback = fallback
        self._url_map = url_map
        self._api_version = api_version

    def _graphql(self, query: str, variables: dict) -> dict:
        return storefront_graphql(self.base, query, variables, self._api_version)

    @staticmethod
    def _find_variant(nodes, sku):
        return next((v for v in nodes if (v.get("sku") or "").upper() == sku.upper()), None)

    def _lookup(self, sku):
        """Return a result dict or None. Raises on API failure."""
        data = self._graphql(self.SEARCH_QUERY, {"q": sku})
        products = [p for p in data["search"]["nodes"] if p]
        for p in products:
            variants = p["variants"]
            match = self._find_variant(variants["nodes"], sku)
            if match:
                return storefront_result(self.base, p, match)
        # No match on the first page of any hit: walk further variant pages.
        for p in products:
            variants = p["variants"]
            while variants["pageInfo"]["hasNextPage"]:
                log.warning("%s has more than 100 variants; paginating", p["handle"])
                d = self._graphql(self.VARIANTS_QUERY, {
                    "handle": p["handle"],
                    "after": variants["pageInfo"]["endCursor"],
                })
                variants = d["product"]["variants"]
                match = self._find_variant(variants["nodes"], sku)
                if match:
                    return storefront_result(self.base, p, match)
        return None

    def _from_mapped_url(self, sku):
        def fetch_match(url):
            return next((v for v in parse_shopify_rest(url, variant_urls=False)
                         if v["sku"].upper() == sku.upper()), None)
        # The catalog that listed a dropped URL is out of date: it must not vouch for the SKU's absence.
        match, failure = mapped_lookup(self._url_map, self.base, sku, fetch_match, self.name,
                                       on_drop=self._fallback.invalidate if self._fallback else None)
        # Same source as a fresh search, so output doesn't change when the result cache expires.
        return ({**match, "source": "shopify_storefront"} if match else None), failure

    def search(self, sku):
        mapped, failure = self._from_mapped_url(sku)
        if mapped:
            return mapped, None
        try:
            result = self._lookup(sku)
            if result:
                log.debug("%s: Storefront search hit for %s", self.name, sku)
                if self._url_map:
                    self._url_map.set(self.base, sku, result["url"])
                return result, None
            reason = f"SKU {sku} not found on {self.base}"
            log.debug("%s: Storefront search has no exact SKU match for %s", self.name, sku)
        except Exception as e:
            log.warning("Storefront search failed for %s: %s", sku, e)
            return None, describe(e)
        if self._fallback:
            log.debug("%s: falling back to %s", self.name, self._fallback.name)
            result, reason = self._fallback.search(sku)
            if result or error_kind(reason) != "not_found":
                return result, reason
        return None, failure or reason

    def search_url(self, url):
        try:
            results = parse_shopify_rest(url)
            log.debug("%s: product hit for %s", self.name, url)
            return results, None
        except Exception as e:
            log.debug("%s: product lookup failed for %s (%s)", self.name, url, e)
            return None, describe(e)


class ShopifyCatalogTool:
    """
    A Shopify store's full SKU list, for SKUs its search does not index (AndyMark's configurable
    products). Not a tool of its own: the fallback of ShopifyStorefrontTool.

    Listing is through the Storefront API, 250 products a request; the website's
    /products.json is rate limited from the first request. Every page is saved to the store as it
    arrives (SKU -> URL, and the price and stock seen), together with the cursor, so an
    interrupted crawl continues where it stopped, even after a restart. A finished list answers
    for INDEX_TTL before a SKU missing from it causes another crawl.

    What this process crawled is also kept in memory, so lookups work when the store cannot be
    written. The crawl state then stays in memory too: saved, it would claim SKUs that are not there.
    """

    PAGE_QUERY = """
    query ($after: String) {
      products(first: 250, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          handle
          title
          variants(first: 100) {
            pageInfo { hasNextPage endCursor }
            nodes { sku title availableForSale price { amount } }
          }
        }
      }
    }
    """

    INDEX_TTL = 24 * 3600.0
    RESUME_WITHIN = 3600.0     # an older cursor is not worth trusting; start again
    COOLDOWN = 300.0           # after a failed crawl; doubles on each further failure
    MAX_COOLDOWN = 3600.0
    MAX_PAGES = 200

    def __init__(self, store_base_url: str, store=None, url_ttl: float | None = None,
                 api_version: str = STOREFRONT_API_VERSION):
        self.base = store_base_url
        self._store = store or MemoryStore()
        self._url_ttl = url_ttl
        # A complete list must not outlive the URLs it consists of.
        self._index_ttl = self.INDEX_TTL if url_ttl is None else min(self.INDEX_TTL, url_ttl)
        self._api_version = api_version
        self._lock = threading.Lock()
        self._recent: dict[str, tuple[dict, float]] = {}  # SKU -> (result, fetched_at)
        self._recent_saved = True   # everything in _recent is in the store
        self._state: dict = {}      # last known crawl state
        self._state_saved = True

    @property
    def name(self) -> str:
        return f"{type(self).__name__}({urlparse(self.base).netloc})"

    @property
    def _state_key(self):
        return f"catalog:{self.base}"

    def _graphql(self, query, variables):
        return storefront_graphql(self.base, query, variables, self._api_version)

    def _get_state(self) -> dict:
        if self._state_saved:  # otherwise memory is newer
            try:
                self._state = self._store.get_state(self._state_key) or {}
            except Exception as e:
                log.warning("%s: cannot read the crawl state (%s); using the last known", self.name, e)
        return self._state

    def _put_state(self, state: dict) -> None:
        self._state, self._state_saved = state, False
        if not self._recent_saved:
            return
        try:
            self._store.put_state(self._state_key, state)
            self._state_saved = True
        except Exception as e:
            log.warning("%s: cannot save the crawl state (%s); keeping it in memory", self.name, e)

    def invalidate(self) -> None:
        """The list turned out to be out of date: crawl again before the next "not found"."""
        state = self._get_state()
        if state.get("completed_at"):
            self._put_state({k: v for k, v in state.items() if k != "completed_at"})

    def _save(self, products) -> int:
        found = {}
        for p in products:
            variants = p["variants"]
            while True:
                for v in variants["nodes"]:
                    if v.get("sku"):
                        found[v["sku"].upper()] = storefront_result(self.base, p, v)
                if not variants["pageInfo"]["hasNextPage"]:
                    break
                more = self._graphql(ShopifyStorefrontTool.VARIANTS_QUERY, {
                    "handle": p["handle"], "after": variants["pageInfo"]["endCursor"]})["product"]
                if more is None:  # removed while we were listing
                    break
                variants = more["variants"]
        now = time.time()
        self._recent.update({sku: (r, now) for sku, r in found.items()})
        try:
            self._store.put_products(self.base, found, now)
            self._store.put_urls(self.base, {sku: r["url"] for sku, r in found.items()})
        except Exception as e:
            self._recent_saved = False
            log.warning("%s: cannot save a catalog page (%s); keeping it in memory", self.name, e)
        return len(found)

    def _crawl(self, state):
        now = time.time()
        if state.get("cursor") and now - state.get("progress_at", 0) <= self.RESUME_WITHIN:
            cursor = state["cursor"]
            log.info("%s: resuming the catalog crawl", self.name)
        else:
            cursor = None
            self._recent, self._recent_saved = {}, True
        try:
            for _ in range(self.MAX_PAGES):
                page = self._graphql(self.PAGE_QUERY, {"after": cursor})["products"]
                count = self._save(page["nodes"])
                log.debug("%s: catalog page with %d SKUs", self.name, count)
                if not page["pageInfo"]["hasNextPage"]:
                    break
                cursor = page["pageInfo"]["endCursor"]
                self._put_state({**state, "cursor": cursor, "progress_at": time.time()})
            else:
                raise RuntimeError(f"catalog has more than {self.MAX_PAGES} pages")
        except Exception:
            failures = state.get("failures", 0) + 1
            wait = min(self.COOLDOWN * 2 ** min(failures - 1, 10), self.MAX_COOLDOWN)
            self._put_state({
                **state, "cursor": cursor, "progress_at": time.time(),
                "failures": failures, "retry_at": time.time() + wait})
            raise
        self._put_state({"completed_at": time.time()})
        log.info("%s: catalog crawl finished", self.name)

    def _ensure(self):
        """Crawl in one thread if the list is missing or old; concurrent callers fail fast."""
        def complete(state):
            return time.time() - state.get("completed_at", 0) <= self._index_ttl

        if complete(self._get_state()):
            return
        if not self._lock.acquire(blocking=False):
            raise CatalogUnavailable("catalog crawl in progress")
        try:
            state = self._get_state()
            if complete(state):
                return
            if time.time() < state.get("retry_at", 0):
                raise CatalogUnavailable("catalog crawl failed recently; not retrying yet")
            self._crawl(state)
        finally:
            self._lock.release()

    def search(self, sku):
        """The product as of the last crawl if that has only just run, else its URL's current data."""
        started = time.time()
        try:
            self._ensure()
            result, fetched_at = self._recent.get(sku.upper(), (None, 0))
            if fetched_at < started:
                if result:
                    url = result["url"]
                else:
                    record = self._store.get_url(self.base, sku.upper())
                    if record is None or (self._url_ttl is not None and started - record.fetched_at > self._url_ttl):
                        return None, ErrorText(f"SKU {sku} not found in catalog of {self.base}", "not_found")
                    url = record.data
                result = next((v for v in parse_shopify_rest(url, variant_urls=False)
                               if v["sku"].upper() == sku.upper()), None)
                if result is None:
                    return None, ErrorText(f"SKU {sku} not found on {url}", "not_found")
                result = {**result, "source": "shopify_storefront"}
        except Exception as e:
            return None, describe(e)
        log.debug("%s: catalog hit for %s", self.name, sku)
        return result, None


class JsonLdHandleTool(SearchTool):
    """
    Stores where the product URL is predictable from the SKU
    and data comes from JSON-LD on the page.
    Example: REV Robotics  →  /rev-11-2159/
    """

    def __init__(self, store_base_url: str, url_fn=None):
        self.base = store_base_url
        self._url_fn = url_fn or (lambda sku: f"{store_base_url}/{sku.lower()}/")

    def search(self, sku):
        url = self._url_fn(sku)
        try:
            r = _fetch(url)
            results = parse_json_ld(url, r.text)
            match = next((v for v in results if v["sku"].upper() == sku.upper()), results[0])
            log.debug("%s: JSON-LD hit for %s at %s", self.name, sku, url)
            return match, None
        except Exception as e:
            return None, describe(e)


class BigCommerceSearchTool(SearchTool):
    """
    BigCommerce stores where SKU != URL handle.
    Searches via /search.php, takes the first results, parses JSON-LD.
    Pages whose JSON-LD only has a price range (variants chosen via product
    options, e.g. REV Robotics) are resolved through the product-attributes API.
    Example: goBILDA, REV Robotics
    """

    MAX_SEARCH_CANDIDATES = 3
    MAX_VARIANTS = 24

    def __init__(self, store_base_url: str, url_map: UrlMap | None = None, url_fn=None):
        self.base = store_base_url
        self._url_map = url_map
        # Optional SKU -> product URL guess, tried before searching (REV single products: /rev-11-2159/).
        self._url_fn = url_fn

    @staticmethod
    def _options(html):
        """(product_id, name, [(attribute_id, value_id, label)]) for option-based variants."""
        soup = BeautifulSoup(html, "html.parser")
        pid = soup.select_one("input[name=product_id]")
        h1 = soup.select_one("h1")
        options = []
        for label in soup.select("label[data-product-attribute-value]"):
            m = re.match(r"attribute_\w+?_(\d+)_(\d+)$", label.get("for", ""))
            if m:
                options.append((m[1], m[2], label.get_text(" ", strip=True)))
        for sel in soup.select("select[name^='attribute[']"):
            attr = re.search(r"\[(\d+)\]", sel["name"])
            for opt in sel.select("option[value]"):
                if attr and opt["value"]:
                    options.append((attr[1], opt["value"], opt.get_text(" ", strip=True)))
        return (pid.get("value") if pid else None,
                h1.get_text(strip=True) if h1 else "", options)

    @staticmethod
    def _label_sku(label):
        """SKU in parentheses anywhere in an option label: "Kit (REV-21-2108)" or "(REV-21-2809) Shaft"."""
        m = re.search(r"\(([A-Za-z]{2,}-\d[\w-]*)\)", label)
        return m[1] if m else None

    @staticmethod
    def _page_attributes(html):
        """The page's ``BCData.product_attributes`` (sku, upc, ... of the default variant), or {}."""
        m = re.search(r"var\s+BCData\s*=\s*", html)
        if not m:
            return {}
        try:
            data, _ = json.JSONDecoder().raw_decode(html, m.end())
        except ValueError:
            return {}
        attrs = data.get("product_attributes") if isinstance(data, dict) else None
        return attrs if isinstance(attrs, dict) else {}

    def _variant(self, url, pid, name, attr, value, label, upc=None):
        endpoint = f"{self.base}/remote/v1/product-attributes/{pid}"
        _check_url(endpoint)
        r = throttle.send(netguard.http_post, endpoint, headers=HEADERS, timeout=10, allow_redirects=False, stream=True,
                          data={"action": "add", "product_id": pid, "qty[]": 1,
                                f"attribute[{attr}]": value})
        if 300 <= r.status_code < 400:
            r.close()
            raise FetchError(f"unexpected redirect from {endpoint}")
        r.raise_for_status()
        read_capped(r, MAX_BODY_BYTES)
        data = r.json().get("data")
        # An unknown or partial selection comes back 200 with sku None (or data []): not a variant.
        label_sku = self._label_sku(label)
        if not isinstance(data, dict) or not data.get("sku") or \
                (label_sku and data["sku"].upper() != label_sku.upper()):
            return None
        if upc is not None and not same_upc(data.get("upc"), upc):
            return None
        price = ((data.get("price") or {}).get("without_tax") or {}).get("value", "")
        in_stock = bool(data.get("instock")) and data.get("purchasable", True) is not False
        return {
            "name":         f"{name} - {label}" if name else label,
            "sku":          data["sku"],
            "price":        format_price(price) if price != "" else "",
            "in_stock":     in_stock,
            "stock_status": "in_stock" if in_stock else "out_of_stock",
            "source":       "bigcommerce_variant",
            "url":          url,
        }

    def _variants(self, url, html, sku=None, upc=None, deadline=None):
        """Variants of an option-based product page; only the one matching sku or upc if given.

        Only options whose label carries a SKU are queried. With a sku, errors propagate so the
        caller can tell a transient failure from a missing SKU; when listing a page, a failing
        option is skipped. A upc queries the options in turn and stops at the first whose UPC
        matches; a failing option is skipped, and the error is raised only if nothing matched.
        Past ``deadline`` (time.monotonic()) no further option is queried: UpcBudgetExceeded.
        """
        pid, name, options = self._options(html)
        if not pid or not pid.isdigit():
            return []
        labelled = [(a, v, l, self._label_sku(l)) for a, v, l in options]
        labelled = [o for o in labelled if o[3]]
        if sku:
            want = sku.upper()
            exact = [o for o in labelled if o[3].upper() == want]
            # Multi-packs are listed as REV-21-2003-PK10; fall back to them only when no exact match.
            labelled = exact or [o for o in labelled if o[3].upper().startswith(want + "-PK")]
        if len(labelled) > self.MAX_VARIANTS:
            log.warning("%s: %s lists %d variants; showing the first %d",
                        self.name, url, len(labelled), self.MAX_VARIANTS)
            labelled = labelled[:self.MAX_VARIANTS]
        out, failure = [], None
        for attr, value, label, _ in labelled:
            check_deadline(deadline)
            try:
                variant = self._variant(url, pid, name, attr, value, label, upc)
            except Exception as e:
                if sku:
                    raise
                failure = e
                log.debug("%s: skipping option %s on %s (%s)", self.name, label, url, e)
                continue
            if variant:
                out.append(variant)
                if upc:
                    break
        if upc and not out and failure:
            raise failure
        return out

    def _product_by_upc(self, product_url, upc, deadline=None):
        """Fetch a product page and return the variant whose UPC is upc, or None."""
        check_deadline(deadline)
        r = _fetch(product_url)
        try:
            results = parse_json_ld(product_url, r.text)
        except NoProductError:
            results = []
        attrs = self._page_attributes(r.text)
        page_match = same_upc(attrs.get("upc"), upc)
        if page_match and attrs.get("sku"):
            page_sku = str(attrs["sku"]).upper()
            match = next((v for v in results if str(v["sku"]).upper() == page_sku), None)
            if match:
                return match
        # Option-based page: each variant has its own UPC, only reachable per option.
        variants = self._variants(product_url, r.text, upc=upc, deadline=deadline)
        if variants:
            return variants[0]
        # The page's UPC matched but BCData names no SKU. Trust the single JSON-LD entry only
        # if it is a real SKU or the page has no options; otherwise it is the base product
        # (REV option pages list the numeric product id), not the barcode's variant. When
        # BCData does name a SKU that the JSON-LD lacks, the JSON-LD shows another variant.
        if page_match and not attrs.get("sku") and len(results) == 1:
            only_sku = str(results[0]["sku"])
            if (only_sku and not only_sku.isdigit()) or not self._options(r.text)[2]:
                return results[0]
        if not results and not attrs:
            raise NoProductError("No JSON-LD Product found")
        return None

    def _product(self, product_url, sku):
        """Fetch a product page and return the variant matching sku, or None."""
        r = _fetch(product_url)
        try:
            results = parse_json_ld(product_url, r.text)
        except NoProductError:
            results = []
        match = next((v for v in results if str(v["sku"]).upper() == sku.upper()), None)
        if match:
            return match
        variants = self._variants(product_url, r.text, sku)
        if variants:
            return variants[0]
        # Multi-packs are listed as REV-11-1228-PK10; same fallback as for option labels.
        pack = next((v for v in results if str(v["sku"]).upper().startswith(sku.upper() + "-PK")), None)
        if pack:
            return pack
        if not results:
            raise NoProductError("No JSON-LD Product found")
        return None

    def search_url(self, url):
        try:
            r = _fetch(url)
            try:
                results = parse_json_ld(url, r.text)
            except NoProductError:
                results = []
            _, _, options = self._options(r.text)
            label_skus = {(self._label_sku(l) or "").upper() for _, _, l in options} - {""}
            # No real SKU in the JSON-LD (BigCommerce's bare product id, or none): the variants are
            # only reachable per option. A real SKU that is itself one of the options means the
            # JSON-LD only shows the default variant. A real SKU the options don't list means the
            # options are add-ons (e.g. REV-11-2158's data port cover), not variants of this page.
            if options and all(not str(v["sku"]) or str(v["sku"]).isdigit()
                               or str(v["sku"]).upper() in label_skus for v in results):
                variants = self._variants(url, r.text)
                if variants:
                    return variants, None
            if not results:
                raise NoProductError("No JSON-LD Product found")
            return results, None
        except Exception as e:
            return None, describe(e)

    def search(self, sku):
        direct = self._url_fn(sku) if self._url_fn else None
        return self._find(sku, "SKU", sku, lambda url: self._product(url, sku), direct)

    def search_upc(self, upc, deadline=None):
        """Look up a UPC (as normalized by normalize_upc) via the store search.

        ``deadline`` (time.monotonic()) stops further requests once passed."""
        try:
            check_deadline(deadline)
        except UpcBudgetExceeded as e:
            return None, describe(e)
        return self._find(upc, "UPC", f"UPC:{upc}",
                          lambda url: self._product_by_upc(url, upc, deadline), deadline=deadline)

    def _find(self, query, kind, map_key, product_match, direct_url=None, deadline=None):
        """URL map, then the direct page guess, then the store search for ``query``.

        ``product_match(url)`` returns the matching variant on a product page or None.
        ``kind`` ("SKU" / "UPC") names the query in error messages; ``map_key`` keys the URL map entry.
        """
        # ``failure``: the error of a page that could not be read. It might have been the match, so
        # if nothing else matches, that is the answer rather than "not found".
        mapped, failure = mapped_lookup(self._url_map, self.base, map_key, product_match, self.name)
        if mapped:
            return mapped, None

        if direct_url:
            try:
                match = product_match(direct_url)
                if match:
                    log.debug("%s: direct page hit for %s", self.name, query)
                    return match, None
            except Exception as e:
                log.debug("%s: no direct page for %s (%s); searching", self.name, query, e)
                if error_kind(describe(e)) != "not_found":
                    failure = describe(e)

        try:
            check_deadline(deadline)
            r = _fetch(f"{self.base}/search.php?search_query={query}")
        except Exception as e:
            return None, describe(e)

        # goBILDA links the card itself; REV links the figure inside it.
        cards = BeautifulSoup(r.text, "html.parser").select("li.product a.card, li.product .card-figure a[href]")
        if not cards:
            return None, failure or f"{kind} {query} not found on {self.base}"

        seen = []
        for card in cards:
            product_url = card["href"].split("?")[0]
            if product_url not in seen:
                seen.append(product_url)
        for product_url in seen[:self.MAX_SEARCH_CANDIDATES]:
            log.debug("%s: search page candidate %s", self.name, product_url)
            try:
                match = product_match(product_url)
            except UpcBudgetExceeded as e:
                return None, describe(e)
            except Exception as e:
                if error_kind(describe(e)) != "not_found":
                    failure = describe(e)
                continue
            if match:
                log.debug("%s: search page hit for %s", self.name, query)
                if self._url_map:
                    self._url_map.set(self.base, map_key, product_url)
                return match, None
        return None, failure or f"{kind} mismatch: {query} not found in search results"


class UpcBudgetExceeded(RuntimeError):
    """A UPC lookup used up its time budget before finding a match."""


def check_deadline(deadline) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise UpcBudgetExceeded("UPC lookup time budget exceeded")


def normalize_upc(code: str) -> str:
    """Digits of a UPC-A / EAN-13 / GTIN-14, with zero padding beyond 12 digits removed.

    "0722787604379" and "00722787604379" both become "722787604379", the form stores search by.
    """
    digits = re.sub(r"\D", "", code)
    while len(digits) > 12 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def same_upc(a, b) -> bool:
    """Whether two barcodes are the same GTIN, ignoring leading zero padding."""
    if not a or not b:
        return False
    a, b = normalize_upc(str(a)), normalize_upc(str(b))
    return bool(a) and a == b


class UpcTool(SearchTool):
    """UPC / EAN barcode lookup across stores that expose one (``search_upc``).

    Stores are tried in order and the first exact UPC match wins. A miss everywhere
    reports "not found"; if any store failed (timeout, 5xx) that error is reported
    instead, since the product may be on that store.

    One lookup may probe several candidate pages and every option on them, so it gets a
    time budget (``budget`` seconds, default 30; the server sets it from UPC_BUDGET). Once it is
    spent no new request starts; a request already in flight still runs to its own timeout.
    """

    DEFAULT_BUDGET = 30.0

    def __init__(self, stores, budget: float | None = None):
        self._stores = list(stores)
        if budget is None:
            budget = self.DEFAULT_BUDGET
        if not math.isfinite(budget) or budget <= 0:
            raise ValueError(f"UPC lookup budget must be a positive number of seconds, got {budget!r}")
        self._budget = budget

    @property
    def name(self) -> str:
        return f"UpcTool[{', '.join(s.name for s in self._stores)}]"

    def search(self, code):
        upc = normalize_upc(code)
        deadline = time.monotonic() + self._budget
        failures, kinds = [], []
        for store in self._stores:
            result, err = store.search_upc(upc, deadline)
            if result:
                log.debug("%s: UPC %s found by %s", self.name, upc, store.name)
                return result, None
            if err and error_kind(err) != "not_found":
                failures.append(f"{store.name}: {err}")
                kinds.append(error_kind(err))
        if failures:
            all_timeouts = all(k == "timeout" for k in kinds)
            return None, ErrorText("; ".join(failures), "timeout" if all_timeouts else "unavailable")
        return None, f"UPC {upc} not found"

    def search_url(self, url):
        return None, "UPC lookup does not take URLs"
