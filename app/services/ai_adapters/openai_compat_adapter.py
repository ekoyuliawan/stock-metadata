"""OpenAI-compatible Chat Completions adapter (9Router, OpenRouter, OpenAI, DeepSeek, GLM, Groq...)."""

import asyncio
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

_DEGRADE_HINTS = (
    "reasoning",
    "response_format",
    "json_schema",
    "json_object",
    "schema",
    "unsupported",
    "unknown parameter",
    "unrecognized",
    "not supported",
    "invalid parameter",
    "extra inputs",
    "streaming is not supported",
    "stream is not supported",
    "must be false",
)


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return ""


def _parse_sse_lines(lines: list[str] | Any) -> tuple[str, str]:
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith(":") or not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        if "error" in obj:
            err_obj = obj.get("error")
            raw_code = err_obj.get("code", "") if isinstance(err_obj, dict) else ""
            code = int(raw_code) if str(raw_code).isdigit() else 500
            raise classify_status(code, error_message(obj, "Upstream stream error."))
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            continue
        block = choices[0].get("delta") if isinstance(choices[0].get("delta"), dict) else choices[0].get("message")
        if not isinstance(block, dict):
            continue
        if txt := _content_to_text(block.get("content")):
            content_parts.append(txt)
        r_txt = block.get("reasoning_content") or block.get("reasoning")
        if isinstance(r_txt, str) and r_txt:
            reasoning_parts.append(r_txt)
    return "".join(content_parts), "".join(reasoning_parts)


def _extract_json_payload(data: Any) -> str:
    if isinstance(data, dict) and "error" in data:
        raise classify_status(500, error_message(data, "Upstream returned error payload."))
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise AdapterError("Malformed completion response.", kind="bad_output") from exc
    return _content_to_text(content)


class OpenAICompatAdapter:
    def build_body(
        self, spec: InferenceSpec, *, reasoning: bool, response_format: str, stream: bool = True
    ) -> dict[str, Any]:
        system = spec.system_prompt
        if spec.json_schema is not None:
            system += "\n\nReturn ONLY one valid JSON object (no markdown) matching this JSON schema:\n" + json.dumps(
                spec.json_schema
            )
        user_content: list[dict[str, Any]] = [
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"},
            }
            for mime, data in spec.images
        ]
        user_content.append({"type": "text", "text": spec.user_text})
        body: dict[str, Any] = {
            "model": spec.model_id,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_content}],
            "max_tokens": spec.max_output_tokens,
        }
        if stream:
            body["stream"] = True
        if reasoning and spec.thinking_level in ("low", "high"):
            body["reasoning_effort"] = spec.thinking_level
        if spec.json_schema is not None and response_format == "json_schema":
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "stock_metadata", "schema": spec.json_schema, "strict": False},
            }
        elif spec.json_schema is not None and response_format == "json_object":
            body["response_format"] = {"type": "json_object"}
        return body

    @staticmethod
    def _next_degraded_state(
        msg: str, reasoning: bool, response_format: str, stream: bool
    ) -> tuple[bool, str, bool] | None:
        if not any(h in msg.lower() for h in _DEGRADE_HINTS):
            return None
        if reasoning:
            return False, response_format, stream
        if response_format == "json_schema":
            return False, "json_object", stream
        if response_format == "json_object":
            return False, "none", stream
        if stream:
            return False, "none", False
        return None

    async def _read_response(self, resp: httpx.Response, ct: str) -> tuple[str, str]:
        if "text/event-stream" in ct:
            lines = [line async for line in resp.aiter_lines() if line]
            return _parse_sse_lines(lines)
        raw_str = (await resp.aread()).decode("utf-8", errors="replace").strip()
        if raw_str.startswith("data:") or "\ndata:" in raw_str:
            return _parse_sse_lines(raw_str.splitlines())
        try:
            data: Any = json.loads(raw_str)
        except ValueError as exc:
            snippet = raw_str[:120].replace("\n", " ")
            raise AdapterError(f"Malformed completion response ({snippet}).", kind="bad_output") from exc
        return _extract_json_payload(data), ""

    async def _attempt_variant(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        req_timeout: httpx.Timeout,
        total_budget: float,
    ) -> tuple[int, str, str]:
        try:
            async with asyncio.timeout(total_budget):
                async with client.stream("POST", url, headers=headers, json=body, timeout=req_timeout) as resp:
                    if resp.status_code >= 400:
                        raw_err = (await resp.aread()).decode("utf-8", errors="replace")
                        return resp.status_code, raw_err, ""
                    ct = resp.headers.get("content-type", "").lower()
                    text, reasoning_fallback = await self._read_response(resp, ct)
                    return resp.status_code, text, reasoning_fallback
        except TimeoutError as exc:
            raise AdapterError("Request timed out.", kind="transient", http_status=408) from exc
        except httpx.HTTPError as exc:
            raise wrap_transport_error(exc) from exc

    async def ping(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: PingSpec, *, timeout_s: float | None = None
    ) -> str:
        url = f"{endpoint.base_url.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {endpoint.api_key}", "Content-Type": "application/json"}
        body: dict[str, Any] = {
            "model": spec.model_id,
            "messages": [
                {"role": "system", "content": "You are a connection tester. Answer briefly."},
                {"role": "user", "content": [{"type": "text", "text": spec.prompt}]},
            ],
            "max_tokens": spec.max_output_tokens,
        }
        effective = min(timeout_s or endpoint.timeout, 15.0)
        req_timeout = httpx.Timeout(connect=10.0, read=effective, write=15.0, pool=10.0)
        status, payload_text, _ = await self._attempt_variant(
            client, url, headers, body, req_timeout, min(effective + 5.0, 20.0)
        )
        if status >= 400:
            try:
                err_data: Any = json.loads(payload_text)
            except ValueError:
                err_data = None
            raise classify_status(status, error_message(err_data, payload_text[:300] or f"HTTP {status}"))
        if not payload_text.strip():
            raise AdapterError("Empty response from the model.", kind="bad_output")
        return payload_text

    async def complete(self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, spec: InferenceSpec) -> str:
        url = f"{endpoint.base_url.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {endpoint.api_key}", "Content-Type": "application/json"}
        reasoning, response_format, stream = True, "json_schema", True
        req_timeout = httpx.Timeout(connect=15.0, read=endpoint.timeout, write=30.0, pool=15.0)
        total_budget = max(endpoint.timeout * 2.0, 150.0)
        for _ in range(5):
            body = self.build_body(spec, reasoning=reasoning, response_format=response_format, stream=stream)
            status, payload_text, reasoning_fallback = await self._attempt_variant(
                client, url, headers, body, req_timeout, total_budget
            )
            if status >= 400:
                try:
                    err_data: Any = json.loads(payload_text)
                except ValueError:
                    err_data = None
                msg = error_message(err_data, payload_text[:300] or f"HTTP {status}")
                degraded = self._next_degraded_state(msg, reasoning, response_format, stream) if status == 400 else None
                if degraded is not None:
                    reasoning, response_format, stream = degraded
                    continue
                raise classify_status(status, msg)
            text = payload_text
            if not text.strip() and "{" in reasoning_fallback and "}" in reasoning_fallback:
                text = reasoning_fallback
            if not text.strip():
                raise AdapterError("Empty response from the model.", kind="bad_output")
            return text
        raise AdapterError("Provider rejected all request variants.", kind="bad_request", http_status=400)

    async def discover(
        self, client: httpx.AsyncClient, endpoint: VerifiedEndpoint, *, timeout_s: float | None = None
    ) -> DiscoveryResult:
        timeout = min(timeout_s or endpoint.timeout, 10.0)
        try:
            resp = await client.get(
                f"{endpoint.base_url.rstrip('/')}/models",
                headers={"Authorization": f"Bearer {endpoint.api_key}"},
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            raise wrap_transport_error(exc) from exc
        if resp.status_code >= 400:
            raise classify_status(resp.status_code, f"HTTP {resp.status_code}")
        try:
            data = resp.json().get("data", [])
        except (ValueError, AttributeError) as exc:
            raise AdapterError("Malformed model list response.", kind="bad_output") from exc
        ids: list[str] = []
        vision_map: dict[str, bool] = {}
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                mid = str(item["id"])
                ids.append(mid)
                caps = item.get("capabilities")
                if isinstance(caps, dict) and "vision" in caps:
                    vision_map[mid] = bool(caps["vision"])
        return DiscoveryResult(model_ids=tuple(ids), vision_map=vision_map)
