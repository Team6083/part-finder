"""The Store contract, run against every backend, and what is specific to SQLite."""
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from cache import FileCache
from store import KeyValueStore, MemoryStore, SqliteStore, StoreError, open_store

A, B = "https://a.example", "https://b.example"

BACKENDS = {
    "memory": lambda d: MemoryStore(),
    "file": lambda d: KeyValueStore(FileCache(os.path.join(d, "c.json"))),
    "sqlite": lambda d: SqliteStore(os.path.join(d, "c.db")),
}


class StoreContractTest(unittest.TestCase):
    def each(self):
        for name, make in BACKENDS.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                store = make(d)
                yield store
                store.close()

    def test_products(self):
        for s in self.each():
            self.assertEqual(s.get_products(A, ["X"]), {})
            s.put_products(A, {"X": {"sku": "X", "name": "é–"}, "u": [{"in_stock": None}]}, 100.5)
            s.put_products(B, {"X": {"sku": "other"}}, 7)
            got = s.get_products(A, ["X", "u", "missing"])
            self.assertEqual(set(got), {"X", "u"})
            self.assertEqual(got["X"], ({"sku": "X", "name": "é–"}, 100.5))
            self.assertEqual(got["u"].data, [{"in_stock": None}])
            self.assertEqual(s.get_products(B, ["X"])["X"].data, {"sku": "other"})  # stores don't mix
            s.put_products(A, {"X": {"sku": "new"}}, 200)
            self.assertEqual(s.get_products(A, ["X"])["X"], ({"sku": "new"}, 200))
            s.delete_product(A, "X")
            s.delete_product(A, "never there")
            self.assertEqual(s.get_products(A, ["X"]), {})
            self.assertIn("X", s.get_products(B, ["X"]))

    def test_misses_urls_and_state(self):
        for s in self.each():
            s.put_misses(A, {"X": "not found"})
            self.assertEqual(s.get_misses(A, ["X", "Y"])["X"].data, "not found")
            self.assertEqual(s.get_products(A, ["X"]), {})
            s.put_urls(A, {"X": "https://a.example/x", "Y": "https://a.example/y"})
            self.assertEqual(s.get_url(A, "X").data, "https://a.example/x")
            self.assertGreater(s.get_url(A, "X").fetched_at, 1e9)
            s.delete_url(A, "X")
            self.assertIsNone(s.get_url(A, "X"))
            self.assertIsNotNone(s.get_url(A, "Y"))
            self.assertIsNone(s.get_state("k"))
            s.put_state("k", {"n": 1})
            s.put_state("k", {"n": 2})
            self.assertEqual(s.get_state("k"), {"n": 2})

    def test_concurrent_use(self):
        for s in self.each():
            errors = []

            def work(n, s=s, errors=errors):
                try:
                    for i in range(15):
                        s.put_products(A, {f"{n}-{i}": {"i": i}})
                        s.get_products(A, [f"{n}-{i}"])
                except Exception as e:
                    errors.append(e)

            threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(s.get_products(A, [f"{n}-{i}" for n in range(6) for i in range(15)])), 90)


class SqliteStoreTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = str(Path(d.name).resolve() / "c.db")

    def test_survives_reopen(self):
        s = open_store(f"sqlite://{self.path}", 1)
        s.put_products(A, {"X": {"sku": "X"}}, 5)
        s.put_state("k", {"n": 1})
        s.close()
        s = open_store(f"sqlite://{self.path}", 1)
        self.assertEqual(s.get_products(A, ["X"])["X"], ({"sku": "X"}, 5))
        self.assertEqual(s.get_state("k"), {"n": 1})
        s.close()

    def test_prune(self):
        s = SqliteStore(self.path)
        s.put_products(A, {"old": {}}, 10)
        s.put_products(A, {"new": {}}, 30)
        s.put_misses(A, {"m": "x"})
        s.prune(20, None, None)
        self.assertEqual(set(s.get_products(A, ["old", "new"])), {"new"})
        self.assertIn("m", s.get_misses(A, ["m"]))
        s.close()

    def test_failed_batch_leaves_nothing_and_the_store_usable(self):
        s = SqliteStore(self.path)
        with self.assertRaises(sqlite3.Error):
            s.put_urls(A, {"first": "u", None: "u"})  # the second row violates NOT NULL
        self.assertIsNone(s.get_url(A, "first"))
        s.put_urls(A, {"k": "u"})
        self.assertIsNotNone(s.get_url(A, "k"))
        s.close()

    def test_unusable_files_are_refused(self):
        with self.assertRaises(StoreError):
            SqliteStore(os.path.join(os.path.dirname(self.path), "no-such-dir", "c.db"))
        Path(self.path).write_bytes(b"this is not a database" * 100)
        with self.assertRaises(StoreError):
            SqliteStore(self.path)
        os.unlink(self.path)
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA user_version=99")
        db.close()
        with self.assertRaisesRegex(StoreError, "version 99"):
            SqliteStore(self.path)
