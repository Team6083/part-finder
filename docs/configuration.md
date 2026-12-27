# Configuration

`main.py serve` (the HTTP service) is configured only through environment variables. They are all
parsed and validated at startup by `config.py`: every problem is printed to stderr in one go and the
process exits with code 1. When it starts, it logs one `info` line (`msg=config`) with the effective
settings; secrets appear only as `set` or `unset`.

An empty value counts as unset. Durations use Go syntax (`500ms`, `30s`, `10m`, `1h30m`) plus a `d`
unit (`7d`); a bare number is not accepted, except `0` where the table says it is meaningful.

| Variable | Default | Meaning |
|---|---|---|
| `LISTEN_ADDR` | `:8080` | API listener: `[host]:port`, `[::1]:port` for IPv6. An empty host means all IPv4 interfaces. |
| `METRICS_LISTEN_ADDR` | `:9090` | Ops listener for `/healthz`, `/readyz`, `/metrics`. `off` disables it. Must differ from `LISTEN_ADDR`. |
| `LOG_LEVEL` | `info` | `debug`, `info`, `warn` or `error`. `debug` logs which tool handled each lookup. |
| `SHUTDOWN_TIMEOUT` | `30s` | How long in-flight requests may take after the 5 s drain that follows SIGTERM. Keep `terminationGracePeriodSeconds` above this plus 5 s. |
| `API_KEY` | unset | If set, API calls must send `X-API-Key: <value>` (constant-time compare), else 401. Unset means no authentication. Secret. |
| `MAX_BATCH` | `50` | Maximum `queries` in one batch lookup (integer >= 1). More is a 400. |
| `UPC_BUDGET` | `30s` | Time one UPC/EAN lookup may spend across stores before it stops starting new requests; a timeout is a 504 / `upstream_timeout`. Must be greater than zero. |
| `CACHE_MAX_ENTRIES` | `10000` | Results (and, separately, misses) kept by the in-memory store; least recently used are evicted (integer >= 1). Ignored with `STORE_URL`. |
| `STORE_URL` | unset | Where results, URLs, catalog progress and cooldowns are kept. Unset: in memory, lost on restart. `sqlite:///absolute/path.db`: a SQLite file (see [Storage](#storage)). |
| `CACHE_TTL` | `10m` | How long a price/stock result is served from the cache. `0` never expires. |
| `CACHE_MAP_TTL` | `7d` | How long a SKU-to-product-URL mapping is kept. `0` never expires. |
| `CACHE_MAX_STALE` | `7d` | When a store cannot be reached, how old an expired result may be and still be returned (with `stale: true`). `off` returns the error instead. |
| `SHOPIFY_STOREFRONT_API_VERSION` | `2026-07` | Shopify Storefront API version, `YYYY-MM` or `unstable`. |
| `APP_VERSION` | `dev` | Release version, set by the image build (`--build-arg`). Sent as `X-App-Version` and logged at startup. |
| `APP_COMMIT` | `unknown` | Commit SHA, set by the image build. Sent as `X-App-Commit`. |

## Storage

With `STORE_URL=sqlite:///data/part-finder.db`:

- Mount a volume at `/data`, writable by UID/GID 65532 (`fsGroup: 65532`). The directory must exist. SQLite also
  writes `-wal` and `-shm` files next to the database, so use block storage, not NFS.
- Run one replica with `strategy: Recreate`. Request spacing and cooldowns are per process, so more replicas
  would also ask the stores for more than intended.
- The file only holds cached data. It needs no backup and can be deleted while the service is stopped.
  A damaged file, or one from a different schema version, stops startup with a message saying so.
- Records too old to be used are deleted about once an hour.

If the database fails while running, lookups continue without it and a warning is logged. A crawled catalog is
then kept in memory only. If the database cannot be read either, a SKU that only the catalog knows may answer
`upstream_unavailable` until it recovers.

## Renamed variables

These old names are no longer read. If one of them is set, startup fails and names the replacement (silently ignoring `PART_FINDER_API_KEY` would turn authentication off):

| Old | New |
|---|---|
| `PART_FINDER_API_KEY` | `API_KEY` |
| `PART_FINDER_MAX_BATCH` | `MAX_BATCH` |
| `PART_FINDER_UPC_BUDGET` | `UPC_BUDGET` (now a duration: `30s`, not `30`) |
| `PART_FINDER_CACHE_MAX_ENTRIES` | `CACHE_MAX_ENTRIES` |

`serve` no longer takes flags: `--host`/`--port` became `LISTEN_ADDR`, `--cache-file` became `STORE_URL`,
`--cache-ttl` (hours) became `CACHE_TTL`, `--map-ttl` (hours) became `CACHE_MAP_TTL`, `-v` became
`LOG_LEVEL=debug`. `--no-cache` has no equivalent: the server always caches.

## `pipe` mode

`pipe` is configured by its command-line flags (`--format`, `--delay`, `--cache-file`, ...; see
`python main.py pipe -h`) and logs to stderr with `-v`. It reads only `UPC_BUDGET` from the environment, and
it also refuses to run while one of the old names above is set.

## Health and shutdown

The API port never serves `/healthz`, `/readyz` or `/metrics`. `/readyz` turns 503 as soon as SIGTERM arrives;
the API keeps accepting connections for about 5 seconds, then drains.
