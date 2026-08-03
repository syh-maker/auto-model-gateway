from __future__ import annotations

import json
import logging
import os
import re
import sys
from typing import Any


_SECRET_RE = re.compile(r"(?i)(authorization|api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;]+")
_TOKEN_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bgh[opusr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\b(?:xox[baprs]-)[A-Za-z0-9-]{20,}\b"),
]


def _redact_text(value: str) -> str:
    result = _SECRET_RE.sub(r"\1=[REDACTED]", value)
    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub("[REDACTED_SECRET]", result)
    # Redact configured secret-like environment values even when an exception
    # prints the raw value without a label. Ignore very short values to avoid
    # destroying ordinary log text.
    for name, secret in os.environ.items():
        upper = name.upper()
        if not secret or len(secret) < 8:
            continue
        if any(marker in upper for marker in ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTH")):
            result = result.replace(secret, "[REDACTED_SECRET]")
    return result


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "message": _redact_text(record.getMessage()),
        }
        for key in ("request_id", "principal", "route", "provider", "status_code", "duration_ms"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = _redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging() -> None:
    level = os.getenv("AMG_LOG_LEVEL", "INFO").upper()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)


configure_logging()
