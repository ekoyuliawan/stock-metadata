"""Provider-agnostic request/response types and the flag-free adapter protocol."""

import re
from typing import Protocol

import httpx

from app.domain.model_dispatcher import DiscoveryResult, InferenceSpec, PingSpec, VerifiedEndpoint

__all__ = [
    "AdapterError",
    "DiscoveryResult",
    "InferenceSpec",
    "PingSpec",
    "ProviderAdapter",
    "VerifiedEndpoint",
    "classify_status",
    "error_message",
    "humanize_adapter_error",
    "wrap_transport_error",
]

_RESET_AFTER_RE = re.compile(r"(?:reset|retry)\s+(?:after|in)\s+(\d+(?:\.\d+)?)\s*s", re.IGNORECASE)


class AdapterError(Exception):
    """kind: rate_limit | transient | auth | bad_request | bad_output | unsupported_media."""

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        http_status: int = 0,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.http_status = http_status
        self.retry_after_seconds = retry_after_seconds

    @property
    def retryable(self) -> bool:
        return self.kind in {"rate_limit", "transient", "auth", "bad_output"}

    @property
    def cooldown_seconds(self) -> int:
        if self.kind == "rate_limit":
            return 120
        if self.kind == "transient":
            return 30
        if self.kind == "auth":
            return 300
        return 0


class ProviderAdapter(Protocol):
    async def discover(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, *, timeout_s: float | None = None
    ) -> DiscoveryResult: ...

    async def ping(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: PingSpec, *, timeout_s: float | None = None
    ) -> str: ...

    async def complete(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: InferenceSpec
    ) -> str: ...


def _parse_retry_after(message: str) -> float | None:
    m = _RESET_AFTER_RE.search(message)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def classify_status(status: int, message: str) -> AdapterError:
    low = message.lower()
    retry_after = _parse_retry_after(message)
    if status in (401, 403):
        return AdapterError(message, kind="auth", http_status=status)
    if status in (408, 500, 502, 503, 504, 529) or "high demand" in low or "overloaded" in low:
        return AdapterError(message, kind="transient", http_status=status, retry_after_seconds=retry_after)
    if status == 429 or "quota" in low or "rate limit" in low or "resource_exhausted" in low:
        return AdapterError(message, kind="rate_limit", http_status=status or 429, retry_after_seconds=retry_after)
    return AdapterError(message, kind="bad_request", http_status=status)


def error_message(data: object, fallback: str) -> str:
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return str(err["message"])
        if isinstance(err, str):
            return err
        if isinstance(data.get("message"), str):
            return str(data["message"])
    return fallback


def wrap_transport_error(exc: httpx.HTTPError) -> AdapterError:
    if isinstance(exc, httpx.TimeoutException):
        return AdapterError("Request timed out.", kind="transient", http_status=408)
    return AdapterError(f"Network error: {type(exc).__name__}", kind="transient", http_status=0)


def humanize_adapter_error(err: AdapterError) -> str:
    """Convert internal AdapterError into clear end-user text without raw kind prefixes."""
    msg = (err.message or "").strip()
    if err.kind == "auth":
        status = err.http_status or 401
        return f"Authentication rejected (HTTP {status}): {msg or 'Verify your API key.'}"
    if err.kind == "rate_limit":
        status = err.http_status or 429
        return f"Rate limit reached (HTTP {status}): {msg or 'Wait briefly before retrying.'}"
    if err.http_status == 408 or "timed out" in msg.lower():
        return "Request timed out waiting for the upstream model."
    if err.http_status == 0 and msg.lower().startswith("network error:"):
        return f"Could not reach endpoint ({msg}). Verify Base URL and network access."
    return msg or "Upstream provider request failed."
