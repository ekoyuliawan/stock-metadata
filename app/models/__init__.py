"""Import every model so metadata is complete for Alembic and create_all."""

from app.models.generation import EphemeralAsset, GenerationBatch, GenerationItem, SystemErrorLog
from app.models.provider import AIModel, AIProvider, AppSettings, PromptModule, ProviderApiKey
from app.models.user import (
    ContextPreset,
    CreditTransaction,
    PasswordResetToken,
    Plan,
    Subscription,
    User,
    UserSession,
)

__all__ = [
    "AIModel",
    "AIProvider",
    "AppSettings",
    "ContextPreset",
    "CreditTransaction",
    "EphemeralAsset",
    "GenerationBatch",
    "GenerationItem",
    "PasswordResetToken",
    "Plan",
    "PromptModule",
    "ProviderApiKey",
    "Subscription",
    "SystemErrorLog",
    "User",
    "UserSession",
]
