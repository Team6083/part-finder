#!/usr/bin/env python3

import sys
import json
import time
import argparse
import logging
import os

import config
from cache import FileCache
from rules import build_rules, resolve
from store import KeyValueStore
from formatters import TSV_HEADER, format_tsv, format_human


DEFAULT_CACHE_TTL_HOURS = 10 / 60
DEFAULT_MAP_TTL_HOURS = 24 * 7


def _add_cache_args(parser):
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--cache-file", metavar="PATH",
        help="Persist the result and SKU -> URL caches to a JSON file (one process at a time per file)",
    )
    group.add_argument(
        "--no-cache", action="store_true",
        help="Disable all caching (already the default unless --cache-file is given)",
    )
    parser.add_argument(
        "--cache-ttl", type=float, default=DEFAULT_CACHE_TTL_HOURS, metavar="HOURS",
        help="Result (price/stock) cache expiry in hours (default: 10 minutes, 0 = never expire)",
    )
    parser.add_argument(
        "--map-ttl", type=float, default=DEFAULT_MAP_TTL_HOURS, metavar="HOURS",
        help="SKU -> product URL cache expiry in hours (default: 168 = 7 days, 0 = never expire)",
    )


def _add_verbose_arg(parser):
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="Log which tool handled each lookup (routing, cache, fallbacks) to stderr",
    )


def _setup_logging(verbose):
    if verbose:
        logging.basicConfig(level=logging.DEBUG, format="[verbose] %(message)s", stream=sys.stderr)
        logging.getLogger("urllib3").setLevel(logging.WARNING)


def _make_cache(args):
    ttl = None if args.cache_ttl == 0 else args.cache_ttl * 3600
    map_ttl = None if args.map_ttl == 0 else args.map_ttl * 3600
    cache = None if args.no_cache or not args.cache_file else KeyValueStore(FileCache(args.cache_file))
    return cache, ttl, map_ttl


def run_cli(args):
    _setup_logging(args.verbose)
    cache, ttl, map_ttl = _make_cache(args)
    try:
        upc_budget = config.load_pipe_upc_budget(os.environ)
    except config.ConfigError as e:
        config.exit_with(e)
    rules = build_rules(cache, ttl, map_ttl, upc_budget)
    delay = 0.0 if args.no_delay else args.delay
    first = True

    if args.format == "tsv":
        print(TSV_HEADER)

    try:
        for line in sys.stdin:
            token = line.strip()
            if not token or token.startswith("#"):
                continue
            if not first and delay > 0:
                time.sleep(delay)
            first = False

            search_fn, query = resolve(token, rules)
            result, error = search_fn(query)

            # search_url returns a list; search returns a single dict.
            results = result if isinstance(result, list) else ([result] if result else [])

            if error:
                display_url = query
                if args.format == "json":
                    print(json.dumps({"status": "error", "url": display_url, "error": error}, ensure_ascii=False))
                elif args.format == "tsv":
                    print(format_tsv(None, error, display_url))
                else:
                    print(format_human(None, error, token))
            else:
                for r in results:
                    if args.format == "json":
                        print(json.dumps({"status": "ok", **r}, ensure_ascii=False))
                    elif args.format == "tsv":
                        print(format_tsv(r, None, r["url"]))
                    else:
                        print(format_human(r, None, token))

            sys.stdout.flush()
    except KeyboardInterrupt:
        sys.exit(0)


def run_serve():
    """Server mode is configured by environment variables only (docs/configuration.md)."""
    try:
        settings = config.load(os.environ)
    except config.ConfigError as e:
        config.exit_with(e)
    import serve
    sys.exit(serve.run(settings))


def main():
    parser = argparse.ArgumentParser(
        description="Look up robotics parts by SKU or URL.",
        epilog="With no subcommand, `pipe` is assumed: `main.py --no-delay` == `main.py pipe --no-delay`. "
               "Run `main.py pipe -h` or `main.py serve -h` for each mode's options.",
    )
    subparsers = parser.add_subparsers(dest="command")

    # ── pipe (default) ──────────────────────────────
    pipe = subparsers.add_parser("pipe", help="Read SKUs/URLs from stdin (default)")
    pipe.add_argument("--format", choices=["human", "json", "tsv"], default="human",
                      help="Output format (default: human)")
    pipe.add_argument("--delay", type=float, default=1.0, metavar="SECONDS",
                      help="Pause between lookups (default: 1.0)")
    pipe.add_argument("--no-delay", action="store_true", help="Do not pause between lookups")
    _add_cache_args(pipe)
    _add_verbose_arg(pipe)

    # ── serve ───────────────────────────────────────
    subparsers.add_parser("serve", help="Start the HTTP API server (configured by environment variables, "
                                        "see docs/configuration.md)")

    # Default to pipe mode when no subcommand is given, so that
    # `part-finder --no-delay` still works without typing "pipe".
    if len(sys.argv) == 1 or sys.argv[1] not in ("pipe", "serve", "-h", "--help"):
        sys.argv.insert(1, "pipe")

    args = parser.parse_args()

    if args.command == "serve":
        run_serve()
    else:
        run_cli(args)


if __name__ == "__main__":
    main()
