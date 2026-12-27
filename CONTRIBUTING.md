# Contributing

## Setup

Requires Python 3.13 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

## Before you open a pull request

```bash
uv run ruff check .
uv run pytest
uv run python scripts/gen_openapi.py --check
```

CI runs the same three, builds the Docker image (without pushing it) and reviews new dependencies.

- Tests must not call the real store sites. Mock `netguard.http_get` / `netguard.http_post` (the single
  place outbound requests go through). `scripts/cache_smoke.py` is the manual live check.
- If you change the HTTP API, regenerate the contract with `uv run python scripts/gen_openapi.py` and commit
  `api/openapi.yaml`. CI fails when it is out of date.
- Dependencies are declared in `pyproject.toml` and locked in `uv.lock`; commit both. Check that a new
  package is the genuine one (name, maintainers, repository) before adding it.
- Configuration is environment variables only, parsed in `config.py` and documented in
  `docs/configuration.md`; update both when you add one.

## Adding a store

See "Adding a new store" in the README. Every hostname a store may use, `www.` and apex separately,
goes in its `domain(...)`: in server mode that list is also the fetch allowlist.

## Releases

Create a GitHub Release; creating it makes the tag `vX.Y.Z` (strict semver, `vX.Y.Z-rc.N` for a pre-release).
Do not push tags directly. The workflow publishes `ghcr.io/team6083/part-finder` with the tags `X.Y.Z`, `X.Y`
and `latest` (a pre-release gets only `X.Y.Z-rc.N`). Put breaking changes and upgrade notes in the Release notes;
the repository keeps no CHANGELOG.

Image signing and SBOMs are enabled by setting the repository variable `ENABLE_SIGNING` to `true`.
