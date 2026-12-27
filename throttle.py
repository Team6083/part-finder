"""Politeness towards the stores (server mode).

Every outbound request goes through `send`. For each store host it

* limits how many requests are waiting on the store at once, and spaces them out, and
* after a 429, refuses to send anything until the cooldown is over (`StoreCoolingDown`), so the
  fallbacks a failed lookup would try next cost the store nothing.

A Shopify store limits its Storefront API and its website separately (/products.json can answer
429 while the API is fine). A 429 from the website therefore only stops website requests; one
from the API stops both. Cooldowns are saved in the Store, so a restart does not forget them.
"""
from __future__ import annotations

import email.utils
import logging
import threading
import time
from urllib.parse import urlsplit

import requests

log = logging.getLogger(__name__)

API, SITE = "api", "site"


class StoreCoolingDown(requests.RequestException):
    """Not sent: the store asked us to slow down."""


class _Lane:
    def __init__(self, until: float = 0.0, strikes: int = 0):
        self.until = until      # unix time
        self.strikes = strikes  # consecutive cooldowns, for the backoff


class _Host:
    def __init__(self, concurrency: int):
        self.slots = threading.BoundedSemaphore(concurrency)
        self.lock = threading.Lock()
        self.next_at = 0.0  # time.monotonic()
        self.lanes = {API: _Lane(), SITE: _Lane()}


class Throttle:
    CONCURRENCY = 2
    INTERVAL = 0.2          # seconds between two requests to one store
    SLOT_TIMEOUT = 30.0
    BASE_COOLDOWN = 30.0    # doubled on each consecutive 429
    MAX_BACKOFF = 15 * 60.0
    MAX_RETRY_AFTER = 3600.0

    def __init__(self, store=None):
        self._store = store
        self._hosts: dict[str, _Host] = {}
        self._lock = threading.Lock()

    def _host(self, name: str) -> _Host:
        with self._lock:
            host = self._hosts.get(name)
            if host is None:
                host = self._hosts[name] = _Host(self.CONCURRENCY)
                self._load(name, host)
            return host

    def _load(self, name, host):
        try:
            saved = (self._store.get_state(f"cooldown:{name}") if self._store else None) or {}
            for lane, value in saved.items():
                if lane in host.lanes:
                    # Never trust a saved time further ahead than we would set one (clock changes).
                    until = min(value["until"], time.time() + self.MAX_RETRY_AFTER)
                    host.lanes[lane] = _Lane(until, value["strikes"])
        except Exception as e:
            log.warning("could not read the saved cooldown of %s (%s)", name, e)

    @staticmethod
    def _key(url: str) -> tuple[str, str]:
        host = (urlsplit(url).hostname or "").removeprefix("www.")
        return host, API if url.partition("?")[0].endswith("/graphql.json") else SITE

    @staticmethod
    def _check(name, host, lane):
        wait = max(host.lanes[x].until for x in ({API} if lane == API else {API, SITE})) - time.time()
        if wait > 0:
            raise StoreCoolingDown(f"{name} is rate limiting us; not asking again for {wait:.0f}s")

    def send(self, fn, url, **kwargs):
        name, lane = self._key(url)
        host = self._host(name)
        self._check(name, host, lane)
        if not host.slots.acquire(timeout=self.SLOT_TIMEOUT):
            raise requests.Timeout(f"too many requests waiting on {name}")
        try:
            with host.lock:
                now = time.monotonic()
                start = max(now, host.next_at)
                host.next_at = start + self.INTERVAL
            if start > now:
                time.sleep(start - now)
            self._check(name, host, lane)  # a request ahead of us may have been refused meanwhile
            sent = time.time()
            r = fn(url, **kwargs)
        finally:
            host.slots.release()
        if r.status_code == 429:
            self._cool_down(name, host, lane, r.headers.get("Retry-After"))
        elif r.status_code < 400:
            with host.lock:
                # A request that was already on its way when another got the 429 proves nothing.
                if sent >= host.lanes[lane].until:
                    host.lanes[lane].strikes = 0
        return r

    def _cool_down(self, name, host, lane, retry_after):
        with host.lock:
            state = host.lanes[lane]
            now = time.time()
            if state.until > now:
                return  # another request in flight was refused too: one incident, one strike
            backoff = min(self.BASE_COOLDOWN * 2 ** min(state.strikes, 10), self.MAX_BACKOFF)
            asked = min(parse_retry_after(retry_after), self.MAX_RETRY_AFTER)
            state.until = now + max(backoff, asked)
            state.strikes += 1
            wait = state.until - now
            snapshot = {k: {"until": v.until, "strikes": v.strikes} for k, v in host.lanes.items()}
        log.warning("%s answered 429; sending it no %s for %.0fs", name,
                    "requests" if lane == API else "website requests", wait)
        try:
            if self._store:
                self._store.put_state(f"cooldown:{name}", snapshot)
        except Exception as e:
            log.warning("could not save the cooldown of %s (%s)", name, e)


def parse_retry_after(value) -> float:
    """Seconds from a Retry-After header (a number or an HTTP date); 0 if absent or unusable."""
    value = str(value or "").strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return 0.0


_active: Throttle | None = None


def configure(throttle: Throttle | None) -> None:
    """Turn throttling on (server mode) or off (None; `pipe` has its own --delay)."""
    global _active
    _active = throttle


def send(fn, url, **kwargs):
    return _active.send(fn, url, **kwargs) if _active else fn(url, **kwargs)
