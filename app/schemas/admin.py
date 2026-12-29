"""Admin schemas."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.core.logging import sanitize_log_details
from app.models.enums import UserRole
from app.schemas.common import ORMModel


class AppSettingsOut(ORMModel):
    gemini_proxy_url: str
    media_resolution: str
    google_search_enabled: bool
    api_timeout_seconds: int
    max_bulk_files: int
    max_upload_mb: int
    trial_credits: int
    trial_days: int
    tier_cost_lite: int
    tier_cost_flash: int
    tier_cost_pro: int
    allow_free_byok: bool
    turnstile_enabled: bool
    turnstile_site_key: str
    turnstile_secret_set: bool = False
    google_login_enabled: bool
    google_client_id: str
    google_client_secret_set: bool = False
    trial_credits_google_only: bool
    base_prompt: str


class AppSettingsUpdate(BaseModel):
    gemini_proxy_url: str | None = Field(default=None, max_length=500)
    media_resolution: str | None = Field(
        default=None,
        pattern=r"^(default|MEDIA_RESOLUTION_LOW|MEDIA_RESOLUTION_MEDIUM|MEDIA_RESOLUTION_HIGH)$",
    )
    google_search_enabled: bool | None = None
    api_timeout_seconds: int | None = Field(default=None, ge=10, le=300)
    max_bulk_files: int | None = Field(default=None, ge=1, le=200)
    max_upload_mb: int | None = Field(default=None, ge=1, le=10)
    trial_credits: int | None = Field(default=None, ge=0, le=100000)
    trial_days: int | None = Field(default=None, ge=0, le=3650)
    tier_cost_lite: int | None = Field(default=None, ge=0, le=1000)
    tier_cost_flash: int | None = Field(default=None, ge=0, le=1000)
    tier_cost_pro: int | None = Field(default=None, ge=0, le=1000)
    allow_free_byok: bool | None = None
    turnstile_enabled: bool | None = None
    turnstile_site_key: str | None = Field(default=None, max_length=255)
    turnstile_secret: str | None = Field(default=None, max_length=255)
    google_login_enabled: bool | None = None
    google_client_id: str | None = Field(default=None, max_length=255)
    google_client_secret: str | None = Field(default=None, max_length=255)
    trial_credits_google_only: bool | None = None
    base_prompt: str | None = Field(default=None, min_length=20)


class PromptModuleIn(BaseModel):
    slug: str = Field(min_length=1, max_length=48, pattern=r"^[a-z0-9_-]+$")
    title: str = Field(min_length=1, max_length=120)
    trigger_condition: str = Field(default="", max_length=255)
    content: str = Field(min_length=1)
    is_active: bool = True
    sort_order: int = 0


class PromptModuleUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=120)
    trigger_condition: str | None = Field(default=None, max_length=255)
    content: str | None = Field(default=None, min_length=1)
    is_active: bool | None = None
    sort_order: int | None = None


class PromptModuleOut(ORMModel):
    id: uuid.UUID
    slug: str
    title: str
    trigger_condition: str
    content: str
    is_active: bool
    sort_order: int


class CreditAdjustRequest(BaseModel):
    delta: int = Field(ge=-100000, le=100000)
    note: str = Field(default="", max_length=255)

    @field_validator("delta")
    @classmethod
    def _reject_zero_delta(cls, value: int) -> int:
        if value == 0:
            raise ValueError("Credit adjustment delta cannot be zero.")
        return value


class AdminUserOut(ORMModel):
    id: uuid.UUID
    email: str
    username: str
    role: str
    plan_slug: str = ""
    credit_balance: int
    is_active: bool
    trial_expires_at: datetime | None = None
    created_at: datetime


class AdminUserUpdate(BaseModel):
    role: UserRole | None = None
    plan_slug: str | None = None
    is_active: bool | None = None


class LogOut(ORMModel):
    id: int
    category: str
    http_status: int
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    request_id: str
    created_at: datetime

    @field_validator("details", mode="before")
    @classmethod
    def _sanitize_details(cls, value: Any) -> dict[str, Any]:
        return sanitize_log_details(value)
