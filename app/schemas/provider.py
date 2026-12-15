"""Provider, key and model schemas."""

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.models.enums import HealthProbeStatus, ModelTier, ProviderProtocol, ThinkingLevel
from app.schemas.common import ORMModel

Protocol = ProviderProtocol
Tier = ModelTier
Thinking = ThinkingLevel
HealthStatus = HealthProbeStatus


class PresetOut(BaseModel):
    slug: str
    name: str
    protocol: str
    base_url: str
    note: str
    default_rpm: int


class ProviderIn(BaseModel):
    slug: str = Field(min_length=1, max_length=32)
    name: str = Field(min_length=1, max_length=80)
    protocol: Protocol
    base_url: str = Field(default="", max_length=500)
    peak_rpm: int = Field(default=10, ge=1, le=600)
    use_proxy: bool = False
    custom_proxy_url: str = Field(default="", max_length=500)
    is_active: bool = True
    sort_order: int = 0


class ProviderUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    base_url: str | None = Field(default=None, max_length=500)
    peak_rpm: int | None = Field(default=None, ge=1, le=600)
    use_proxy: bool | None = None
    custom_proxy_url: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None
    sort_order: int | None = None


class ApiKeyIn(BaseModel):
    label: str = Field(default="", max_length=80)
    raw_key: str = Field(min_length=1, max_length=500)


class ApiKeyOut(ORMModel):
    id: uuid.UUID
    label: str
    key_hint: str
    is_active: bool
    cooldown_until: datetime | None = None
    last_error: str | None = None
    total_requests: int
    total_failures: int


class ProviderOut(ORMModel):
    id: uuid.UUID
    owner_user_id: uuid.UUID | None = None
    slug: str
    name: str
    protocol: str
    base_url: str
    peak_rpm: int
    use_proxy: bool
    custom_proxy_url: str
    is_active: bool
    sort_order: int
    keys: list[ApiKeyOut] = Field(default_factory=list)


class ModelIn(BaseModel):
    provider_id: uuid.UUID
    model_id: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=80)
    tier: Tier
    thinking_level: Thinking = ThinkingLevel.HIGH
    fallback_priority: int = Field(default=100, ge=1, le=1000)
    allow_auto_fallback: bool = True
    supports_vision: bool = True
    supports_video: bool = False
    is_active: bool = True
    is_default: bool = False


class ModelUpdate(BaseModel):
    model_id: str | None = Field(default=None, min_length=1, max_length=120)
    label: str | None = Field(default=None, min_length=1, max_length=80)
    tier: Tier | None = None
    thinking_level: Thinking | None = None
    fallback_priority: int | None = Field(default=None, ge=1, le=1000)
    allow_auto_fallback: bool | None = None
    supports_vision: bool | None = None
    supports_video: bool | None = None
    is_active: bool | None = None
    is_default: bool | None = None


class ModelOut(ORMModel):
    id: uuid.UUID
    provider_id: uuid.UUID
    model_id: str
    label: str
    tier: str
    thinking_level: str
    fallback_priority: int
    allow_auto_fallback: bool
    supports_vision: bool
    supports_video: bool
    is_active: bool
    is_default: bool
    provider_name: str = ""
    platform: bool = True
    locked: bool = False
    cooling_down: bool = False
    credit_cost: int = 0


class ConnectionTestRequest(BaseModel):
    prompt: str = Field(default="Reply with the single word: OK", max_length=500)
    model_id: str | None = None


class ConnectionTestResponse(BaseModel):
    success: bool
    status: HealthStatus = HealthProbeStatus.FAILED
    provider: str
    model_id: str = ""
    key_hint: str = ""
    latency_ms: int = 0
    response_text: str = ""
    error: str = ""
    discovered_models: list[str] = Field(default_factory=list)
