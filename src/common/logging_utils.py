"""Structured JSON logging with correlation IDs.

Every log line is a single JSON object with a `correlation_id` field, so
CloudWatch Logs Insights (or `jq` locally) can filter an entire request's
log trail with one query: `fields @message | filter correlation_id = "..."`.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import time
import uuid

_CORRELATION_ID_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def new_correlation_id() -> str:
    return str(uuid.uuid4())


def normalize_correlation_id(value: object) -> str | None:
    """Return a bounded, safe client correlation ID, or None if invalid.

    Rejects control characters, whitespace, and overlong values so a client
    header cannot bloat logs/records or spoof structured log fields. Invalid
    values are ignored and callers generate a fresh UUID instead.
    """
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    if candidate and _CORRELATION_ID_PATTERN.fullmatch(candidate):
        return candidate
    return None


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created)),
            "level": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
        }
        correlation_id = getattr(record, "correlation_id", None)
        if correlation_id:
            payload["correlation_id"] = correlation_id
        order_id = getattr(record, "order_id", None)
        if order_id:
            payload["order_id"] = order_id
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_with_context(logger: logging.Logger, level: int, message: str, **context: str) -> None:
    logger.log(level, message, extra=context)
