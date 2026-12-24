"""Ephemeral assets, batches, items, system logs."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, Boolean, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin, UUIDv7PrimaryKeyMixin


class TemporaryPreview(UUIDv7PrimaryKeyMixin, TimestampMixin, Base):
    """One Temporary Preview held in Transit; its file is removed by Purge or Expiry."""

    __tablename__ = "ephemeral_assets"
    __table_args__ = (Index("ix_assets_expires_status", "expires_at", "status"),)

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    expires_at: Mapped[datetime] = mapped_column(nullable=False)
    deleted_at: Mapped[datetime | None] = mapped_column(nullable=True)


class GenerationBatch(UUIDv7PrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "generation_batches"
    __table_args__ = (
        Index("ix_batches_user_created", "user_id", "created_at"),
        Index("ix_batches_status_created", "status", "created_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    input_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    model_row_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ai_models.id", ondelete="SET NULL"), nullable=True
    )
    key_source: Mapped[str] = mapped_column(String(16), default="platform", nullable=False)
    user_context: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="pending", nullable=False)
    total_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    completed_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    canceled_items: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    regen_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)


class GenerationItem(UUIDv7PrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "generation_items"
    __table_args__ = (
        Index("ix_items_batch_status", "batch_id", "status"),
        # One Temporary Preview backs at most one Item.
        Index("uq_items_asset_id", "asset_id", unique=True),
    )

    batch_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("generation_batches.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    asset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ephemeral_assets.id", ondelete="SET NULL"), nullable=True
    )
    original_filename: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    mime_type: Mapped[str] = mapped_column(String(100), default="", nullable=False)
    text_input: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="pending", nullable=False)
    commercial_concept: Mapped[str] = mapped_column(Text, default="", nullable=False)
    active_modules: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    content_type: Mapped[str] = mapped_column(String(24), default="", nullable=False)
    category: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    category_id: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    title: Mapped[str] = mapped_column(Text, default="", nullable=False)
    keywords: Mapped[str] = mapped_column(Text, default="", nullable=False)
    audit: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    model_row_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("ai_models.id", ondelete="SET NULL"), nullable=True
    )
    model_label_used: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    provider_name_used: Mapped[str] = mapped_column(String(80), default="", nullable=False)
    fallback_chain: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    available_fallbacks: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list, nullable=False)
    credits_reserved: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    credits_refunded: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    processing_time_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error_code: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    error_message: Mapped[str] = mapped_column(Text, default="", nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(nullable=True)


class SystemErrorLog(Base):
    __tablename__ = "system_error_logs"
    __table_args__ = (Index("ix_logs_created_category", "created_at", "category"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(24), nullable=False)
    http_status: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    request_id: Mapped[str] = mapped_column(String(64), default="-", nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False)
