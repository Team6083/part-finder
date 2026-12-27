"""The API's error format: {"error": {"code", "message", "details"}}.

Messages are fixed English strings. They never carry internals, validation input or
upstream text.
"""
from __future__ import annotations

from fastapi import HTTPException
from pydantic import BaseModel, Field

MAX_BODY_BYTES = 1024 * 1024  # 1 MiB request bodies

STATUS_CODES = {
    400: ("invalid_request", "The request is invalid."),
    401: ("unauthenticated", "A valid API key is required."),
    404: ("not_found", "The resource was not found."),
    405: ("method_not_allowed", "The method is not allowed for this path."),
    413: ("payload_too_large", "The request body is too large."),
    500: ("internal_error", "An internal error occurred."),
    503: ("upstream_unavailable", "An upstream service is unavailable."),
    504: ("upstream_timeout", "An upstream service timed out."),
}

# Lookup failure kinds (tools.error_kind, plus the server's own) -> (HTTP status, code).
FAILURES = {
    "invalid_request": (400, "invalid_request"),
    "not_found": (404, "not_found"),
    "timeout": (504, "upstream_timeout"),
    "unavailable": (503, "upstream_unavailable"),
    "internal": (500, "internal_error"),
}

FIELD_MESSAGES = {
    "required": "This field is required.",
    "invalid": "This value is invalid.",
    "too_long": "This value is too long.",
    "too_short": "This value is too short.",
    "unknown_field": "This field is not recognized.",
}

# pydantic error type -> the shared field codes
_PYDANTIC_CODES = {
    "missing": "required",
    "string_too_long": "too_long",
    "too_long": "too_long",
    "string_too_short": "too_short",
    "too_short": "too_short",
    "extra_forbidden": "unknown_field",
}


class FieldError(BaseModel):
    field: str = Field(description="JSON path of the offending value, e.g. `queries[2]`.")
    code: str = Field(description="`required`, `invalid`, `too_long`, `too_short` or `unknown_field`.")
    message: str


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict = Field(description="Extra data; `fields` (a list of FieldError) for `invalid_request`.")


class ErrorResponse(BaseModel):
    error: ErrorBody


class ApiError(HTTPException):
    """Raised anywhere to produce an error response in the standard format."""

    def __init__(self, status_code: int, code: str | None = None, message: str | None = None,
                 details: dict | None = None, headers: dict | None = None):
        default_code, default_message = STATUS_CODES.get(status_code, STATUS_CODES[500])
        super().__init__(status_code=status_code, headers=headers)
        self.code = code or default_code
        self.message = message or default_message
        self.details = details or {}


def error_body(code: str, message: str, details: dict | None = None) -> dict:
    return {"error": {"code": code, "message": message, "details": details or {}}}


def field_error(field: str, code: str, message: str | None = None) -> dict:
    return {"field": field, "code": code, "message": message or FIELD_MESSAGES.get(code, FIELD_MESSAGES["invalid"])}


def invalid_request(fields: list[dict]) -> ApiError:
    return ApiError(400, details={"fields": fields})


def json_path(loc) -> str:
    """('queries', 2) -> 'queries[2]'. An empty location is the whole body."""
    path = ""
    for part in loc:
        path += f"[{part}]" if isinstance(part, int) else (f".{part}" if path else str(part))
    return path or "body"


def fields_from_pydantic(errors, drop_first: bool = False) -> list[dict]:
    """Our field errors from pydantic's, without echoing its messages (they can quote input)."""
    out = []
    for err in errors:
        loc = err.get("loc", ())
        if drop_first:
            loc = loc[1:]
        out.append(field_error(json_path(loc), _PYDANTIC_CODES.get(err.get("type", ""), "invalid")))
    return out
