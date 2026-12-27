"""Asset / batch / item schemas."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, model_validator

from app.core.constants import MAX_REGENERATE
from app.models.enums import InputMode
from app.schemas.common import ORMModel


class AssetOut(ORMModel):
    id: uuid.UUID
    original_filename: str
    mime_type: str
    size_bytes: int
    status: str
    expires_at: datetime


class BatchCreate(BaseModel):
    input_mode: InputMode
    model_row_id: uuid.UUID
    asset_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    text_input: str = Field(default="", max_length=4000)
    user_context: str = Field(default="", max_length=2000)
    cf_turnstile_response: str | None = None

    @model_validator(mode="after")
    def _check_input(self) -> BatchCreate:
        if self.input_mode == InputMode.MEDIA and not self.asset_ids:
            raise ValueError("At least one asset is required for media mode.")
        if self.input_mode == InputMode.TEXT and len(self.text_input.strip()) < 15:
            raise ValueError("Text concept must be at least 15 characters.")
        return self


class RetryRequest(BaseModel):
    model_row_id: uuid.UUID | None = None


class RegenerateRequest(BaseModel):
    model_row_id: uuid.UUID | None = None


class ItemOut(ORMModel):
    id: uuid.UUID
    original_filename: str
    status: str
    commercial_concept: str
    active_modules: list[str]
    content_type: str
    category: str
    category_id: int
    title: str
    keywords: str
    model_label_used: str
    provider_name_used: str
    fallback_chain: list[str]
    available_fallbacks: list[dict[str, Any]]
    credits_reserved: int
    processing_time_ms: int
    error_code: str
    error_message: str
    title_length: int = 0
    keyword_count: int = 0


class BatchOut(ORMModel):
    id: uuid.UUID
    input_mode: str
    model_row_id: uuid.UUID | None
    key_source: str
    user_context: str
    status: str
    total_items: int
    completed_items: int
    failed_items: int
    canceled_items: int
    regen_count: int
    cancel_requested: bool
    can_regenerate: bool = False
    regenerable_items: int = 0
    retryable_items: int = 0
    max_regenerations: int = MAX_REGENERATE
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    first_item_name: str = ""
    items: list[ItemOut] = Field(default_factory=list)
