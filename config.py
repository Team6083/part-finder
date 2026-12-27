"""Server settings: parsed and validated in one place, from environment variables.

`load()` collects every problem before reporting, so a bad deployment is fixed in one
round. See docs/configuration.md for the variables.
"""
from __future__ import annotations

import math
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass

from store import check_store_url

DEFAULT_LISTEN_ADDR = ":8080"
DEFAULT_METRICS_LISTEN_ADDR = ":9090"
DEFAULT_LOG_LEVEL = "info"
DEFAULT_SHUTDOWN_TIMEOUT = 30.0
DEFAULT_MAX_BATCH = 50
DEFAULT_UPC_BUDGET = 30.0
DEFAULT_CACHE_MAX_ENTRIES = 10_000
DEFAULT_CACHE_TTL = 10 * 60.0          # price/stock results
DEFAULT_CACHE_MAP_TTL = 7 * 24 * 3600.0  # SKU -> product URL
DEFAULT_CACHE_MAX_STALE = 7 * 24 * 3600.0  # expired results, while the store is unreachable

LOG_LEVELS = ("debug", "info", "warn", "error")

# Removed names -> replacements. Ignoring one would silently change behaviour (an unset
# PART_FINDER_API_KEY turns authentication off), so startup refuses instead. Only these exact
# names: Kubernetes injects PART_FINDER_SERVICE_HOST, PART_FINDER_PORT, ... into every pod in the
# namespace of a Service called part-finder.
RENAMED = {
    "PART_FINDER_API_KEY": "API_KEY",
    "PART_FINDER_MAX_BATCH": "MAX_BATCH",
    "PART_FINDER_UPC_BUDGET": "UPC_BUDGET",
    "PART_FINDER_CACHE_MAX_ENTRIES": "CACHE_MAX_ENTRIES",
}

_DURATION_UNITS = {
    "ns": 1e-9, "us": 1e-6, "\u00b5s": 1e-6, "\u03bcs": 1e-6, "ms": 1e-3,
    "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0,
}
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?|\.\d+)(ns|us|\u00b5s|\u03bcs|ms|s|m|h|d)")
_STOREFRONT_VERSION = re.compile(r"\d{4}-\d{2}|unstable")


class ConfigError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class Settings:
    listen_host: str
    listen_port: int
    metrics_host: str | None  # None: no ops listener
    metrics_port: int | None
    log_level: str
    shutdown_timeout: float
    api_key: str | None
    max_batch: int
    upc_budget: float
    cache_max_entries: int
    store_url: str | None  # None: in memory
    cache_ttl: float | None      # seconds; None = never expires
    cache_map_ttl: float | None
    cache_max_stale: float | None  # None: never serve an expired result
    storefront_api_version: str
    app_version: str
    app_commit: str

    def describe(self) -> dict:
        """The effective settings for the startup log line; secrets only as set/unset."""
        return {
            "LISTEN_ADDR": f"{self.listen_host}:{self.listen_port}",
            "METRICS_LISTEN_ADDR": "off" if self.metrics_port is None else f"{self.metrics_host}:{self.metrics_port}",
            "LOG_LEVEL": self.log_level,
            "SHUTDOWN_TIMEOUT": f"{self.shutdown_timeout:g}s",
            "API_KEY": "set" if self.api_key else "unset",
            "MAX_BATCH": self.max_batch,
            "UPC_BUDGET": f"{self.upc_budget:g}s",
            "CACHE_MAX_ENTRIES": self.cache_max_entries,
            "STORE_URL": self.store_url or "unset (in memory)",
            "CACHE_TTL": "never" if self.cache_ttl is None else f"{self.cache_ttl:g}s",
            "CACHE_MAP_TTL": "never" if self.cache_map_ttl is None else f"{self.cache_map_ttl:g}s",
            "CACHE_MAX_STALE": "off" if self.cache_max_stale is None else f"{self.cache_max_stale:g}s",
            "SHOPIFY_STOREFRONT_API_VERSION": self.storefront_api_version,
            "APP_VERSION": self.app_version,
            "APP_COMMIT": self.app_commit,
        }


def parse_duration(raw: str) -> float:
    """Go duration syntax (`1h30m`, `500ms`, `1.5s`) plus a `d` unit (`7d`), in seconds.
    A bare `0` is accepted; any other bare number is not."""
    s = raw.strip()
    if s == "0":
        return 0.0
    pos, total = 0, 0.0
    while pos < len(s):
        m = _DURATION_PART.match(s, pos)
        if not m:
            raise ValueError(f"invalid duration {raw!r}; use units such as 30s, 10m, 1h30m, 7d")
        total += float(m.group(1)) * _DURATION_UNITS[m.group(2)]
        pos = m.end()
    if not s:
        raise ValueError("empty duration")
    return total


def positive_duration(raw: str) -> float:
    seconds = parse_duration(raw)
    if seconds <= 0 or not math.isfinite(seconds):
        raise ValueError("must be greater than zero")
    return seconds


def parse_addr(raw: str) -> tuple[str, int]:
    """`:8080`, `host:8080`, `0.0.0.0:8080` or `[::1]:8080` -> (host, port). An empty host
    means every IPv4 interface."""
    host, sep, port_s = raw.rpartition(":")
    if not sep:
        raise ValueError(f"invalid address {raw!r}; use [host]:port, e.g. :8080")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    elif ":" in host:
        raise ValueError(f"invalid address {raw!r}; wrap an IPv6 host in brackets, e.g. [::1]:8080")
    if not port_s.isascii() or not port_s.isdigit() or not 1 <= int(port_s) <= 65535:
        raise ValueError(f"invalid port in {raw!r}; use 1-65535")
    return host or "0.0.0.0", int(port_s)


def _get(env: Mapping[str, str], name: str) -> str | None:
    """The variable's value, or None when unset or empty (empty means unset)."""
    value = env.get(name, "")
    return value if value.strip() else None


def _check_old_names(env: Mapping[str, str], errors: list[str]) -> None:
    for name, new in RENAMED.items():
        if _get(env, name) is not None:
            errors.append(f"{name} is no longer read; use {new} instead")


def load(env: Mapping[str, str]) -> Settings:
    """Parse settings from env. Raises ConfigError listing every invalid value."""
    errors: list[str] = []
    if _get(env, "CACHE_FILE") is not None:  # not in RENAMED: too generic a name for `pipe` to refuse
        errors.append("CACHE_FILE is no longer read; use STORE_URL instead, e.g. sqlite:///data/part-finder.db")

    def field(name, default, parse):
        raw = _get(env, name)
        if raw is None:
            return default
        try:
            return parse(raw)
        except ValueError as e:
            errors.append(f"{name}: {e}")
            return default

    def ttl(raw):
        seconds = parse_duration(raw)
        return None if seconds == 0 else seconds  # 0 = never expire

    def max_stale(raw):
        return None if raw.strip().lower() == "off" else positive_duration(raw)

    def positive_int(raw):
        if not raw.strip().isascii() or not raw.strip().isdigit() or int(raw) < 1:
            raise ValueError(f"must be an integer >= 1, got {raw!r}")
        return int(raw)

    def log_level(raw):
        level = raw.strip().lower()
        if level not in LOG_LEVELS:
            raise ValueError(f"must be one of {', '.join(LOG_LEVELS)}, got {raw!r}")
        return level

    def storefront_version(raw):
        if not _STOREFRONT_VERSION.fullmatch(raw.strip()):
            raise ValueError(f"must look like 2026-07 or unstable, got {raw!r}")
        return raw.strip()

    _check_old_names(env, errors)
    listen = field("LISTEN_ADDR", parse_addr(DEFAULT_LISTEN_ADDR), parse_addr)

    raw_metrics = _get(env, "METRICS_LISTEN_ADDR")
    if raw_metrics is not None and raw_metrics.strip().lower() == "off":
        metrics = None
    else:
        metrics = field("METRICS_LISTEN_ADDR", parse_addr(DEFAULT_METRICS_LISTEN_ADDR), parse_addr)
    if metrics is not None and metrics[1] == listen[1] and (
            metrics[0] == listen[0] or "0.0.0.0" in (metrics[0], listen[0])):
        errors.append("METRICS_LISTEN_ADDR must differ from LISTEN_ADDR (the ops endpoints are not served on the main port)")

    settings = Settings(
        listen_host=listen[0],
        listen_port=listen[1],
        metrics_host=metrics[0] if metrics else None,
        metrics_port=metrics[1] if metrics else None,
        log_level=field("LOG_LEVEL", DEFAULT_LOG_LEVEL, log_level),
        shutdown_timeout=field("SHUTDOWN_TIMEOUT", DEFAULT_SHUTDOWN_TIMEOUT, positive_duration),
        api_key=_get(env, "API_KEY"),
        max_batch=field("MAX_BATCH", DEFAULT_MAX_BATCH, positive_int),
        upc_budget=field("UPC_BUDGET", DEFAULT_UPC_BUDGET, positive_duration),
        cache_max_entries=field("CACHE_MAX_ENTRIES", DEFAULT_CACHE_MAX_ENTRIES, positive_int),
        store_url=field("STORE_URL", None, lambda raw: check_store_url(raw.strip())),
        cache_ttl=field("CACHE_TTL", DEFAULT_CACHE_TTL, ttl),
        cache_map_ttl=field("CACHE_MAP_TTL", DEFAULT_CACHE_MAP_TTL, ttl),
        cache_max_stale=field("CACHE_MAX_STALE", DEFAULT_CACHE_MAX_STALE, max_stale),
        storefront_api_version=field("SHOPIFY_STOREFRONT_API_VERSION", _default_storefront_version(),
                                     storefront_version),
        app_version=_get(env, "APP_VERSION") or "dev",
        app_commit=_get(env, "APP_COMMIT") or "unknown",
    )
    if errors:
        raise ConfigError(errors)
    return settings


def load_pipe_upc_budget(env: Mapping[str, str]) -> float:
    """What `pipe` reads from the environment: only UPC_BUDGET (and it refuses the old names too)."""
    errors: list[str] = []
    _check_old_names(env, errors)
    budget = DEFAULT_UPC_BUDGET
    raw = _get(env, "UPC_BUDGET")
    if raw is not None:
        try:
            budget = positive_duration(raw)
        except ValueError as e:
            errors.append(f"UPC_BUDGET: {e}")
    if errors:
        raise ConfigError(errors)
    return budget


def _default_storefront_version() -> str:
    from parsers import STOREFRONT_API_VERSION  # defaults live next to the code that uses them
    return STOREFRONT_API_VERSION


def exit_with(e: ConfigError) -> None:
    """Print every error to stderr and exit 1."""
    print("invalid configuration:", file=sys.stderr)
    for err in e.errors:
        print(f"  - {err}", file=sys.stderr)
    sys.exit(1)
