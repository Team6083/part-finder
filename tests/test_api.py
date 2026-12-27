"""The HTTP contract: /api/v1 shapes and errors, cross-cutting headers, limits, the unversioned
/lookup kept as it was, and the request metrics and access log. No network: lookups are mocked."""
import json
import logging
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

import requests
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

import logging_setup
from store import MemoryStore
from errors import MAX_BODY_BYTES
from parsers import set_allowed_hosts
from rules import UnsupportedInput
from server import create_app
from tools import ErrorText

ROOT = Path(__file__).resolve().parent.parent

HIT = {"name": "IP10 Torx Plus Bits", "sku": "WCP-1838", "price": "9.99", "in_stock": True,
       "stock_status": "in_stock", "source": "shopify_rest", "url": "https://wcproducts.com/products/wcp-1838"}


def fake_resolve(result=None, error=None, exc=None):
    def search(query):
        if exc:
            raise exc
        return result, error
    return mock.patch("server.resolve", return_value=(search, "x"))


class ApiTestCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(set_allowed_hosts, None)
        self.client = TestClient(create_app(app_version="1.2.3", app_commit="abc1234"), raise_server_exceptions=False)

    def assertError(self, r, status, code):
        self.assertEqual(r.status_code, status, r.text)
        body = r.json()
        self.assertEqual(set(body), {"error"})
        self.assertEqual(set(body["error"]), {"code", "message", "details"})
        self.assertEqual(body["error"]["code"], code)
        return body["error"]


class V1LookupTest(ApiTestCase):
    def test_get_success_is_camel_case_items(self):
        with fake_resolve(result=HIT):
            r = self.client.get("/api/v1/lookup", params={"q": "WCP-1838"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"items": [{
            "query": "WCP-1838", "status": "ok", "name": "IP10 Torx Plus Bits", "sku": "WCP-1838", "price": "9.99",
            "inStock": True, "stockStatus": "in_stock", "source": "shopify_rest",
            "url": "https://wcproducts.com/products/wcp-1838", "fetchedAt": None, "stale": False, "error": None}]})

    def test_get_url_returns_every_variant(self):
        with fake_resolve(result=[HIT, {**HIT, "sku": "WCP-1839"}]):
            items = self.client.get("/api/v1/lookup", params={"q": "https://wcproducts.com/products/x"}).json()["items"]
        self.assertEqual([i["sku"] for i in items], ["WCP-1838", "WCP-1839"])
        self.assertEqual({i["query"] for i in items}, {"https://wcproducts.com/products/x"})

    def test_get_unsupported_input_is_400_on_q(self):
        e = self.assertError(self.client.get("/api/v1/lookup", params={"q": "https://evil.example/"}), 400, "invalid_request")
        self.assertEqual(e["details"]["fields"], [{"field": "q", "code": "invalid", "message": "Unsupported input."}])

    def test_get_missing_and_too_long_q(self):
        e = self.assertError(self.client.get("/api/v1/lookup"), 400, "invalid_request")
        self.assertEqual([(f["field"], f["code"]) for f in e["details"]["fields"]], [("q", "required")])
        e = self.assertError(self.client.get("/api/v1/lookup", params={"q": "a" * 2049}), 400, "invalid_request")
        self.assertEqual([(f["field"], f["code"]) for f in e["details"]["fields"]], [("q", "too_long")])

    def test_get_failure_classes(self):
        cases = [
            (dict(error="SKU WCP-1 not found on https://x"), 404, "not_found"),
            (dict(error=ErrorText("HTTP 404", "not_found")), 404, "not_found"),
            (dict(error=ErrorText("Read timed out", "timeout")), 504, "upstream_timeout"),
            (dict(error=ErrorText("HTTP 503", "unavailable")), 503, "upstream_unavailable"),
            (dict(error="something odd"), 503, "upstream_unavailable"),
            (dict(exc=RuntimeError("secret internal detail")), 500, "internal_error"),
        ]
        for kwargs, status, code in cases:
            with self.subTest(code=code, kwargs=kwargs), fake_resolve(**kwargs):
                r = self.client.get("/api/v1/lookup", params={"q": "WCP-1"})
                self.assertError(r, status, code)
                self.assertNotIn("secret", r.text)

    def test_upstream_text_never_reaches_the_client(self):
        with fake_resolve(error=ErrorText("HTTPSConnectionPool(host='db.internal', port=6379): refused", "unavailable")):
            r = self.client.get("/api/v1/lookup", params={"q": "WCP-1"})
        self.assertNotIn("internal", r.text)
        self.assertNotIn("6379", r.text)

    def test_real_exception_types_are_classified(self):
        for exc, status in ((requests.ConnectTimeout("t"), 504), (requests.ReadTimeout("t"), 504),
                            (requests.ConnectionError("c"), 503)):
            with self.subTest(exc=type(exc).__name__), mock.patch("netguard.http_get", side_effect=exc):
                self.assertEqual(self.client.get("/api/v1/lookup", params={"q": "REV-11-2159"}).status_code, status)


class V1BatchTest(ApiTestCase):
    def test_batch_is_200_with_per_item_errors(self):
        def resolve(q, rules, allow_generic=False):
            if q == "WCP-1838":
                return (lambda _q: (HIT, None)), q
            if q == "WCP-404":
                return (lambda _q: (None, "SKU WCP-404 not found on https://x")), q
            if q == "WCP-slow":
                return (lambda _q: (None, ErrorText("Read timed out", "timeout"))), q
            raise UnsupportedInput(q)

        with mock.patch("server.resolve", side_effect=resolve):
            r = self.client.post("/api/v1/lookup", json={"queries": ["WCP-1838", "WCP-404", "WCP-slow", "nonsense"]})
        self.assertEqual(r.status_code, 200)
        items = r.json()["items"]
        self.assertEqual([i["query"] for i in items], ["WCP-1838", "WCP-404", "WCP-slow", "nonsense"])
        self.assertEqual([i["status"] for i in items], ["ok", "error", "error", "error"])
        self.assertIsNone(items[0]["error"])
        self.assertEqual([i["error"]["code"] for i in items[1:]], ["not_found", "upstream_timeout", "invalid_request"])
        self.assertEqual(items[1]["error"], {"code": "not_found", "message": "not found"})
        self.assertEqual(items[1]["inStock"], None)

    def test_batch_all_failing_is_still_200(self):
        r = self.client.post("/api/v1/lookup", json={"queries": ["nonsense", "other"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual({i["status"] for i in r.json()["items"]}, {"error"})

    def test_empty_batch(self):
        self.assertEqual(self.client.post("/api/v1/lookup", json={"queries": []}).json(), {"items": []})

    def test_validation_paths(self):
        e = self.assertError(self.client.post("/api/v1/lookup", json={"queries": ["ok", "a" * 2049, 5]}), 400, "invalid_request")
        self.assertEqual([(f["field"], f["code"]) for f in e["details"]["fields"]],
                         [("queries[1]", "too_long"), ("queries[2]", "invalid")])
        e = self.assertError(self.client.post("/api/v1/lookup", json={}), 400, "invalid_request")
        self.assertEqual([(f["field"], f["code"]) for f in e["details"]["fields"]], [("queries", "required")])

    def test_unknown_body_field(self):
        e = self.assertError(self.client.post("/api/v1/lookup", json={"queries": [], "extra": 1}), 400, "invalid_request")
        self.assertEqual([(f["field"], f["code"]) for f in e["details"]["fields"]], [("extra", "unknown_field")])

    def test_invalid_json_and_wrong_type(self):
        e = self.assertError(self.client.post("/api/v1/lookup", content=b"{nope", headers={"Content-Type": "application/json"}),
                             400, "invalid_request")
        self.assertEqual(e["details"]["fields"][0]["field"], "body")
        self.assertError(self.client.post("/api/v1/lookup", json=["a"]), 400, "invalid_request")

    def test_validation_errors_do_not_echo_input(self):
        r = self.client.post("/api/v1/lookup", json={"queries": ["a" * 2049], "extra": "s3cret-value"})
        self.assertNotIn("s3cret", r.text)
        self.assertNotIn("aaaa", r.text)

    def test_batch_limit(self):
        client = TestClient(create_app(max_batch=2))
        e = self.assertError(client.post("/api/v1/lookup", json={"queries": ["a"] * 3}), 400, "invalid_request")
        self.assertEqual([(f["field"], f["code"]) for f in e["details"]["fields"]], [("queries", "too_long")])

    def test_deeply_nested_json_is_400(self):
        r = self.client.post("/api/v1/lookup", content=b"[" * 200_000)
        self.assertEqual((r.status_code, r.json()["error"]["code"]), (400, "invalid_request"))

    def test_auth_is_checked_before_the_body(self):
        client = TestClient(create_app(api_key="k"))
        r = client.post("/api/v1/lookup", content=b"{nope")
        self.assertError(r, 401, "unauthenticated")


class RoutingErrorsTest(ApiTestCase):
    def test_unknown_route_is_404_json(self):
        e = self.assertError(self.client.get("/nope"), 404, "not_found")
        self.assertNotIn("Not Found", e["message"])

    def test_405_lists_every_method_of_the_path(self):
        for path in ("/api/v1/lookup", "/lookup"):
            r = self.client.delete(path)
            self.assertError(r, 405, "method_not_allowed")
            self.assertEqual(r.headers["Allow"], "GET, POST", path)

    def test_401_envelope(self):
        client = TestClient(create_app(api_key="s3cret"))
        e = self.assertError(client.get("/api/v1/lookup", params={"q": "x"}), 401, "unauthenticated")
        self.assertNotIn("s3cret", json.dumps(e))
        self.assertError(client.get("/api/v1/lookup", params={"q": "x"}, headers={"X-API-Key": "wrong"}), 401, "unauthenticated")

    def test_unexpected_error_is_500_json_with_headers(self):
        with mock.patch("server.resolve", side_effect=RuntimeError("boom internal")):
            r = self.client.get("/api/v1/lookup", params={"q": "x"})
        self.assertError(r, 500, "internal_error")
        self.assertNotIn("boom", r.text)

    def test_crash_outside_a_handler_is_500_json_with_headers(self):
        with mock.patch("server.hmac.compare_digest", side_effect=RuntimeError("boom internal")):
            client = TestClient(create_app(api_key="k"), raise_server_exceptions=False)
            r = client.get("/api/v1/lookup", params={"q": "x"}, headers={"X-API-Key": "k"})
        self.assertError(r, 500, "internal_error")
        self.assertEqual(r.headers["X-App-Version"], "dev")
        self.assertTrue(r.headers["X-Request-ID"])

    def test_no_docs_routes(self):
        for path in ("/docs", "/redoc", "/openapi.json"):
            self.assertError(self.client.get(path), 404, "not_found")

    def test_no_cors(self):
        r = self.client.get("/api/v1/lookup", params={"q": "x"}, headers={"Origin": "https://example.com"})
        self.assertNotIn("access-control-allow-origin", r.headers)


class BodyLimitTest(ApiTestCase):
    def test_content_length_over_limit(self):
        r = self.client.post("/api/v1/lookup", content=b"x" * (MAX_BODY_BYTES + 1), headers={"Content-Type": "application/json"})
        e = self.assertError(r, 413, "payload_too_large")
        self.assertEqual(e["details"], {"maxBytes": MAX_BODY_BYTES})

    def test_at_the_limit_is_read_not_rejected(self):
        body = b'{"queries": []}' + b" " * (MAX_BODY_BYTES - 15)
        self.assertEqual(len(body), MAX_BODY_BYTES)
        self.assertEqual(self.client.post("/api/v1/lookup", content=body).status_code, 200)

    def test_streamed_body_without_content_length(self):
        def chunks():
            for _ in range(MAX_BODY_BYTES // 65536 + 2):
                yield b" " * 65536
        r = self.client.post("/api/v1/lookup", content=chunks(), headers={"Content-Type": "application/json"})
        self.assertError(r, 413, "payload_too_large")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")

    def test_lying_content_length_is_still_capped_by_streamed_bytes(self):
        r = self.client.post("/api/v1/lookup", content=b" " * (MAX_BODY_BYTES + 10),
                             headers={"Content-Type": "application/json", "Content-Length": "100"})
        self.assertIn(r.status_code, (400, 413))  # the client or server may stop at the declared length

    def test_legacy_path_has_the_same_limit(self):
        r = self.client.post("/lookup", content=b"x" * (MAX_BODY_BYTES + 1))
        self.assertError(r, 413, "payload_too_large")


class HeadersTest(ApiTestCase):
    def check(self, r):
        self.assertEqual(r.headers["X-App-Version"], "1.2.3")
        self.assertEqual(r.headers["X-App-Commit"], "abc1234")
        self.assertEqual(r.headers["X-Content-Type-Options"], "nosniff")
        self.assertTrue(r.headers["X-Request-ID"])

    def test_every_kind_of_response_has_the_headers(self):
        with fake_resolve(result=HIT):
            self.check(self.client.get("/api/v1/lookup", params={"q": "WCP-1838"}))
            self.check(self.client.get("/lookup", params={"q": "WCP-1838"}))
        self.check(self.client.get("/api/v1/lookup"))                         # 400
        self.check(self.client.get("/nope"))                                  # 404
        self.check(self.client.delete("/api/v1/lookup"))                      # 405
        self.check(self.client.post("/api/v1/lookup", content=b"x" * (MAX_BODY_BYTES + 1)))  # 413
        self.check(TestClient(create_app(api_key="k", app_version="1.2.3", app_commit="abc1234")).get("/lookup?q=x"))  # 401

    def test_request_id_accepted_when_sane(self):
        r = self.client.get("/nope", headers={"X-Request-ID": "req-123_abc.9"})
        self.assertEqual(r.headers["X-Request-ID"], "req-123_abc.9")

    def test_request_id_replaced_when_unsafe(self):
        for bad in ("a" * 65, "has space", "new\tline", "semi;colon", ""):
            r = self.client.get("/nope", headers={"X-Request-ID": bad})
            self.assertNotEqual(r.headers["X-Request-ID"], bad)
            self.assertRegex(r.headers["X-Request-ID"], r"^[0-9a-f]{32}$")


class LegacyLookupTest(ApiTestCase):
    """The unversioned /lookup keeps its exact response shapes: bare array, snake_case, HTTP 200."""

    def test_get_success(self):
        with fake_resolve(result=HIT):
            r = self.client.get("/lookup", params={"q": "WCP-1838"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), [{"status": "ok", "name": "IP10 Torx Plus Bits", "sku": "WCP-1838", "price": "9.99",
                                     "in_stock": True, "stock_status": "in_stock", "source": "shopify_rest",
                                     "url": "https://wcproducts.com/products/wcp-1838", "error": ""}])

    def test_per_item_errors_are_200_with_fixed_strings(self):
        cases = [
            (dict(error="SKU WCP-1 not found on https://x"), "not found"),
            (dict(error=ErrorText("Read timed out", "timeout")), "upstream error"),
            (dict(error=ErrorText("HTTP 503", "unavailable")), "upstream error"),
            (dict(exc=RuntimeError("secret")), "upstream error"),
        ]
        for kwargs, text in cases:
            with self.subTest(text=text, kwargs=kwargs), fake_resolve(**kwargs):
                r = self.client.get("/lookup", params={"q": "WCP-1"})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json(), [{"status": "error", "name": "", "sku": "", "price": "", "in_stock": None,
                                             "stock_status": "", "source": "", "url": "WCP-1", "error": text}])
        r = self.client.get("/lookup", params={"q": "https://evil.example/"})
        self.assertEqual(r.json()[0]["error"], "unsupported input")
        self.assertEqual(r.status_code, 200)

    def test_batch_flattens(self):
        with fake_resolve(result=[HIT, {**HIT, "sku": "WCP-1839"}]):
            r = self.client.post("/lookup", json={"queries": ["a", "b"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual([i["sku"] for i in r.json()], ["WCP-1838", "WCP-1839"] * 2)
        self.assertEqual(set(r.json()[0]), {"status", "name", "sku", "price", "in_stock", "stock_status", "source", "url", "error"})


class OpenApiTest(unittest.TestCase):
    def test_committed_file_is_current(self):
        r = subprocess.run([sys.executable, str(ROOT / "scripts" / "gen_openapi.py"), "--check"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_describes_real_errors_not_422(self):
        self.addCleanup(set_allowed_hosts, None)
        spec = create_app().openapi()
        self.assertTrue(spec["openapi"].startswith("3.1"))
        text = json.dumps(spec)
        self.assertNotIn("HTTPValidationError", text)
        self.assertNotIn('"422"', text)
        for path in ("/api/v1/lookup",):
            self.assertIn("400", spec["paths"][path]["get"]["responses"])
            self.assertIn("413", spec["paths"][path]["post"]["responses"])
        self.assertIn("ErrorResponse", spec["components"]["schemas"])


class ObservabilityTest(ApiTestCase):
    def sample(self, name, **labels):
        return REGISTRY.get_sample_value(name, labels) or 0.0

    def test_metrics_use_route_templates(self):
        labels = dict(route="/api/v1/lookup", method="GET", status="400")
        before = self.sample("part_finder_http_requests_total", **labels)
        self.client.get("/api/v1/lookup")
        self.assertEqual(self.sample("part_finder_http_requests_total", **labels), before + 1)
        self.assertGreater(self.sample("part_finder_http_request_duration_seconds_count", route="/api/v1/lookup", method="GET"), 0)

    def test_unmatched_paths_and_odd_methods_have_fixed_labels(self):
        before = self.sample("part_finder_http_requests_total", route="unmatched", method="GET", status="404")
        for i in range(5):
            self.client.get(f"/random/{i}/secret-token-{i}")
        self.assertEqual(self.sample("part_finder_http_requests_total", route="unmatched", method="GET", status="404"), before + 5)
        self.client.request("BREW", "/api/v1/lookup")
        self.assertGreater(self.sample("part_finder_http_requests_total", route="/api/v1/lookup", method="OTHER", status="405"), 0)
        for metric in REGISTRY.collect():
            for s in metric.samples:
                self.assertNotIn("secret-token", str(s.labels))
                self.assertNotIn("BREW", str(s.labels))

    def test_access_log_line(self):
        with self.assertLogs("part_finder.access", level="INFO") as cm:
            self.client.get("/api/v1/lookup?q=SECRET-QUERY-STRING", headers={"X-Request-ID": "rid-1"})
        rec = cm.records[0]
        self.assertEqual(rec.getMessage(), "http_request")
        self.assertEqual((rec.method, rec.route, rec.status, rec.request_id), ("GET", "/api/v1/lookup", 400, "rid-1"))
        self.assertIsInstance(rec.duration_ms, int)
        line = logging_setup.JsonFormatter().format(rec)
        self.assertNotIn("SECRET-QUERY-STRING", line)
        self.assertEqual(json.loads(line)["msg"], "http_request")

    def test_request_id_on_lookup_warning_from_worker_thread(self):
        lines = []

        class Capture(logging.Handler):
            def emit(self, record):  # format where the record is made, as the real handler does
                lines.append(logging_setup.JsonFormatter().format(record))

        handler = Capture()
        logging.getLogger("server").addHandler(handler)
        self.addCleanup(logging.getLogger("server").removeHandler, handler)
        with fake_resolve(error="HTTP 503 for https://store.example/search?q=SECRET"):
            self.client.get("/api/v1/lookup", params={"q": "WCP-1"}, headers={"X-Request-ID": "rid-2"})
        line = json.loads(lines[0])
        self.assertEqual(line["request_id"], "rid-2")
        self.assertNotIn("SECRET", json.dumps(line))
        self.assertTrue(re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+Z", line["time"]))
        self.assertEqual(line["level"], "warn")

    def test_logging_is_one_json_object_per_line(self):
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "msg with %s", ("arg",), None)
        out = logging_setup.JsonFormatter().format(rec)
        self.assertEqual(json.loads(out)["level"], "error")
        self.assertNotIn("\n", out)


class CachedServerTest(unittest.TestCase):
    def test_create_app_accepts_a_cache(self):
        self.addCleanup(set_allowed_hosts, None)
        client = TestClient(create_app(store=MemoryStore()))
        self.assertEqual(client.get("/api/v1/lookup", params={"q": "https://evil.example/"}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
