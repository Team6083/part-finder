# Security policy

## Reporting a vulnerability

Please do not open a public issue for a security problem. Use GitHub's private vulnerability reporting:
open the repository's **Security** tab and choose **Report a vulnerability**. Include what you found,
how to reproduce it, and which version or commit you tested.

We aim to acknowledge a report within a few working days and will tell you when it is fixed.

## Supported versions

Only the latest release (and `main`) receives fixes.

## What this service defends against

`part-finder serve` fetches pages from a fixed set of store websites on behalf of its callers, so the
main risks are server-side request forgery and information leaks:

- Only the store hostnames listed in `rules.py` are fetched, matched exactly, on every redirect hop.
- Connections go only to public IP addresses (checked on the address actually connected to); proxy
  environment variables are ignored.
- Error responses never contain upstream text or internal details; logs never contain query strings,
  API keys or tokens.
- Request bodies are limited to 1 MiB and batches to `MAX_BATCH` entries.

The service is meant to run inside a cluster. Its optional `API_KEY` is a shared secret, not user
authentication; do not expose it publicly without an authenticating proxy in front.

Dependencies are scanned with `pip-audit` on `main` and weekly, and new vulnerable dependencies fail pull requests.
