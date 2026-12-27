import json
import logging
import os
import stat
import tempfile
import threading
import time
import pathlib
from abc import ABC, abstractmethod
from collections import OrderedDict

log = logging.getLogger(__name__)


class ResultCache(ABC):
    @abstractmethod
    def get(self, key: str, ttl: float | None) -> dict | None:
        """Return a cached result dict, or None on miss or expiry."""

    @abstractmethod
    def set(self, key: str, result: dict) -> None:
        """Store a result dict with the current timestamp."""

    def set_many(self, items: dict[str, dict]) -> None:
        for key, result in items.items():
            self.set(key, result)

    @abstractmethod
    def delete(self, key: str) -> None:
        """Remove a key; a missing key is not an error."""


def _entry(result: dict) -> dict:
    return {"result": result, "cached_at": time.time()}


def _read_entry(entry: dict | None, ttl: float | None) -> dict | None:
    if entry is None or "cached_at" not in entry:
        return None
    if ttl is not None and time.time() - entry["cached_at"] > ttl:
        return None
    return entry["result"]


class MemoryCache(ResultCache):
    """Thread-safe in-memory cache bounded to max_entries, evicting least recently used."""

    def __init__(self, max_entries: int = 10_000):
        if max_entries < 1:
            raise ValueError(f"max_entries must be >= 1, got {max_entries}")
        self._max = max_entries
        self._store: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key, ttl=None):
        with self._lock:
            entry = self._store.get(key)
            if entry is not None:
                self._store.move_to_end(key)
        return _read_entry(entry, ttl)

    def set(self, key, result):
        with self._lock:
            self._store[key] = _entry(result)
            self._store.move_to_end(key)
            while len(self._store) > self._max:
                self._store.popitem(last=False)

    def delete(self, key):
        with self._lock:
            self._store.pop(key, None)


class FileCache(ResultCache):
    """JSON-file cache. Safe for concurrent threads within ONE process: writes are
    serialized and atomic (temp file + rename). Not safe across processes sharing a
    file: each write replaces the whole file, so the last writer wins.

    A file with invalid JSON counts as empty (and is overwritten by the next write).
    Any other read error (permissions, I/O) is raised and the file is left untouched,
    so a transient fault can never wipe the cache."""

    def __init__(self, path):
        self._path = pathlib.Path(path)
        self._lock = threading.Lock()

    def _load(self) -> dict:
        try:
            with self._path.open() as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except ValueError as e:
            log.warning("cache file %s is not valid JSON (%s); treating as empty", self._path, e)
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(dir=self._path.parent or ".", prefix=self._path.name, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            # mkstemp makes 0600 files; keep the existing file's mode (0644 for a new one).
            try:
                mode = stat.S_IMODE(self._path.stat().st_mode)
            except FileNotFoundError:
                mode = 0o644
            os.chmod(tmp, mode)
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get(self, key, ttl=None):
        with self._lock:
            return _read_entry(self._load().get(key), ttl)

    def set(self, key, result):
        self.set_many({key: result})

    def set_many(self, items):
        with self._lock:
            data = self._load()
            data.update({key: _entry(result) for key, result in items.items()})
            self._save(data)

    def delete(self, key):
        with self._lock:
            data = self._load()
            if data.pop(key, None) is not None:
                self._save(data)


class UrlMap:
    """SKU -> product URL lookup layered on a store.Store (long TTL).

    Lets a tool skip its search step: a hit goes straight to the product page. A failing
    store costs the shortcut, never the lookup.
    """

    def __init__(self, store, ttl: float | None = None):
        self._store = store
        self._ttl = ttl

    def get(self, store: str, sku: str) -> str | None:
        try:
            hit = self._store.get_url(store, sku.upper())
        except Exception as e:
            log.warning("URL map read failed (%s); treating as a miss", e)
            return None
        if hit is None or (self._ttl is not None and time.time() - hit.fetched_at > self._ttl):
            return None
        return hit.data

    def set(self, store: str, sku: str, url: str) -> None:
        try:
            self._store.put_urls(store, {sku.upper(): url})
        except Exception as e:
            log.warning("URL map write failed (%s); continuing without it", e)

    def delete(self, store: str, sku: str) -> None:
        try:
            self._store.delete_url(store, sku.upper())
        except Exception as e:
            log.warning("URL map delete failed (%s); continuing", e)
