"""Native Anthropic Messages API adapter."""

import base64
import json
from typing import Any

import httpx

from app.domain.model_dispatcher import DiscoveryResult, InferenceSpec, PingSpec, VerifiedEndpoint
from app.services.ai_adapters.base import (
    AdapterError,
    classify_status,
    error_message,
    wrap_transport_error,
)

_VERSION = "2023-06-01"
_THINKING_BUDGET = {"low": 2048, "high": 6000}


def _base_root(base_url: str) -> str:
    return base_url.rstrip("/").removesuffix("/v1")


class AnthropicAdapter:
    def build_body(self, spec: InferenceSpec) -> dict[str, Any]:
        system = spec.system_prompt
        if spec.json_schema is not None:
            system += "\n\nReturn ONLY one valid JSON object (no markdown) matching this JSON schema:\n" + json.dumps(
                spec.json_schema
            )
        content: list[dict[str, Any]] = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": mime,
                    "data": base64.b64encode(data).decode("ascii"),
                },
            }
            for mime, data in spec.images
        ]
        content.append({"type": "text", "text": spec.user_text})
        body: dict[str, Any] = {
            "model": spec.model_id,
            "max_tokens": spec.max_output_tokens,
            "system": system,
            "messages": [{"role": "user", "content": content}],
        }
        budget = _THINKING_BUDGET.get(spec.thinking_level)
        if budget:
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            body["max_tokens"] = max(spec.max_output_tokens, budget + 2048)
        return body

    def _headers(self, endpoint: VerifiedEndpoint) -> dict[str, str]:
        return {"x-api-key": endpoint.api_key, "anthropic-version": _VERSION, "content-type": "application/json"}

    async def _post_messages(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, body: dict[str, Any], timeout_s: float
    ) -> str:
        url = f"{_base_root(endpoint.base_url)}/v1/messages"
        try:
            resp = await client.post(url, headers=self._headers(endpoint), json=body, timeout=timeout_s)
        except httpx.HTTPError as exc:
            raise wrap_transport_error(exc) from exc
        try:
            data: Any = resp.json()
        except ValueError:
            data = None
        if resp.status_code >= 400:
            raise classify_status(resp.status_code, error_message(data, f"HTTP {resp.status_code}"))
        try:
            text = "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
        except (KeyError, TypeError) as exc:
            raise AdapterError("Malformed Anthropic response.", kind="bad_output") from exc
        if not text.strip():
            raise AdapterError("Empty response from the model.", kind="bad_output")
        return text

    async def ping(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: PingSpec, *, timeout_s: float | None = None
    ) -> str:
        body: dict[str, Any] = {
            "model": spec.model_id,
            "max_tokens": spec.max_output_tokens,
            "system": "You are a connection tester. Answer briefly.",
            "messages": [{"role": "user", "content": [{"type": "text", "text": spec.prompt}]}],
        }
        return await self._post_messages(client, endpoint, body, min(timeout_s or endpoint.timeout, 15.0))

    async def complete(self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: InferenceSpec) -> str:
        return await self._post_messages(client, endpoint, self.build_body(spec), endpoint.timeout)

    async def discover(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, *, timeout_s: float | None = None
    ) -> DiscoveryResult:
        timeout = min(timeout_s or endpoint.timeout, 10.0)
        try:
            resp = await client.get(
                f"{_base_root(endpoint.base_url)}/v1/models", headers=self._headers(endpoint), timeout=timeout
            )
        except httpx.HTTPError as exc:
            raise wrap_transport_error(exc) from exc
        if resp.status_code >= 400:
            raise classify_status(resp.status_code, f"HTTP {resp.status_code}")
        try:
            items = resp.json().get("data", [])
        except (ValueError, AttributeError) as exc:
            raise AdapterError("Malformed model list response.", kind="bad_output") from exc
        ids = tuple(str(m.get("id", "")) for m in items if m.get("id"))
        return DiscoveryResult(model_ids=ids)
