"""Structured JSON logging with request-id correlation."""

import logging
import re
from collections.abc import MutableMapping
from contextvars import ContextVar
from typing import Any

import structlog

request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")
_SECRET_QUERY_RE = re.compile(r"([?&](?:key|api_key|access_token|token)=)([^&\s\"']+)", re.IGNORECASE)
_SECRET_TOKEN_RE = re.compile(r"\b(?:AIza[0-9A-Za-z_-]{16,}|sk-[0-9A-Za-z_-]{12,}|Bearer\s+[0-9A-Za-z._-]{12,})")
_SENSITIVE_DETAIL_KEYS = frozenset(
    {"secret", "password", "token", "api_key", "raw_key", "encrypted_key", "authorization"}
)


def redact_secret_query(text: str) -> str:
    return _SECRET_QUERY_RE.sub(r"\1***REDACTED***", text)


def _sanitize_value(val: Any) -> Any:
    if isinstance(val, dict):
        return {
            str(k): (
                "***REDACTED***"
                if any(s in str(k).lower() for s in _SENSITIVE_DETAIL_KEYS)
                else _sanitize_value(v)
            )
            for k, v in val.items()
        }
    if isinstance(val, list):
        return [_sanitize_value(item) for item in val]
    if isinstance(val, str):
        return _SECRET_TOKEN_RE.sub("***REDACTED***", redact_secret_query(val))
    return val


def sanitize_log_details(details: Any) -> dict[str, Any]:
    """Return a JSON-safe copy of log details with query secrets and token prefixes masked."""
    if not isinstance(details, dict):
        return {}
    sanitized = _sanitize_value(details)
    return sanitized if isinstance(sanitized, dict) else {}


class _SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secret_query(record.msg)
        if isinstance(record.args, dict):
            record.args = {
                k: (redact_secret_query(str(v)) if _SECRET_QUERY_RE.search(str(v)) else v)
                for k, v in record.args.items()
            }
        elif isinstance(record.args, tuple):
            record.args = tuple(
                redact_secret_query(str(v)) if _SECRET_QUERY_RE.search(str(v)) else v
                for v in record.args
            )
        return True


def _add_request_id(_: Any, __: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    event_dict["request_id"] = request_id_ctx.get()
    return event_dict


def sanitize_structlog_event(_: Any, __: str, event_dict: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """Redact sensitive keys and query tokens in every structured log record."""
    for key in list(event_dict.keys()):
        if key in ("event", "level", "timestamp", "request_id"):
            continue
        if any(s in key.lower() for s in _SENSITIVE_DETAIL_KEYS):
            event_dict[key] = "***REDACTED***"
        else:
            event_dict[key] = _sanitize_value(event_dict[key])
    return event_dict


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO), format="%(message)s")
    redactor = _SecretRedactingFilter()
    for target in (logging.getLogger(), logging.getLogger("httpx"), logging.getLogger("httpcore")):
        if not any(isinstance(f, _SecretRedactingFilter) for f in target.filters):
            target.addFilter(redactor)
    for handler in logging.getLogger().handlers:
        if not any(isinstance(f, _SecretRedactingFilter) for f in handler.filters):
            handler.addFilter(redactor)
    if level.upper() != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            _add_request_id,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            sanitize_structlog_event,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, level.upper(), logging.INFO)),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str = "app") -> Any:
    return structlog.get_logger(name)
