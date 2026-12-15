"""Sealed multi-tenant ownership scope and model catalog policy."""

import uuid
from dataclasses import dataclass
from typing import Final, Literal

from app.core.exceptions import ConflictError
from app.models.enums import KeySource

MAX_BYOK_PROVIDERS: Final[int] = 10
MAX_KEYS_PER_PROVIDER: Final[int] = 10


@dataclass(frozen=True, slots=True)
class PlatformScope:
    """Platform-wide provider/model catalog owned by administrators."""

    max_providers: None = None
    enforces_ssrf: Literal[False] = False
    allows_global_default: Literal[True] = True
    key_source: Literal[KeySource.PLATFORM] = KeySource.PLATFORM

    @property
    def is_platform(self) -> Literal[True]:
        return True

    @property
    def owner_user_id(self) -> None:
        return None


@dataclass(frozen=True, slots=True)
class ByokUserScope:
    """User-owned BYOK connections/models subject to strict quota & SSRF checks."""

    user_id: uuid.UUID
    max_providers: int = MAX_BYOK_PROVIDERS
    enforces_ssrf: Literal[True] = True
    allows_global_default: Literal[False] = False
    key_source: Literal[KeySource.BYOK] = KeySource.BYOK

    @property
    def is_platform(self) -> Literal[False]:
        return False

    @property
    def owner_user_id(self) -> uuid.UUID:
        return self.user_id


type CatalogScope = PlatformScope | ByokUserScope

PLATFORM_SCOPE: Final[PlatformScope] = PlatformScope()


def scope_from_owner(owner_user_id: uuid.UUID | None) -> CatalogScope:
    """Promote a nullable DB owner column into a typed CatalogScope."""
    return PLATFORM_SCOPE if owner_user_id is None else ByokUserScope(owner_user_id)


def duplicate_model_message(model_id: str) -> str:
    return f"Model '{model_id}' is already registered for this provider. Edit the existing model instead."


def plan_model_upsert(existing_is_active: bool | None, model_id: str) -> Literal["insert", "reactivate"]:
    """Decide whether registering (provider_id, model_id) inserts, reactivates, or conflicts (409)."""
    if existing_is_active is True:
        raise ConflictError(duplicate_model_message(model_id))
    if existing_is_active is False:
        return "reactivate"
    return "insert"
