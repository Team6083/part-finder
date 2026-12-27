"""Cross-cutting HTTP behaviour for every response of the API port, errors included:
request id, version and nosniff headers, the 1 MiB body limit (on streamed bytes too),
the access log and the Prometheus request metrics.

Written as plain ASGI so a response produced anywhere, even by a crash, passes through it.
"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid

from prometheus_client import Counter, Histogram

from errors import MAX_BODY_BYTES, ApiError, error_body
from logging_setup import request_id_var

log = logging.getLogger(__name__)
access_log = logging.getLogger("part_finder.access")

REQUESTS = Counter("part_finder_http_requests_total", "HTTP requests handled.", ["route", "method", "status"])
DURATION = Histogram("part_finder_http_request_duration_seconds", "HTTP request duration.", ["route", "method"])

UNMATCHED_ROUTE = "unmatched"  # one label value for every path that matches no route
KNOWN_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
OTHER_METHOD = "OTHER"

_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._\-]{1,64}")


def accept_request_id(value: str | None) -> str:
    """The caller's X-Request-ID if it is short and plain, else a fresh one."""
    if value and _SAFE_REQUEST_ID.fullmatch(value):
        return value
    return uuid.uuid4().hex


class RequestContextMiddleware:
    def __init__(self, app, app_version: str, app_commit: str):
        self.app = app
        self._version = app_version
        self._commit = app_commit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        request_id = accept_request_id(headers.get("x-request-id"))
        token = request_id_var.set(request_id)
        start = time.perf_counter()
        status = 500
        started = False
        received = 0

        async def send_wrapper(message):
            nonlocal status, started
            if message["type"] == "http.response.start":
                started = True
                status = message["status"]
                extra = [
                    (b"x-app-version", self._version.encode("latin-1", "replace")),
                    (b"x-app-commit", self._commit.encode("latin-1", "replace")),
                    (b"x-request-id", request_id.encode("ascii")),
                    (b"x-content-type-options", b"nosniff"),
                ]
                names = {n for n, _ in extra}
                message = {**message, "headers": [
                    (k, v) for k, v in message.get("headers", []) if k.lower() not in names] + extra}
            await send(message)

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    raise too_large()
            return message

        try:
            length = headers.get("content-length", "")
            if length.isascii() and length.isdigit() and int(length) > MAX_BODY_BYTES:
                await self._respond(send_wrapper, too_large())
            else:
                await self.app(scope, limited_receive, send_wrapper)
        except ApiError as e:  # raised from the body limit while no handler caught it
            if started:
                raise
            await self._respond(send_wrapper, e)
        except Exception:
            log.exception("unhandled exception")
            if started:
                raise
            await self._respond(send_wrapper, ApiError(500))
        finally:
            elapsed = time.perf_counter() - start
            route = getattr(scope.get("route"), "path", None) or UNMATCHED_ROUTE
            method = scope["method"].upper() if scope["method"].upper() in KNOWN_METHODS else OTHER_METHOD
            REQUESTS.labels(route, method, str(status)).inc()
            DURATION.labels(route, method).observe(elapsed)
            access_log.info("http_request", extra={
                "method": method, "route": route, "status": status,
                "duration_ms": int(elapsed * 1000), "request_id": request_id,
            })
            request_id_var.reset(token)

    @staticmethod
    async def _respond(send, error: ApiError):
        body = json.dumps(error_body(error.code, error.message, error.details), separators=(",", ":")).encode()
        await send({"type": "http.response.start", "status": error.status_code, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
            (b"connection", b"close"),
        ]})
        await send({"type": "http.response.body", "body": body})


def too_large() -> ApiError:
    return ApiError(413, details={"maxBytes": MAX_BODY_BYTES})
