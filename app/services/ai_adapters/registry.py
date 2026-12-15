"""Adapter lookup by provider protocol."""

from app.core.exceptions import DomainValidationError
from app.services.ai_adapters.anthropic_adapter import AnthropicAdapter
from app.services.ai_adapters.base import ProviderAdapter
from app.services.ai_adapters.gemini_adapter import GeminiAdapter
from app.services.ai_adapters.openai_compat_adapter import OpenAICompatAdapter

_ADAPTERS: dict[str, ProviderAdapter] = {
    "gemini_native": GeminiAdapter(),
    "openai_compatible": OpenAICompatAdapter(),
    "anthropic_native": AnthropicAdapter(),
}


def get_adapter(protocol: str) -> ProviderAdapter:
    try:
        return _ADAPTERS[protocol]
    except KeyError as exc:
        raise DomainValidationError(f"Unsupported provider protocol: {protocol}") from exc
