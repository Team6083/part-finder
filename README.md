# part-finder

Robotics parts price and stock lookup — CLI and HTTP API.
Supports WCP, AndyMark, FIRST Choice by AndyMark, REV Robotics, ThriftyBot, goBILDA, CTR Electronics, and Swerve Drive Specialties (URL only).

## Setup

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/Team6083/part-finder
cd part-finder
uv sync
uv run python main.py --help
```

The examples below say `python main.py`; run them as `uv run python main.py` (or activate `.venv`).

---

## CLI

Reads one SKU, UPC barcode, or URL per line from stdin.

```bash
echo "WCP-1838" | python main.py

# FIRST Choice by AndyMark, priced in credits
echo "fc-blowdup" | python main.py
echo "https://firstchoicebyandymark.com/everything" | python main.py --format tsv

# UPC-A (12 digits) or EAN-13 / GTIN-14 with leading zeros
echo "722787604379" | python main.py

printf "WCP-1838\nam-0255_15T\nREV-11-2159\n" | python main.py

# Mix of SKUs and direct URLs
printf "WCP-1838\nhttps://www.gobilda.com/1310-series-hyper-hub-8mm-rex-bore/\n" | python main.py

# Lines starting with # are ignored
cat parts.txt | python main.py
```

### Output formats

```bash
python main.py --format human   # default — readable block per item
python main.py --format json    # one JSON object per line
python main.py --format tsv     # TSV with header row
```

### Request delay

```bash
python main.py --delay 0.5   # 0.5s between requests (default: 1s)
python main.py --no-delay
```

### Verbose mode

```bash
python main.py -v          # also: python main.py serve -v
```

Logs to stderr which tool handled each lookup: the matched rule, cache hit/miss,
and any fallback (e.g. Storefront search → catalog). stdout is unchanged, so
`--format json` output stays machine-readable. (The server logs JSON on stdout instead; set
`LOG_LEVEL=debug` there.)

`pipe` reads one environment variable, `UPC_BUDGET` (see [docs/configuration.md](docs/configuration.md));
everything else is a flag.

### Caching

```bash
# Cache to a file: results for 10 minutes, SKU -> product URL for 7 days
python main.py --cache-file cache.json

# Custom TTLs (hours), 0 = never expire
python main.py --cache-file cache.json --cache-ttl 1 --map-ttl 24
python main.py --cache-file cache.json --cache-ttl 0
```

Two kinds of data are kept:

| Data | Holds | Default lifetime | `pipe` flag | `serve` variable |
|---|---|---|---|---|
| Results | full lookup result (price, stock) | 10 minutes | `--cache-ttl` | `CACHE_TTL` |
| URL map | SKU → product page URL | 7 days | `--map-ttl` | `CACHE_MAP_TTL` |

When a result expires, a URL map hit goes straight to the product page and skips the search. If that
page 404s or no longer has the SKU, the entry is dropped and the search runs again. An answer of "no such
product" is remembered for 10 minutes; upstream failures never are.

`pipe` does not cache unless given `--cache-file`. That file is safe for one process at a time.

`serve` always caches: in memory, or in the store named by `STORE_URL`, which survives restarts:

```bash
STORE_URL=sqlite:///data/part-finder.db uv run python main.py serve
```

SQLite is the only persistent backend so far. Others can be added behind the `Store` interface in `store.py`.

### When a store rate limits us or is down (`serve`)

- After a 429, nothing more is sent to that store until the cooldown ends: the store's `Retry-After`, or
  30 s doubling up to 15 min. A 429 from a Shopify store's website does not stop its API, which has its own limit.
- At most 2 requests at a time wait on one store, at least 0.2 s apart, and simultaneous lookups of the same SKU
  share one request.
- A lookup that fails upstream returns the last known result if it is at most `CACHE_MAX_STALE` old (7 days),
  marked `"stale": true`. `fetchedAt` says when the data was read. The deprecated `/lookup` cannot
  express this, so it reports the failure instead.

### Catalog crawl

AndyMark's search does not index its configurable products. When Storefront search finds no exact match at
AndyMark, ThriftyBot or CTRE, the store's whole product list is read through the same API (8 requests
for AndyMark) and every SKU's URL, price and stock is saved. The list answers for 24 hours before another unknown SKU
causes a new crawl. An interrupted crawl continues where it stopped.

### Checking the cache against live stores

`scripts/cache_smoke.py` starts `serve` (with `LOG_LEVEL=debug` on spare ports), queries each SKU three times
(cold, immediately again, after the result TTL expires) and reports from the server's JSON log which path served each one:
a fresh fetch, a result-cache hit, or a URL-map hit. It calls the real store sites, so it is a manual
check and is not run by CI or included in the Docker image.

```bash
python scripts/cache_smoke.py                  # default SKUs across all stores
python scripts/cache_smoke.py WCP-1810 am-3645 # only these
python scripts/cache_smoke.py --slow           # also an AndyMark SKU that forces the catalog crawl
```

---

## HTTP server

Everything the server needs is installed by `uv sync`. It is configured only through environment
variables (the `serve` command takes no flags), and an invalid setting stops it at startup with
every problem listed. See [docs/configuration.md](docs/configuration.md).

```bash
uv run python main.py serve                                  # API on :8080, ops on :9090
LISTEN_ADDR=127.0.0.1:8080 STORE_URL=sqlite:///tmp/part-finder.db uv run python main.py serve
```

**Intended for in-cluster use.** The only access control is the optional `API_KEY` (`X-API-Key`
header). If this service is ever exposed beyond the cluster, put it behind Keycloak JWT
authentication first, as our API standard requires for public APIs; the API key is not a
substitute.

### Docker

```bash
docker build --build-arg APP_VERSION=1.2.3 --build-arg APP_COMMIT=$(git rev-parse HEAD) -t part-finder .
docker run --rm --read-only -p 8080:8080 -p 9090:9090 part-finder
```

The image runs as `65532:65532`, works with a read-only root filesystem (a SQLite `STORE_URL` needs a
writable volume), exposes 8080 (API) and 9090 (ops), and runs `python main.py serve` as PID 1.
CI publishes `ghcr.io/team6083/part-finder`.

### Endpoints

API port (`LISTEN_ADDR`, default `:8080`). The full contract is [api/openapi.yaml](api/openapi.yaml)
(OpenAPI 3.1, generated from the app; there are no `/docs` or `/openapi.json` routes).

**Single lookup**
```
GET /api/v1/lookup?q=WCP-1838
GET /api/v1/lookup?q=722787604379
GET /api/v1/lookup?q=https://www.revrobotics.com/rev-11-2159/
```

**Batch lookup**
```
POST /api/v1/lookup
Content-Type: application/json

{"queries": ["WCP-1838", "am-0255_15T", "REV-11-2159"]}
```

Bodies are limited to 1 MiB (413), `queries` to `MAX_BATCH` entries of at most 2048 characters, and unknown
fields are rejected (400).

Ops port (`METRICS_LISTEN_ADDR`, default `:9090`; `off` disables it; never served on the API port):
`/healthz` (alive), `/readyz` (200; 503 once shutdown starts) and `/metrics` (Prometheus:
`part_finder_http_requests_total{route,method,status}`, `part_finder_http_request_duration_seconds{route,method}`).

The unversioned `GET /lookup` and `POST /lookup` are **deprecated** and keep their original response shape
(see below), but share the headers, limits and error format of everything else.

### Response

`GET` and `POST /api/v1/lookup` return `{"items": [...]}`; every item has the same shape:

```json
{
  "items": [{
    "query": "WCP-1838",
    "status": "ok",
    "name": "IP10 Torx Plus Bits (50mm Length, 2-Pack)",
    "sku": "WCP-1838",
    "price": "9.99",
    "inStock": true,
    "stockStatus": "in_stock",
    "source": "shopify_rest",
    "url": "https://wcproducts.com/products/wcp-1838",
    "error": null
  }]
}
```

A URL for a product with several variants returns one item per variant. `stockStatus` is `in_stock`,
`out_of_stock`, `preorder` or `unknown`.

**Errors** always look like `{"error": {"code": "...", "message": "...", "details": {}}}`:

| Case | HTTP | `code` |
|---|---|---|
| Invalid request (`details.fields[]` of `{field, code, message}`, e.g. `queries[2]`) | 400 | `invalid_request` |
| `GET`: input no store handles (field `q`, code `invalid`) | 400 | `invalid_request` |
| Missing or wrong `X-API-Key` (only when `API_KEY` is set) | 401 | `unauthenticated` |
| `GET`: the store has no such part; or no such route | 404 | `not_found` |
| Wrong method (`Allow` lists every method of the path) | 405 | `method_not_allowed` |
| Body over 1 MiB | 413 | `payload_too_large` |
| Unexpected error | 500 | `internal_error` |
| `GET`: the store failed | 503 | `upstream_unavailable` |
| `GET`: the store timed out | 504 | `upstream_timeout` |

`POST /api/v1/lookup` is `200` even when some or all lookups fail: such an item has `"status": "error"` and
`"error": {"code", "message"}` with the same `code` values as above. Messages are fixed strings; nothing from
the store or the server's internals is returned.

Every response carries `X-App-Version`, `X-App-Commit` (from `APP_VERSION`/`APP_COMMIT`), `X-Request-ID`
(a sane incoming value is kept, otherwise one is generated) and `X-Content-Type-Options: nosniff`. There is no CORS.

**Deprecated `/lookup`** returns a bare array with snake_case fields and HTTP 200, failures as items:

```json
[{"status": "ok", "name": "...", "sku": "WCP-1838", "price": "9.99", "in_stock": true,
  "stock_status": "in_stock", "source": "shopify_rest", "url": "...", "error": ""}]
```

with `error` one of `not found`, `unsupported input`, `upstream error` on a failed item.

### Logs

One JSON object per line on stdout (uvicorn's included). Each request logs `msg=http_request` with `method`,
`route` (the template, not the path), `status`, `duration_ms` and `request_id`; the request id is also on
warnings the lookup raises. Query strings, API keys and tokens are never logged (URLs in messages are cut at
the `?`). `LOG_LEVEL=debug` adds which tool handled each lookup.

### Shutdown

On SIGTERM `/readyz` returns 503 at once, the API keeps accepting connections for about 5 seconds (time for
Kubernetes to take the pod out of the endpoints), then it stops accepting and waits up to `SHUTDOWN_TIMEOUT`
for requests in flight. Lookups still running after that are abandoned and the process exits. Set `terminationGracePeriodSeconds` above `SHUTDOWN_TIMEOUT` + 5s. Any startup
failure, including a port in use, exits with code 1.

### Outbound requests (SSRF)

The server only fetches the store hostnames named in `rules.py`, matched exactly (`www.` and apex are listed
separately; a subdomain is not the store), on the default http/https ports. This is checked for the first
request and for every redirect hop, for both page fetches and Storefront GraphQL calls. Connections go only to
public IP addresses: the address a socket is opened to is the one that was checked, so loopback, private,
link-local (including cloud metadata), multicast, reserved and IPv4-mapped IPv6 addresses are refused even if
a hostname resolves to one. Proxy environment variables are ignored, TLS is verified, and responses are capped
at 5 MB. (`pipe` has no such limits: its generic URL fallback fetches any URL you give it.)

---

## Supported stores

| SKU format | Store | Method |
|---|---|---|
| `WCP-XXXX` | [West Coast Products](https://wcproducts.com) | Shopify product by handle (SKU = handle), Storefront search fallback |
| `am-XXXX` / `am-XXXX_VAR` | [AndyMark](https://www.andymark.com) | Shopify Storefront search, catalog fallback |
| `fc-…` (e.g. `fc-blowdup`) | [FIRST Choice by AndyMark](https://firstchoicebyandymark.com/everything) | Product page by SKU or URL, or the `/everything` listing |
| `REV-XX-XXXX` | [REV Robotics](https://www.revrobotics.com) | JSON-LD (SKU = URL handle) |
| `TTB-XXXX` | [ThriftyBot](https://www.thethriftybot.com) | Shopify Storefront search, catalog fallback |
| `XXXX-XXXX-XXXX` | [goBILDA](https://www.gobilda.com) | BigCommerce search + JSON-LD |
| `XX-XXXXXX` (e.g. `14-806777`) | [CTR Electronics](https://store.ctr-electronics.com) | Shopify Storefront search, catalog fallback. Only CTRE's own `XX-XXXXXX` parts; bundles (`BDL-…`), licenses (`LIC-…`) and gift cards by URL. Resold `WCP-XXXX` SKUs go to WCP |
| `XXXXXXXXXXXX` (12–14 digits) | UPC / EAN barcode: goBILDA, then REV Robotics | BigCommerce search by UPC, verified against the page's UPC (and, on REV variant pages, each option's UPC) |
| (URL only) | [Swerve Drive Specialties](https://www.swervedrivespecialties.com) | Shopify product by handle — products have no SKUs, so only product URLs are accepted |

For `source=first_choice`, `price` is in **FIRST Choice Credits**. A product URL returns the
FIRST Choice number and uses **Qty Available** for stock, excluding units held in carts.
Bare SKUs work when the lowercase SKU is the URL slug. The `/everything` URL returns one item
per product on the page in a single request. It uses the listing's sold-out marker and takes
the SKU from `fc-` URL slugs. Other slugs leave `sku` empty. Look up the returned product URL
for the exact SKU and availability.

UPC lookup only covers goBILDA and REV Robotics. AndyMark and ThriftyBot have no barcodes
set on their products. WCP does set Shopify variant barcodes, but UPC lookup there isn't implemented yet.
On goBILDA, only the UPC of a page's default variant is found: its option labels carry no
SKU, so options are not queried. 13- and 14-digit codes with leading zeros are reduced to the
12-digit UPC-A before searching. One UPC lookup can check several candidate pages and each of
their options, so it stops starting new requests after `UPC_BUDGET` (default 30s).
With a cache, the UPC → product page mapping goes in the URL map like SKUs do.

Direct URLs from any supported store are also accepted.
On Shopify stores (WCP, AndyMark, ThriftyBot, CTRE, SDS), a URL with `?variant=<id>` returns only
that variant; without it every variant is returned, each with its own `?variant=` URL.
On the CLI, unknown URLs fall back to auto-detection (Shopify product lookup or JSON-LD). `serve` never
fetches hosts that no rule names: unknown URLs and unmatched inputs are rejected (`GET` 400, a batch item with
`invalid_request`).

Shopify products are read through the Storefront GraphQL API (`product(handle:)`, always over
https). The theme's `/products/{handle}.js` is only used when the API call itself fails (logged
as a warning): stores' Cloudflare bot protection answers 429 to `.js` from datacenter IPs, while
the API stays reachable. `source` is `shopify_rest` either way. If the API says no product has
that handle, the lookup is `not found` without trying `.js`, so an old handle that the store
redirects to a renamed product is not followed.

---

## Adding a new store

Edit `rules.py` and add a `Rule` to `build_rules()`.

```python
# Shopify — SKU is the URL handle (like WCP)
Rule(w(ShopifyHandleTool("https://example.com")),
     sku(r"^ex-\d+$"), domain("www.example.com", "example.com"))

# Shopify — SKU is not the handle (like AndyMark): search, then the full catalog
Rule(w(storefront("https://example.com")),
     sku(r"^ex-\d+"), domain("www.example.com", "example.com"))

# BigCommerce — search-based (like goBILDA)
Rule(w(BigCommerceSearchTool("https://example.com")),
     sku(r"^\d{4}-\d{4}$"), domain("www.example.com", "example.com"))
```

A `Rule` accepts any number of `sku(pattern)` (regex) and `domain(host, ...)` conditions.
`domain()` takes plain hostnames and matches a URL whose hostname is exactly one of them: list the
`www.` and apex variants (`domain("www.example.com", "example.com")`); `evil.example.com` and
`notexample.com` do not match. In `serve` mode these hosts are also the only hosts the server will
fetch, including redirect targets, so a new store needs no other allowlist change.
When a cache is active (`--cache-file`, or always for `serve`), all rules are
automatically wrapped with `CachedTool`.

---

## Development

```bash
uv sync                                          # create .venv from uv.lock
uv run ruff check .                              # lint
uv run pytest                                    # tests (no network)
uv run python scripts/gen_openapi.py             # regenerate api/openapi.yaml after an API change
uv run python scripts/gen_openapi.py --check     # what CI runs
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## Project structure

```
part-finder/
├── main.py         # CLI entry point (`pipe`) and the `serve` command
├── serve.py        # server runner: API and ops listeners, signals, graceful shutdown
├── server.py       # FastAPI app: /api/v1/lookup and the deprecated /lookup
├── middleware.py   # request id, headers, body limit, access log, request metrics
├── errors.py       # the error format
├── ops.py          # /healthz, /readyz, /metrics
├── config.py       # environment variables, validated together
├── logging_setup.py# JSON logging
├── netguard.py     # outbound HTTP: public IPs only, no proxies
├── parsers.py      # HTTP fetch, Shopify Storefront API / .js, JSON-LD, FIRST Choice HTML
├── throttle.py     # per-store request limits and cooldowns after a 429
├── store.py        # Store interface; memory and SQLite backends
├── cache.py        # UrlMap; MemoryCache and FileCache under the simple stores
├── tools.py        # SearchTool and all store implementations
├── rules.py        # sku(), domain(), Rule, build_rules, resolve
├── formatters.py   # format_human, format_tsv
├── api/openapi.yaml
├── docs/configuration.md
├── scripts/        # gen_openapi.py, cache_smoke.py
├── tests/
├── pyproject.toml, uv.lock
└── Dockerfile
```
