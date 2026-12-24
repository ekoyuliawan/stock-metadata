"""String enums used across the domain (stored as plain strings in the DB)."""

from enum import StrEnum


class UserRole(StrEnum):
    ADMIN = "admin"
    MEMBER = "member"


class PlanSlug(StrEnum):
    TRIAL = "trial"
    BYOK_FREE = "byok_free"
    PRO = "pro"
    AGENCY = "agency"


class SubscriptionStatus(StrEnum):
    ACTIVE = "active"
    CANCELED = "canceled"
    PAST_DUE = "past_due"


class CreditReason(StrEnum):
    TRIAL_GRANT = "trial_grant"
    ADMIN_ADJUSTMENT = "admin_adjustment"
    GENERATION_RESERVE = "generation_reserve"
    GENERATION_REFUND = "generation_refund"
    PURCHASE = "purchase"
    PLAN_ALLOWANCE = "plan_allowance"


class ProviderProtocol(StrEnum):
    GEMINI_NATIVE = "gemini_native"
    OPENAI_COMPATIBLE = "openai_compatible"
    ANTHROPIC_NATIVE = "anthropic_native"


class ModelTier(StrEnum):
    LITE = "lite"
    FLASH = "flash"
    PRO = "pro"


class ThinkingLevel(StrEnum):
    NONE = "none"
    LOW = "low"
    HIGH = "high"


class PreviewStatus(StrEnum):
    PENDING = "pending"
    UPLOADED = "uploaded"
    DELETED = "deleted"
    EXPIRED = "expired"


class InputMode(StrEnum):
    MEDIA = "media"
    TEXT = "text"


class KeySource(StrEnum):
    PLATFORM = "platform"
    BYOK = "byok"


class BatchStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    PARTIAL = "partial_failure"
    FAILED = "failed"
    CANCELED = "canceled"


class ItemStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELED = "canceled"


class ExportFormat(StrEnum):
    ADOBE_STOCK = "adobe_stock"
    SHUTTERSTOCK = "shutterstock"
    FREEPIK = "freepik"


class LogCategory(StrEnum):
    PROVIDER = "provider"
    STORAGE = "storage"
    TURNSTILE = "turnstile"
    AUTH = "auth"
    BATCH = "batch"
    SYSTEM = "system"


class HealthProbeStatus(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    FAILED = "failed"


RUNNING_BATCH_STATUSES: frozenset[str] = frozenset({BatchStatus.PENDING, BatchStatus.PROCESSING})
TERMINAL_BATCH_STATUSES: frozenset[str] = frozenset(
    {BatchStatus.COMPLETED, BatchStatus.PARTIAL, BatchStatus.FAILED, BatchStatus.CANCELED}
)
