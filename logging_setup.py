"""JSON logging for server mode: one object per line on stdout.

Every record carries the current request id (set by the HTTP middleware; copied into
worker threads by contextvars), and text is scrubbed of URL query strings and the API key
before it is written.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
from datetime import UTC, datetime

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)

# Python's WARNING is "warn" in the standard's vocabulary.
_LEVEL_NAMES = {"DEBUG": "debug", "INFO": "info", "WARNING": "warn", "ERROR": "error", "CRITICAL": "error"}
_LEVELS = {"debug": logging.DEBUG, "info": logging.INFO, "warn": logging.WARNING, "error": logging.ERROR}

# Everything a LogRecord has by default; anything else came in through `extra=`.
_STANDARD = frozenset(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime", "taskName"}

_URL_QUERY = re.compile(r"""(https?://[^\s"'<>?#]*)\?[^\s"'<>]*""", re.IGNORECASE)
_CREDENTIAL = re.compile(r"""(?i)\b(x-api-key|authorization|api[_-]?key|token|secret|password)(["']?\s*[:=]\s*["']?)[^\s"',;]+""")

_secrets: list[str] = []


def add_secret(value: str | None) -> None:
    """Mask this exact value wherever it shows up in log text."""
    if value and value not in _secrets:
        _secrets.append(value)


def scrub(text: str) -> str:
    text = _URL_QUERY.sub(r"\1?[redacted]", text)
    text = _CREDENTIAL.sub(r"\1\2[redacted]", text)
    for secret in _secrets:
        text = text.replace(secret, "[redacted]")
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": _LEVEL_NAMES.get(record.levelname, record.levelname.lower()),
            "msg": scrub(record.getMessage()),
            "logger": record.name,
        }
        request_id = getattr(record, "request_id", None) or request_id_var.get()
        if request_id:
            entry["request_id"] = request_id
        for key, value in vars(record).items():
            if key not in _STANDARD and key not in ("request_id", "color_message") and not key.startswith("_"):
                entry[key] = scrub(value) if isinstance(value, str) else value
        if record.exc_info:
            entry["exc"] = scrub(self.formatException(record.exc_info))
        return json.dumps(entry, ensure_ascii=False, default=str)


def configure(level: str) -> None:
    """Route every logger, uvicorn's included, through one JSON handler on stdout."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(_LEVELS[level])
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    # The service writes its own access log (no query strings); uvicorn's would add them.
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("urllib3").setLevel(logging.WARNING)
