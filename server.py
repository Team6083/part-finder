from __future__ import annotations

import hmac
import json
import logging
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, create_model
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from config import DEFAULT_MAX_BATCH
from errors import (
    FAILURES,
    MAX_BODY_BYTES,
    STATUS_CODES,
    ApiError,
    ErrorResponse,
    FieldError,
    error_body,
    field_error,
    fields_from_pydantic,
    invalid_request,
)
import throttle
from middleware import RequestContextMiddleware
from parsers import set_allowed_hosts
from rules import UnsupportedInput, allowed_hosts, build_rules, resolve
from store import Store
from throttle import Throttle
from tools import error_kind

log = logging.getLogger(__name__)

API_VERSION = "1.0.0"  # version of the HTTP contract in api/openapi.yaml, not of a release
MAX_QUERY_LEN = 2048

QueryStr = Annotated[str, StringConstraints(max_length=MAX_QUERY_LEN)]

# What a lookup failure says to a client, by kind. The real text goes to the server log only.
PUBLIC_MESSAGES = {
    "invalid_request": "unsupported input",
    "not_found": "not found",
    "timeout": "upstream timed out",
    "unavailable": "upstream unavailable",
    "internal": "internal error",
}
# The unversioned /lookup keeps the strings it has always returned.
LEGACY_MESSAGES = {"invalid_request": "unsupported input", "not_found": "not found"}


class ItemError(BaseModel):
    code: str = Field(description="An error code, as for a failed GET: `invalid_request`, `not_found`, "
                                  "`upstream_timeout`, `upstream_unavailable` or `internal_error`.")
    message: str


class LookupItem(BaseModel):
    query: str = Field(description="The input this item answers.")
    status: Literal["ok", "error"]
    name: str = ""
    sku: str = ""
    price: str = Field("", description="Decimal string, e.g. `9.99`. For source `first_choice`, the unit is FIRST Choice Credits.")
    inStock: bool | None = None
    stockStatus: str = Field("", description="`in_stock`, `out_of_stock`, `preorder` or `unknown`; empty on error.")
    source: str = ""
    url: str = ""
    fetchedAt: datetime | None = Field(None, description="When price and stock were read from the store (UTC); "
                                                         "null on error.")
    stale: bool = Field(False, description="True when the store could not be reached and this is an older "
                                           "answer, past its normal cache time. `fetchedAt` says how old.")
    error: ItemError | None = None


class LookupResponse(BaseModel):
    items: list[LookupItem]


class LegacyLookupResult(BaseModel):
    """The shape of the unversioned /lookup, unchanged since before /api/v1."""
    status: str
    name: str = ""
    sku: str = ""
    price: str = ""
    in_stock: bool | None = None
    stock_status: str = ""
    source: str = ""
    url: str = ""
    error: str = ""


def _item_from_result(query: str, result: dict) -> dict:
    at = result.get("fetched_at")
    return {
        "query": query, "status": "ok",
        "name": result.get("name", ""), "sku": result.get("sku", ""), "price": result.get("price", ""),
        "inStock": result.get("in_stock"), "stockStatus": result.get("stock_status", ""),
        "source": result.get("source", ""), "url": result.get("url", ""),
        "fetchedAt": datetime.fromtimestamp(at, UTC).replace(microsecond=0) if at else None,
        "stale": result.get("stale", False), "error": None,
    }


def _item_from_failure(query: str, kind: str) -> dict:
    return {"query": query, "status": "error", "error": {"code": FAILURES[kind][1], "message": PUBLIC_MESSAGES[kind]}}


ERROR_RESPONSES = {
    status: {"model": ErrorResponse, "description": message}
    for status, (_code, message) in STATUS_CODES.items()
}


def _responses(*statuses: int) -> dict:
    return {s: ERROR_RESPONSES[s] for s in statuses}


def create_app(store: Store | None = None, ttl: float | None = None,
               map_ttl: float | None = None, api_key: str | None = None,
               max_batch: int | None = None, upc_budget: float | None = None,
               max_stale: float | None = None, app_version: str = "dev", app_commit: str = "unknown") -> FastAPI:
    # No /docs, /redoc or /openapi.json routes: their scripts come from a CDN, which a strict
    # CSP forbids. The contract is committed as api/openapi.yaml (scripts/gen_openapi.py).
    app = FastAPI(
        title="Part Finder",
        summary="Robotics parts price and stock lookup.",
        description=(
            "Looks up a part by SKU, UPC/EAN barcode or product URL at the supported stores. "
            "The FIRST Choice /everything URL returns one item per listed product.\n\n"
            "Errors always use `{\"error\": {\"code\", \"message\", \"details\"}}`. The unversioned "
            "`/lookup` paths are deprecated and keep their original response shape."
        ),
        version=API_VERSION,
        docs_url=None, redoc_url=None, openapi_url=None,
    )
    max_batch = DEFAULT_MAX_BATCH if max_batch is None else max_batch
    if max_batch < 1:
        raise ValueError(f"max_batch must be >= 1, got {max_batch}")
    BatchRequest = create_model(
        "BatchRequest",
        __config__=ConfigDict(extra="forbid"),
        queries=(list[QueryStr], Field(max_length=max_batch, description="SKUs, UPC/EAN barcodes or product URLs.")),
    )
    rules = build_rules(store, ttl, map_ttl, upc_budget, max_stale)
    # Only store hosts may be fetched, including every redirect hop.
    set_allowed_hosts(allowed_hosts(rules))
    throttle.configure(Throttle(store))

    app.add_middleware(RequestContextMiddleware, app_version=app_version, app_commit=app_commit)

    # ── errors ────────────────────────────────────────────────────────────────
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        headers = dict(exc.headers or {})
        if isinstance(exc, ApiError):
            code, message, details = exc.code, exc.message, exc.details
        else:
            code, message = STATUS_CODES.get(exc.status_code, STATUS_CODES[500])
            details = {}
        if exc.status_code == 405:
            headers["Allow"] = _allowed_methods(app, request)
        return JSONResponse(error_body(code, message, details), status_code=exc.status_code, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        error = invalid_request(fields_from_pydantic(exc.errors(), drop_first=True))
        return JSONResponse(error_body(error.code, error.message, error.details), status_code=400)

    # ── auth ──────────────────────────────────────────────────────────────────
    api_key_header = APIKeyHeader(
        name="X-API-Key", scheme_name="ApiKeyAuth", auto_error=False,
        description="Required only when the server has API_KEY set.",
    )

    def require_key(key: str | None = Security(api_key_header)):
        if api_key and not hmac.compare_digest((key or "").encode(), api_key.encode()):
            raise ApiError(401)

    # ── lookups ───────────────────────────────────────────────────────────────
    def _lookup(q: str) -> tuple[list[dict], str | None]:
        """(results, failure kind). Results are the tools' dicts; the kind is a key of FAILURES."""
        try:
            search_fn, query = resolve(q, rules, allow_generic=False)
            result, error = search_fn(query)
        except UnsupportedInput:
            return [], "invalid_request"
        except Exception:
            log.exception("lookup crashed for %r", q)
            return [], "internal"
        if error:
            log.warning("lookup failed for %r: %s", q, error)
            return [], error_kind(error)
        return (result if isinstance(result, list) else [result]), None

    def _items(q: str) -> list[dict]:
        results, failure = _lookup(q)
        return [_item_from_failure(q, failure)] if failure else [_item_from_result(q, r) for r in results]

    def _legacy_items(q: str) -> list[dict]:
        results, failure = _lookup(q)
        if not failure and any(r.get("stale") for r in results):
            failure = "unavailable"  # this shape cannot say that the data is old, so don't pass it off as current
        if failure:
            return [{"status": "error", "url": q, "error": LEGACY_MESSAGES.get(failure, "upstream error")}]
        return [{"status": "ok", **r} for r in results]

    async def _queries(request: Request) -> list[str]:
        """The validated `queries` of a batch body. Reading the body enforces the 1 MiB limit."""
        raw = await request.body()
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):  # RecursionError: nested too deeply
            raise invalid_request([field_error("body", "invalid", "The body must be valid JSON.")]) from None
        try:
            return BatchRequest.model_validate(data).queries
        except ValidationError as e:
            raise invalid_request(fields_from_pydantic(e.errors())) from None

    # Routes are added straight to the app (not through include_router), so each one carries its
    # full path: the route template the metrics and the 405 Allow header need.
    auth = [Depends(require_key)]
    param_q = Query(..., max_length=MAX_QUERY_LEN, description="SKU, UPC/EAN barcode, or product URL")
    batch_body = {"required": True,
                  "content": {"application/json": {"schema": {"$ref": "#/components/schemas/BatchRequest"}}}}

    def lookup(q: str = param_q):
        """Returns every variant of the product when given a URL. A failure is an HTTP error:
        400 for input no store handles, 404 when the store has no such part, 503 or 504 when the
        store fails or is slow."""
        results, failure = _lookup(q)
        if failure:
            status, code = FAILURES[failure]
            details = {"fields": [field_error("q", "invalid", "Unsupported input.")]} if failure == "invalid_request" else {}
            raise ApiError(status, code, None if details else PUBLIC_MESSAGES[failure], details)
        return {"items": [_item_from_result(q, r) for r in results]}

    async def lookup_batch(request: Request):
        """Always 200 when the request itself is valid: a part that cannot be looked up is an item
        with `status` `error` and an `error` object, not a failed request."""
        queries = await _queries(request)
        results = await run_in_threadpool(lambda: [item for q in queries for item in _items(q)])
        return {"items": results}

    def legacy_lookup(q: str = param_q):
        """Deprecated: use `GET /api/v1/lookup`. Always 200 with a bare array; failures are items."""
        return _legacy_items(q)

    async def legacy_lookup_batch(request: Request):
        """Deprecated: use `POST /api/v1/lookup`. Results are flattened into one array."""
        queries = await _queries(request)
        return await run_in_threadpool(lambda: [item for q in queries for item in _legacy_items(q)])

    # (path, method, endpoint, operation id, summary, response model, error statuses, deprecated)
    for path, method, endpoint, op, summary, model, errors, deprecated in (
        ("/api/v1/lookup", "GET", lookup, "lookup", "Look up a part by SKU, barcode or URL",
         LookupResponse, (400, 401, 404, 405, 500, 503, 504), False),
        ("/api/v1/lookup", "POST", lookup_batch, "lookupBatch", "Look up several parts",
         LookupResponse, (400, 401, 405, 413, 500), False),
        # Unversioned paths kept for existing callers, with their original response shapes.
        ("/lookup", "GET", legacy_lookup, "legacyLookup", "Deprecated: look up a part",
         list[LegacyLookupResult], (400, 401, 405, 500), True),
        ("/lookup", "POST", legacy_lookup_batch, "legacyLookupBatch", "Deprecated: look up several parts",
         list[LegacyLookupResult], (400, 401, 405, 413, 500), True),
    ):
        app.add_api_route(
            path, endpoint, methods=[method], response_model=model, operation_id=op, summary=summary,
            responses=_responses(*errors), dependencies=auth, deprecated=deprecated or None,
            openapi_extra={"requestBody": batch_body} if method == "POST" else None,
        )

    # ── OpenAPI: describe the errors we really return, not FastAPI's default 422 ──
    def openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        from fastapi.openapi.utils import get_openapi
        spec = get_openapi(title=app.title, version=app.version, summary=app.summary,
                           description=app.description, routes=app.routes)
        for path in spec["paths"].values():
            for operation in path.values():
                operation["responses"].pop("422", None)
        schemas = spec["components"]["schemas"]
        for name in ("HTTPValidationError", "ValidationError"):
            schemas.pop(name, None)
        schemas["FieldError"] = FieldError.model_json_schema()
        schemas["BatchRequest"] = BatchRequest.model_json_schema()
        schemas["BatchRequest"]["description"] = (
            f"`queries` holds at most MAX_BATCH items (default {DEFAULT_MAX_BATCH}); the body at most "
            f"{MAX_BODY_BYTES} bytes. Unknown fields are rejected.")
        app.openapi_schema = spec
        return spec

    app.openapi = openapi
    return app


def _allowed_methods(app: FastAPI, request: Request) -> str:
    """Every method any route accepts on the request's path (the router reports only the first match)."""
    methods: set[str] = set()
    for route in app.router.routes:
        regex = getattr(route, "path_regex", None)
        if regex is not None and regex.match(request.url.path):
            methods |= set(getattr(route, "methods", None) or ())
    return ", ".join(sorted(methods))
