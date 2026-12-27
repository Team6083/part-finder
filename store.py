"""Where lookup data is kept between requests.

`Store` is the interface the lookup code uses; it knows nothing about the backend. Backends
only keep values with the time they were fetched. What counts as fresh, or as too old to
use, is decided by the callers (tools.CachedTool, cache.UrlMap), so every backend behaves alike.

To add a backend: implement `Store`, register its URL scheme in `_BACKENDS`, and add it to
`BACKENDS` in tests/test_store.py, which runs the same tests against all of them.

`store` arguments are the store's base URL (e.g. https://www.andymark.com). A product `key` is
a SKU, a barcode or a product URL; its data is one result dict, or a list of them for a URL.
"""
from __future__ import annotations

import json
import pathlib
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping
from typing import Any, NamedTuple
from urllib.parse import unquote, urlsplit

from cache import MemoryCache, ResultCache


class Record(NamedTuple):
    data: Any
    fetched_at: float  # unix seconds


class StoreError(Exception):
    """The configured store cannot be opened."""


class Store(ABC):
    # ── products ──
    @abstractmethod
    def get_products(self, store: str, keys: Iterable[str]) -> dict[str, Record]:
        """The records that exist, by key, however old they are."""

    @abstractmethod
    def put_products(self, store: str, products: Mapping[str, Any], fetched_at: float | None = None) -> None: ...

    @abstractmethod
    def delete_product(self, store: str, key: str) -> None: ...

    # ── misses: keys a store answered "no such product" for; data is the error text ──
    @abstractmethod
    def get_misses(self, store: str, keys: Iterable[str]) -> dict[str, Record]: ...

    @abstractmethod
    def put_misses(self, store: str, misses: Mapping[str, str]) -> None: ...

    # ── SKU / barcode -> product page URL ──
    @abstractmethod
    def get_url(self, store: str, key: str) -> Record | None: ...

    @abstractmethod
    def put_urls(self, store: str, urls: Mapping[str, str]) -> None: ...

    @abstractmethod
    def delete_url(self, store: str, key: str) -> None: ...

    # ── small JSON values: catalog crawl progress, store cooldowns ──
    @abstractmethod
    def get_state(self, key: str) -> dict | None: ...

    @abstractmethod
    def put_state(self, key: str, value: dict) -> None: ...

    # ── housekeeping ──
    def prune(self, products_before: float | None, misses_before: float | None, urls_before: float | None) -> None:  # noqa: B027
        """Delete records fetched before these times (None: keep all). Optional: a backend that
        bounds itself some other way need not implement it."""

    def close(self) -> None:  # noqa: B027 - optional hook
        pass


class KeyValueStore(Store):
    """A Store over `cache.ResultCache` backends (memory, or the CLI's JSON file)."""

    def __init__(self, products: ResultCache, misses: ResultCache | None = None, index: ResultCache | None = None):
        self._products = products
        self._misses = misses or products
        self._index = index or products

    @staticmethod
    def _get(cache: ResultCache, key: str) -> Record | None:
        value = cache.get(key, None)
        if not isinstance(value, dict) or "data" not in value or "fetched_at" not in value:
            return None  # absent, or written by an older version
        return Record(value["data"], value["fetched_at"])

    @staticmethod
    def _put(cache: ResultCache, items: Mapping[str, Any], fetched_at: float | None = None) -> None:
        at = time.time() if fetched_at is None else fetched_at
        cache.set_many({k: {"data": v, "fetched_at": at} for k, v in items.items()})

    def _many(self, cache, prefix, store, keys):
        found = {k: self._get(cache, f"{prefix}:{store}|{k}") for k in keys}
        return {k: r for k, r in found.items() if r is not None}

    def get_products(self, store, keys):
        return self._many(self._products, "product", store, keys)

    def put_products(self, store, products, fetched_at=None):
        self._put(self._products, {f"product:{store}|{k}": v for k, v in products.items()}, fetched_at)

    def delete_product(self, store, key):
        self._products.delete(f"product:{store}|{key}")

    def get_misses(self, store, keys):
        return self._many(self._misses, "miss", store, keys)

    def put_misses(self, store, misses):
        self._put(self._misses, {f"miss:{store}|{k}": v for k, v in misses.items()})

    def get_url(self, store, key):
        return self._get(self._index, f"url:{store}|{key}")

    def put_urls(self, store, urls):
        self._put(self._index, {f"url:{store}|{k}": v for k, v in urls.items()})

    def delete_url(self, store, key):
        self._index.delete(f"url:{store}|{key}")

    def get_state(self, key):
        record = self._get(self._index, f"state:{key}")
        return record.data if record else None

    def put_state(self, key, value):
        self._put(self._index, {f"state:{key}": value})


class MemoryStore(KeyValueStore):
    """In-process store, lost on restart. Products and misses are each bounded to max_entries
    (least recently used evicted). URLs are not: they only exist for real products, and
    evicting one would make a complete catalog index look as if the store lacked the SKU."""

    def __init__(self, max_entries: int = 10_000):
        super().__init__(MemoryCache(max_entries), MemoryCache(max_entries), MemoryCache(2**62))


class SqliteStore(Store):
    """A single SQLite file. For one server process: its threads share one connection."""

    SCHEMA_VERSION = 1
    _SCHEMA = """
        CREATE TABLE products (store TEXT, key TEXT, data TEXT NOT NULL, fetched_at REAL NOT NULL,
                               PRIMARY KEY (store, key)) WITHOUT ROWID;
        CREATE TABLE misses   (store TEXT, key TEXT, data TEXT NOT NULL, fetched_at REAL NOT NULL,
                               PRIMARY KEY (store, key)) WITHOUT ROWID;
        CREATE TABLE urls     (store TEXT, key TEXT, data TEXT NOT NULL, fetched_at REAL NOT NULL,
                               PRIMARY KEY (store, key)) WITHOUT ROWID;
        CREATE TABLE state    (key TEXT PRIMARY KEY, data TEXT NOT NULL) WITHOUT ROWID;
        CREATE INDEX products_age ON products (fetched_at);
        CREATE INDEX misses_age   ON misses (fetched_at);
        CREATE INDEX urls_age     ON urls (fetched_at);
    """

    def __init__(self, path: str | pathlib.Path):
        self._lock = threading.Lock()
        try:
            self._db = sqlite3.connect(path, timeout=5, check_same_thread=False, isolation_level=None)
        except sqlite3.Error as e:
            raise StoreError(f"cannot open SQLite database {path}: {e}") from e
        try:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self._db.executescript(f"BEGIN; {self._SCHEMA} PRAGMA user_version={self.SCHEMA_VERSION}; COMMIT;")
            elif version != self.SCHEMA_VERSION:
                raise StoreError(f"SQLite database {path} has schema version {version}, this release needs "
                                 f"{self.SCHEMA_VERSION}; it only holds cached data, so it can be deleted")
        except sqlite3.Error as e:
            self._db.close()
            raise StoreError(f"cannot use SQLite database {path}: {e}; "
                             "it only holds cached data, so a damaged file can be deleted") from e
        except StoreError:
            self._db.close()
            raise

    def _select(self, table: str, store: str, keys: Iterable[str]) -> dict[str, Record]:
        out = {}
        with self._lock:
            for key in keys:
                row = self._db.execute(
                    f"SELECT data, fetched_at FROM {table} WHERE store=? AND key=?", (store, key)).fetchone()
                if row:
                    out[key] = Record(json.loads(row[0]), row[1])
        return out

    def _upsert(self, table: str, store: str, items: Mapping[str, Any], fetched_at: float | None = None) -> None:
        at = time.time() if fetched_at is None else fetched_at
        rows = [(store, k, json.dumps(v, ensure_ascii=False), at) for k, v in items.items()]
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.executemany(f"INSERT OR REPLACE INTO {table} VALUES (?, ?, ?, ?)", rows)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def _delete(self, table: str, store: str, key: str) -> None:
        with self._lock:
            self._db.execute(f"DELETE FROM {table} WHERE store=? AND key=?", (store, key))

    def get_products(self, store, keys):
        return self._select("products", store, keys)

    def put_products(self, store, products, fetched_at=None):
        self._upsert("products", store, products, fetched_at)

    def delete_product(self, store, key):
        self._delete("products", store, key)

    def get_misses(self, store, keys):
        return self._select("misses", store, keys)

    def put_misses(self, store, misses):
        self._upsert("misses", store, misses)

    def get_url(self, store, key):
        return self._select("urls", store, [key]).get(key)

    def put_urls(self, store, urls):
        self._upsert("urls", store, urls)

    def delete_url(self, store, key):
        self._delete("urls", store, key)

    def get_state(self, key):
        with self._lock:
            row = self._db.execute("SELECT data FROM state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def put_state(self, key, value):
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, json.dumps(value)))

    def prune(self, products_before, misses_before, urls_before):
        with self._lock:
            for table, before in (("products", products_before), ("misses", misses_before), ("urls", urls_before)):
                if before is not None:
                    self._db.execute(f"DELETE FROM {table} WHERE fetched_at < ?", (before,))

    def close(self):
        with self._lock:
            self._db.close()


# ── STORE_URL ────────────────────────────────────────────────────────────────
def _sqlite_path(url: str) -> str:
    parts = urlsplit(url)
    path = unquote(parts.path)
    if parts.netloc or parts.query or parts.fragment or path.strip("/") == "" or path.endswith("/"):
        raise ValueError("a SQLite store is sqlite:///absolute/path/to/file.db")
    return "/" + path.lstrip("/")


_BACKENDS = {"sqlite": (_sqlite_path, SqliteStore)}


def check_store_url(url: str) -> str:
    """The URL, if it names a supported backend. The error never quotes it: it may hold a password."""
    scheme = url.partition("://")[0].lower() if "://" in url else ""
    if scheme not in _BACKENDS:
        raise ValueError(f"unsupported store; supported: {', '.join(f'{s}://' for s in _BACKENDS)}")
    _BACKENDS[scheme][0](url)
    return url


def open_store(url: str | None, max_entries: int) -> Store:
    """The store STORE_URL names; without one, a MemoryStore. Raises StoreError."""
    if not url:
        return MemoryStore(max_entries)
    parse, backend = _BACKENDS[url.partition("://")[0].lower()]
    return backend(parse(url))
