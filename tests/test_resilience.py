"""What happens when a store rate limits us or is down: cooldowns, stale answers, the catalog crawl."""
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

import requests
from fastapi.testclient import TestClient

import throttle
from rules import build_rules, resolve
from server import create_app
from store import MemoryStore, SqliteStore
from throttle import StoreCoolingDown, Throttle, parse_retry_after
from tools import CachedTool, ErrorText, ShopifyCatalogTool, error_kind

AM = "https://www.andymark.com"
API = f"{AM}/api/2026-07/graphql.json"


def resp(status=200, payload=None, headers=None):
    r = mock.Mock(status_code=status, headers=headers or {})
    r.iter_content.side_effect = lambda *_a, **_k: iter([b""])
    r.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status}", response=r) if status >= 400 else None
    r.json.return_value = payload
    return r


def product(handle, *skus, more=None):
    return {"handle": handle, "title": handle, "variants": {
        "pageInfo": {"hasNextPage": bool(more), "endCursor": more},
        "nodes": [{"sku": s, "title": "Default Title", "availableForSale": True, "price": {"amount": "5.0"}} for s in skus]}}


def page(*products, cursor=None):
    return resp(payload={"data": {"products": {
        "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor}, "nodes": list(products)}}})


def search(*products):
    return resp(payload={"data": {"search": {"nodes": list(products)}}})


class ThrottleTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.t = Throttle(self.store)
        self.t.INTERVAL = 0

    def test_429_stops_requests_until_the_cooldown_ends(self):
        fn = mock.Mock(side_effect=[resp(429, headers={"Retry-After": "120"}), resp()])
        self.assertEqual(self.t.send(fn, API).status_code, 429)
        for url in (API, f"{AM}/products/x.js", "https://andymark.com/products.json"):  # www or not, API or not
            with self.assertRaises(StoreCoolingDown):
                self.t.send(fn, url)
        self.assertEqual(fn.call_count, 1)
        with mock.patch("throttle.time.time", return_value=time.time() + 121):
            self.assertEqual(self.t.send(fn, API).status_code, 200)

    def test_website_429_leaves_the_api_and_other_stores_usable(self):
        fn = mock.Mock(side_effect=[resp(429), resp(), resp()])
        self.t.send(fn, f"{AM}/products/x.js")
        self.assertEqual(self.t.send(fn, API).status_code, 200)
        self.assertEqual(self.t.send(fn, "https://www.gobilda.com/x").status_code, 200)
        with self.assertRaises(StoreCoolingDown):
            self.t.send(fn, f"{AM}/products/y.js")

    def test_backoff_doubles_and_resets_on_success(self):
        now = time.time()
        lane = self.t._host("andymark.com").lanes["api"]
        with mock.patch("throttle.time.time", side_effect=lambda: now):
            for want in (30, 60, 120):
                self.t.send(lambda u: resp(429), API)
                self.assertAlmostEqual(lane.until - now, want)
                now = lane.until + 1
            self.t.send(lambda u: resp(), API)
            self.t.send(lambda u: resp(429), API)
            self.assertAlmostEqual(lane.until - now, 30)

    def test_a_request_already_under_way_does_not_reset_the_backoff(self):
        now = time.time()
        lane = self.t._host("andymark.com").lanes["api"]
        with mock.patch("throttle.time.time", side_effect=lambda: now):
            for want in (30, 60, 120):
                def slow_success(u):
                    self.t.send(lambda u: resp(429), API)  # refused while this one is in flight
                    return resp()
                self.t.send(slow_success, API)
                self.assertAlmostEqual(lane.until - now, want)
                now = lane.until + 1

    def test_cooldown_survives_a_restart(self):
        self.t.send(lambda u: resp(429), API)
        with self.assertRaises(StoreCoolingDown):
            Throttle(self.store).send(mock.Mock(side_effect=AssertionError("sent")), API)

    def test_limits_concurrency_and_spaces_requests(self):
        self.t.INTERVAL = 0.03
        running, peak, starts, lock = 0, 0, [], threading.Lock()

        def fn(url):
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
                starts.append(time.monotonic())
            time.sleep(0.05)
            with lock:
                running -= 1
            return resp()

        threads = [threading.Thread(target=self.t.send, args=(fn, API)) for _ in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertLessEqual(peak, Throttle.CONCURRENCY)
        self.assertGreaterEqual(starts[-1] - starts[0], 0.03 * 5 * 0.8)

    def test_parse_retry_after(self):
        self.assertEqual(parse_retry_after("60"), 60)
        self.assertEqual(parse_retry_after(None), 0)
        self.assertEqual(parse_retry_after("soon"), 0)
        self.assertEqual(parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT"), 0)


class StaleTest(unittest.TestCase):
    def setUp(self):
        self.inner = mock.Mock()
        self.inner.name, self.inner.base = "inner", AM
        self.store = MemoryStore()
        self.tool = CachedTool(self.inner, self.store, ttl=600, miss_ttl=600, max_stale=7 * 86400)

    def put(self, age):
        self.at = time.time() - age
        self.store.put_products(AM, {"A": {"sku": "A", "price": "1.00"}}, self.at)

    def test_fresh_result_is_not_looked_up(self):
        self.put(60)
        r, e = self.tool.search("A")
        self.assertEqual((r["stale"], r["fetched_at"], e), (False, self.at, None))
        self.inner.search.assert_not_called()

    def test_expired_result_is_served_only_when_the_store_fails(self):
        self.put(3600)
        self.inner.search.return_value = (None, ErrorText("HTTP 429", "unavailable"))
        r, e = self.tool.search("A")
        self.assertEqual((r["price"], r["stale"], r["fetched_at"], e), ("1.00", True, self.at, None))
        self.inner.search.return_value = ({"sku": "A", "price": "2.00"}, None)
        r, e = self.tool.search("A")
        self.assertEqual((r["price"], r["stale"]), ("2.00", False))

    def test_too_old_is_an_error(self):
        self.put(8 * 86400)
        self.inner.search.return_value = (None, ErrorText("HTTP 429", "unavailable"))
        self.assertEqual(self.tool.search("A"), (None, "HTTP 429"))

    def test_a_removed_product_never_comes_back(self):
        self.put(3600)
        self.inner.search.return_value = (None, ErrorText("gone", "not_found"))
        self.assertIsNone(self.tool.search("A")[0])
        self.inner.search.return_value = (None, ErrorText("HTTP 503", "unavailable"))
        with mock.patch("tools.time.time", return_value=time.time() + 601):  # the miss has expired
            self.assertEqual(self.tool.search("A"), (None, "HTTP 503"))

    def test_without_max_stale_results_are_plain(self):
        self.put(3600)
        self.inner.search.return_value = (None, ErrorText("HTTP 429", "unavailable"))
        self.assertIsNone(CachedTool(self.inner, self.store, ttl=600).search("A")[0])
        self.assertEqual(CachedTool(self.inner, self.store, ttl=None).search("A")[0], {"sku": "A", "price": "1.00"})

    def test_same_sku_in_two_stores_does_not_mix(self):
        self.put(0)
        other = mock.Mock(base="https://other.example")
        other.name = "other"
        other.search.return_value = ({"sku": "A", "price": "9.00"}, None)
        self.assertEqual(CachedTool(other, self.store, ttl=600).search("A")[0]["price"], "9.00")

    def test_concurrent_lookups_of_one_sku_ask_once(self):
        release = threading.Event()

        def slow(q):
            release.wait(5)
            return {"sku": q}, None

        self.inner.search.side_effect = slow
        out = []
        threads = [threading.Thread(target=lambda: out.append(self.tool.search("Z")[0]["sku"])) for _ in range(8)]
        for t in threads:
            t.start()
        time.sleep(0.1)
        release.set()
        for t in threads:
            t.join()
        self.assertEqual((out, self.inner.search.call_count), (["Z"] * 8, 1))


class CatalogTest(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.tool = ShopifyCatalogTool(AM, self.store)
        p = mock.patch("netguard.http_post")
        self.post = p.start()
        self.addCleanup(p.stop)

    def cursors(self):
        return [c.kwargs["json"]["variables"].get("after") for c in self.post.call_args_list]

    def test_crawls_every_page_once(self):
        self.post.side_effect = [page(product("a", "AM-1"), cursor="c1"), page(product("b", "am-2"))]
        r, e = self.tool.search("AM-2")
        self.assertEqual((r["sku"], r["price"], r["url"]), ("am-2", "5.00", f"{AM}/products/b"))
        self.assertEqual(self.cursors(), [None, "c1"])
        self.assertEqual(error_kind(self.tool.search("AM-3")[1]), "not_found")  # answered from the list
        self.assertEqual(self.post.call_count, 2)
        self.assertIn("AM-1", self.store.get_products(AM, ["AM-1"]))  # a later 429 has something to fall back to

    def test_products_with_many_variants_are_read_to_the_end(self):
        more = resp(payload={"data": {"product": {"variants": product("a", "AM-101")["variants"]}}})
        self.post.side_effect = [page(product("a", "AM-1", more="v1")), more]
        self.assertEqual(self.tool.search("AM-101")[0]["sku"], "AM-101")

    def test_resumes_after_a_failure_and_a_restart(self):
        self.post.side_effect = [page(product("a", "AM-1"), cursor="c1"), resp(429)]
        _, e = self.tool.search("AM-2")
        self.assertEqual(error_kind(e), "unavailable")
        self.assertEqual(error_kind(self.tool.search("AM-2")[1]), "unavailable")  # not retried right away
        self.assertEqual(self.post.call_count, 2)
        restarted = ShopifyCatalogTool(AM, self.store)
        self.post.side_effect = [page(product("b", "AM-2"))]
        with mock.patch("tools.time.time", return_value=time.time() + ShopifyCatalogTool.COOLDOWN + 1):
            restarted.search("AM-2")
        self.assertEqual(self.cursors(), [None, "c1", "c1"])
        self.assertIsNotNone(self.store.get_url(AM, "AM-1"))
        self.assertIsNotNone(self.store.get_url(AM, "AM-2"))

    def test_unwritable_store_does_not_stop_lookups_or_repeat_crawls(self):
        full = sqlite3.OperationalError("database or disk is full")
        self.store.put_products = self.store.put_urls = self.store.put_state = mock.Mock(side_effect=full)
        self.post.side_effect = [page(product("a", "AM-1"), cursor="c1"), page(product("b", "AM-2"))]
        self.assertEqual(self.tool.search("AM-1")[0]["sku"], "AM-1")
        self.assertEqual(error_kind(self.tool.search("AM-9")[1]), "not_found")
        with mock.patch("tools.parse_shopify_rest", return_value=[{"sku": "AM-2", "price": "6.00"}]) as fetch:
            self.assertEqual(self.tool.search("AM-2")[0]["price"], "6.00")  # by URL, for the current price
        fetch.assert_called_once_with(f"{AM}/products/b", variant_urls=False)
        self.assertEqual(self.post.call_count, 2)

    def test_unwritable_store_still_backs_off_after_a_failed_crawl(self):
        self.store.put_state = mock.Mock(side_effect=sqlite3.OperationalError("disk is full"))
        self.post.side_effect = [resp(503)]
        for _ in range(3):
            self.assertEqual(error_kind(self.tool.search("AM-1")[1]), "unavailable")
        self.assertEqual(self.post.call_count, 1)

    def test_unsaved_pages_are_not_recorded_as_crawled(self):
        # Only the page write fails. A saved "complete" would make a restart deny these SKUs.
        self.store.put_products = mock.Mock(side_effect=sqlite3.OperationalError("disk is full"))
        self.post.side_effect = [page(product("a", "AM-1"))]
        self.tool.search("AM-1")
        self.assertIsNone(self.store.get_state(f"catalog:{AM}"))

    def test_unreadable_store_is_not_a_miss(self):
        self.post.side_effect = [page(product("a", "AM-1"))]
        self.tool.search("AM-1")
        self.store.get_url = self.store.get_state = mock.Mock(side_effect=sqlite3.OperationalError("I/O error"))
        self.assertEqual(error_kind(self.tool.search("AM-9")[1]), "unavailable")
        self.assertEqual(self.post.call_count, 1)

    def test_moved_product_is_found_again(self):
        """The search does not know the SKU, and its mapped page is gone since the last crawl."""
        fn, q = resolve("am-1", build_rules(self.store))
        self.post.side_effect = [search(), page(product("old", "AM-1"))]
        self.assertEqual(fn(q)[0]["url"], f"{AM}/products/old")
        self.store.delete_product(AM, "AM-1")
        gone = resp(payload={"data": {"product": None}})
        self.post.side_effect = [gone, search(), page(product("new", "AM-1"))]
        with mock.patch("netguard.http_get", return_value=resp(404)):
            self.assertEqual(fn(q)[0]["url"], f"{AM}/products/new")

    def test_concurrent_callers_fail_fast(self):
        started, release = threading.Event(), threading.Event()

        def slow(*a, **k):
            started.set()
            release.wait(5)
            return page(product("a", "AM-1"))

        self.post.side_effect = slow
        out = []
        t = threading.Thread(target=lambda: out.append(self.tool.search("AM-1")[0]))
        t.start()
        started.wait(5)
        self.assertEqual(error_kind(self.tool.search("AM-1")[1]), "unavailable")
        release.set()
        t.join()
        self.assertEqual(out[0]["sku"], "AM-1")


class ServerTest(unittest.TestCase):
    """Through the API, over SQLite: AndyMark starts answering 429."""

    def test_429_serves_stale_data_and_stops_asking(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(Throttle, "INTERVAL", 0), \
                mock.patch("netguard.http_post") as post, mock.patch("netguard.http_get") as get:
            store = SqliteStore(f"{d}/c.db")
            client = TestClient(create_app(store=store, ttl=600, map_ttl=None, max_stale=7 * 86400))
            post.return_value = search(product("h", "am-1"))
            item = client.get("/api/v1/lookup", params={"q": "am-1"}).json()["items"][0]
            self.assertFalse(item["stale"])
            self.assertRegex(item["fetchedAt"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

            old = time.time() - 3600
            store.put_products(AM, {"AM-1": store.get_products(AM, ["AM-1"])["AM-1"].data}, old)
            post.reset_mock()
            post.return_value = resp(429, headers={"Retry-After": "60"})
            again = client.get("/api/v1/lookup", params={"q": "am-1"}).json()["items"][0]
            self.assertTrue(again["stale"])
            self.assertEqual(again["price"], item["price"])
            self.assertLess(again["fetchedAt"], item["fetchedAt"])
            # One request in all: no search, .js, catalog or retry after the 429.
            r = client.get("/api/v1/lookup", params={"q": "am-2"})
            self.assertEqual((r.status_code, r.json()["error"]["code"]), (503, "upstream_unavailable"))
            self.assertEqual((post.call_count, get.call_count), (1, 0))
            # The unversioned shape has no way to say the data is old, so it reports the failure.
            self.assertEqual(client.get("/lookup", params={"q": "am-1"}).json()[0]["error"], "upstream error")
            store.close()

    def test_unknown_sku_is_searched_once(self):
        with mock.patch.object(Throttle, "INTERVAL", 0), mock.patch("netguard.http_post") as post:
            client = TestClient(create_app(store=MemoryStore(), ttl=600, max_stale=60))
            post.side_effect = [search(), page(product("h", "am-1"))]
            for _ in range(3):
                self.assertEqual(client.get("/api/v1/lookup", params={"q": "am-404"}).status_code, 404)
            self.assertEqual(post.call_count, 2)

    def test_pipe_is_not_throttled_and_keeps_its_output(self):
        self.assertIsNone(throttle._active)
        with mock.patch("netguard.http_post", return_value=search(product("h", "am-1"))):
            fn, q = resolve("am-1", build_rules(MemoryStore(), 600, None))
            self.assertEqual(set(fn(q)[0]), {"name", "sku", "price", "in_stock", "stock_status", "source", "url"})


class FalseMissTest(unittest.TestCase):
    """A page that could not be read must not turn into a remembered "not found"."""

    def test_wcp_handle_failure(self):
        with mock.patch("netguard.http_post", side_effect=[resp(503), search()]), \
                mock.patch("netguard.http_get", return_value=resp(503)):
            fn, q = resolve("WCP-1838", build_rules())
            self.assertEqual(error_kind(fn(q)[1]), "unavailable")

    def test_search_candidate_failure(self):
        listing = mock.Mock(text='<li class="product"><a class="card" href="https://www.gobilda.com/a/">a</a></li>'
                                 '<li class="product"><a class="card" href="https://www.gobilda.com/b/">b</a></li>')
        other = mock.Mock(text='<script type="application/ld+json">{"@type":"Product","name":"N",'
                               '"offers":[{"sku":"9999-0001-0001","price":"1","url":"u"}]}</script>')
        with mock.patch("tools._fetch", side_effect=[listing, requests.Timeout("slow"), other]):
            fn, q = resolve("1000-0001-0001", build_rules())
            self.assertEqual(error_kind(fn(q)[1]), "timeout")

    def check_stale(self, sku, base, mapped=None):
        """An hour-old record; its page times out and the search lists nothing."""
        store = MemoryStore()
        store.put_products(base, {sku: {"sku": sku, "price": "1.00"}}, time.time() - 3600)
        if mapped:
            store.put_urls(base, {sku: mapped})
        with mock.patch("tools._fetch", side_effect=[requests.Timeout("slow"), mock.Mock(text="<html></html>")]) as fetch:
            fn, q = resolve(sku, build_rules(store, 600, None, max_stale=7 * 86400))
            result, _ = fn(q)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual((result["price"], result["stale"]), ("1.00", True))
        self.assertIn(sku, store.get_products(base, [sku]))
        self.assertEqual(store.get_misses(base, [sku]), {})

    def test_direct_page_failure(self):
        self.check_stale("REV-11-2159", "https://www.revrobotics.com")

    def test_mapped_page_failure(self):
        self.check_stale("1000-0001-0001", "https://www.gobilda.com", "https://www.gobilda.com/a/")

    def test_mapped_storefront_page_failure(self):
        store = MemoryStore()
        store.put_urls(AM, {"AM-1": f"{AM}/products/a"})
        store.put_state(f"catalog:{AM}", {"completed_at": time.time()})
        with mock.patch("netguard.http_post", side_effect=[resp(503), search()]), \
                mock.patch("netguard.http_get", return_value=resp(503)), \
                mock.patch.object(ShopifyCatalogTool, "search", return_value=(None, ErrorText("no", "not_found"))):
            fn, q = resolve("am-1", build_rules(store))
            self.assertEqual(error_kind(fn(q)[1]), "unavailable")
