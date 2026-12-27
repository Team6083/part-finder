import unittest

import config
from config import ConfigError, load, parse_addr, parse_duration


class DurationTest(unittest.TestCase):
    def test_go_format_plus_days(self):
        for raw, want in (("30s", 30), ("10m", 600), ("1h30m", 5400), ("1.5s", 1.5), ("500ms", 0.5),
                          ("7d", 7 * 86400), ("1d12h", 129600), ("0", 0)):
            self.assertAlmostEqual(parse_duration(raw), want, msg=raw)

    def test_rejects_bad_values(self):
        for raw in ("", "30", "10 m", "-5s", "5x", "s", "1h-", "abc", "1..5s"):
            with self.assertRaises(ValueError, msg=raw):
                parse_duration(raw)


class AddrTest(unittest.TestCase):
    def test_forms(self):
        self.assertEqual(parse_addr(":8080"), ("0.0.0.0", 8080))
        self.assertEqual(parse_addr("127.0.0.1:9"), ("127.0.0.1", 9))
        self.assertEqual(parse_addr("[::1]:8080"), ("::1", 8080))

    def test_rejects_bad_values(self):
        for raw in ("8080", ":0", ":65536", ":http", "host:", "::1:8080", ":-1"):
            with self.assertRaises(ValueError, msg=raw):
                parse_addr(raw)


class LoadTest(unittest.TestCase):
    def test_defaults(self):
        s = load({})
        self.assertEqual((s.listen_host, s.listen_port), ("0.0.0.0", 8080))
        self.assertEqual((s.metrics_host, s.metrics_port), ("0.0.0.0", 9090))
        self.assertEqual((s.log_level, s.shutdown_timeout, s.max_batch, s.upc_budget), ("info", 30.0, 50, 30.0))
        self.assertEqual((s.cache_ttl, s.cache_map_ttl, s.cache_max_entries), (600.0, 7 * 86400.0, 10_000))
        self.assertIsNone(s.api_key)
        self.assertIsNone(s.store_url)
        self.assertEqual(s.cache_max_stale, 7 * 86400.0)

    def test_values(self):
        s = load({"LISTEN_ADDR": ":9000", "METRICS_LISTEN_ADDR": "off", "LOG_LEVEL": "DEBUG", "SHUTDOWN_TIMEOUT": "45s",
                  "API_KEY": "k", "MAX_BATCH": "7", "UPC_BUDGET": "12s", "CACHE_MAX_ENTRIES": "5",
                  "STORE_URL": "sqlite:///tmp/c.db", "CACHE_MAX_STALE": "off", "CACHE_TTL": "1h", "CACHE_MAP_TTL": "0", "APP_VERSION": "1.0.0"})
        self.assertEqual(s.listen_port, 9000)
        self.assertIsNone(s.metrics_port)
        self.assertEqual((s.log_level, s.shutdown_timeout, s.api_key, s.max_batch), ("debug", 45.0, "k", 7))
        self.assertEqual((s.upc_budget, s.cache_max_entries, s.store_url), (12.0, 5, "sqlite:///tmp/c.db"))
        self.assertIsNone(s.cache_max_stale)
        self.assertEqual((s.cache_ttl, s.cache_map_ttl, s.app_version), (3600.0, None, "1.0.0"))  # 0 = never expires

    def test_empty_string_is_unset(self):
        s = load({"LISTEN_ADDR": "", "API_KEY": "  ", "CACHE_TTL": "", "MAX_BATCH": "", "LOG_LEVEL": ""})
        self.assertEqual(s.listen_port, 8080)
        self.assertIsNone(s.api_key)
        self.assertEqual((s.cache_ttl, s.max_batch, s.log_level), (600.0, 50, "info"))

    def test_all_errors_reported_at_once(self):
        with self.assertRaises(ConfigError) as ctx:
            load({"LISTEN_ADDR": "nope", "METRICS_LISTEN_ADDR": ":99999", "LOG_LEVEL": "loud", "SHUTDOWN_TIMEOUT": "0s",
                  "MAX_BATCH": "0", "UPC_BUDGET": "abc", "CACHE_MAX_ENTRIES": "-1", "CACHE_TTL": "10",
                  "CACHE_MAP_TTL": "x", "SHOPIFY_STOREFRONT_API_VERSION": "latest"})
        names = [e.split(":")[0] for e in ctx.exception.errors]
        self.assertEqual(names, ["LISTEN_ADDR", "METRICS_LISTEN_ADDR", "LOG_LEVEL", "SHUTDOWN_TIMEOUT", "MAX_BATCH",
                                 "UPC_BUDGET", "CACHE_MAX_ENTRIES", "CACHE_TTL", "CACHE_MAP_TTL",
                                 "SHOPIFY_STOREFRONT_API_VERSION"])

    def test_old_names_fail_and_name_the_replacement(self):
        with self.assertRaises(ConfigError) as ctx:
            load({"PART_FINDER_API_KEY": "k", "PART_FINDER_MAX_BATCH": "5", "PART_FINDER_UPC_BUDGET": "9",
                  "PART_FINDER_CACHE_MAX_ENTRIES": "3"})
        text = "\n".join(ctx.exception.errors)
        for old, new in config.RENAMED.items():
            self.assertIn(f"{old} is no longer read; use {new}", text)

    def test_cache_file_is_refused_by_serve_only(self):
        with self.assertRaises(ConfigError) as ctx:
            load({"CACHE_FILE": "/data/c.json"})
        self.assertIn("use STORE_URL instead", str(ctx.exception))
        config.load_pipe_upc_budget({"CACHE_FILE": "/data/c.json"})

    def test_kubernetes_service_variables_are_not_old_names(self):
        # Injected into every pod in the namespace of a Service named part-finder.
        env = {"PART_FINDER_SERVICE_HOST": "10.0.0.1", "PART_FINDER_SERVICE_PORT": "8080",
               "PART_FINDER_PORT": "tcp://10.0.0.1:8080", "PART_FINDER_PORT_8080_TCP_ADDR": "10.0.0.1"}
        self.assertEqual(load(env), load({}))
        config.load_pipe_upc_budget(env)

    def test_old_api_key_never_silently_ignored(self):
        with self.assertRaises(ConfigError):
            load({"PART_FINDER_API_KEY": "k"})

    def test_bad_store_url_is_reported_without_quoting_it(self):
        for bad in ("mongodb://user:hunter2@db/x", "/data/c.db", "sqlite://", "sqlite:///", "sqlite://data/c.db"):
            with self.subTest(bad), self.assertRaises(ConfigError) as ctx:
                load({"STORE_URL": bad})
            self.assertIn("STORE_URL", str(ctx.exception))
            self.assertNotIn("hunter2", str(ctx.exception))

    def test_ports_must_differ(self):
        with self.assertRaises(ConfigError):
            load({"LISTEN_ADDR": ":8080", "METRICS_LISTEN_ADDR": ":8080"})
        load({"LISTEN_ADDR": "127.0.0.1:8080", "METRICS_LISTEN_ADDR": "127.0.0.2:8080"})

    def test_describe_hides_the_secret(self):
        d = load({"API_KEY": "hunter2"}).describe()
        self.assertEqual(d["API_KEY"], "set")
        self.assertNotIn("hunter2", str(d))
        self.assertEqual(load({}).describe()["API_KEY"], "unset")

    def test_pipe_reads_only_the_upc_budget(self):
        self.assertEqual(config.load_pipe_upc_budget({"LISTEN_ADDR": "garbage"}), 30.0)
        self.assertEqual(config.load_pipe_upc_budget({"UPC_BUDGET": "5s"}), 5.0)
        with self.assertRaises(ConfigError):
            config.load_pipe_upc_budget({"UPC_BUDGET": "0s"})
        with self.assertRaises(ConfigError):
            config.load_pipe_upc_budget({"PART_FINDER_UPC_BUDGET": "5"})


if __name__ == "__main__":
    unittest.main()
