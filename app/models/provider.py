"""Global settings, AI providers, keys, models and prompt modules."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.constants import DEFAULT_GEMINI_PROXY_URL
from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class AppSettings(TimestampMixin, Base):
    """Singleton row (id = 1)."""

    __tablename__ = "app_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    gemini_proxy_url: Mapped[str] = mapped_column(String(500), default=DEFAULT_GEMINI_PROXY_URL, nullable=False)
    media_resolution: Mapped[str] = mapped_column(String(40), default="MEDIA_RESOLUTION_HIGH", nullable=False)
    google_search_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    api_timeout_seconds: Mapped[int] = mapped_column(Integer, default=85, nullable=False)
    max_bulk_files: Mapped[int] = mapped_column(Integer, default=50, nullable=False)
    max_upload_mb: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    trial_credits: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    trial_days: Mapped[int] = mapped_column(Integer, default=14, nullable=False)
    tier_cost_lite: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    tier_cost_flash: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    tier_cost_pro: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    allow_free_byok: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    turnstile_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    turnstile_site_key: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    turnstile_secret_encrypted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    google_login_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    google_client_id: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    google_client_secret_encrypted: Mapped[str] = mapped_column(Text, default="", nullable=False)
    trial_credits_google_only: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    base_prompt: Mapped[str] = mapped_column(Text, default="", nullable=False)


class AIProvider(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "ai_providers"
    __table_args__ = (Index("ix_providers_owner_sort", "owner_user_id", "sort_order"),)

    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    slug: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    protocol: Mapped[str] = mapped_column(String(32), nullable=False)
    base_url: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    peak_rpm: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    use_proxy: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    custom_proxy_url: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class ProviderApiKey(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "provider_api_keys"
    __table_args__ = (Index("ix_keys_provider_active_cool", "provider_id", "is_active", "cooldown_until"),)

    provider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_providers.id", ondelete="CASCADE"), index=True)
    label: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    encrypted_key: Mapped[str] = mapped_column(Text, nullable=False)
    key_hint: Mapped[str] = mapped_column(String(32), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    cooldown_until: Mapped[datetime | None] = mapped_column(nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    total_requests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class AIModel(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "ai_models"
    __table_args__ = (UniqueConstraint("provider_id", "model_id", name="uq_ai_models_provider_model"),)

    provider_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("ai_providers.id", ondelete="CASCADE"), index=True)
    model_id: Mapped[str] = mapped_column(String(120), nullable=False)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    thinking_level: Mapped[str] = mapped_column(String(8), default="high", nullable=False)
    fallback_priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    allow_auto_fallback: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    supports_vision: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    supports_video: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class PromptModule(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "prompt_modules"

    slug: Mapped[str] = mapped_column(String(48), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    trigger_condition: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
