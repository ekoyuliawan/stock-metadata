"""Settings, provider, key, model and prompt-module persistence."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import BUILTIN_BASE_PROMPT
from app.models import AIModel, AIProvider, AppSettings, PromptModule, ProviderApiKey

if TYPE_CHECKING:
    from app.domain.catalog_scope import CatalogScope


async def get_settings_row(session: AsyncSession) -> AppSettings:
    row = await session.get(AppSettings, 1)
    if row is None:
        row = AppSettings(id=1, base_prompt=BUILTIN_BASE_PROMPT)
        session.add(row)
        await session.flush()
    return row


# ---- providers -------------------------------------------------------------
def scope_clause(scope: CatalogScope) -> ColumnElement[bool]:
    if scope.owner_user_id is None:
        return AIProvider.owner_user_id.is_(None)
    return AIProvider.owner_user_id == scope.owner_user_id


async def list_providers(session: AsyncSession, scope: CatalogScope) -> list[AIProvider]:
    result = await session.scalars(
        select(AIProvider).where(scope_clause(scope)).order_by(AIProvider.sort_order, AIProvider.name)
    )
    return list(result.all())


async def get_provider(session: AsyncSession, provider_id: uuid.UUID, scope: CatalogScope) -> AIProvider | None:
    return await session.scalar(select(AIProvider).where(AIProvider.id == provider_id, scope_clause(scope)))


async def get_provider_by_name(
    session: AsyncSession,
    scope: CatalogScope,
    name: str,
    exclude_id: uuid.UUID | None = None,
) -> AIProvider | None:
    stmt = select(AIProvider).where(
        scope_clause(scope),
        func.lower(func.trim(AIProvider.name)) == name.strip().lower(),
    )
    if exclude_id is not None:
        stmt = stmt.where(AIProvider.id != exclude_id)
    return await session.scalar(stmt)


async def count_providers(session: AsyncSession, scope: CatalogScope) -> int:
    return int(
        await session.scalar(select(func.count()).select_from(AIProvider).where(scope_clause(scope))) or 0
    )


async def delete_provider(session: AsyncSession, provider: AIProvider) -> None:
    await session.execute(delete(AIModel).where(AIModel.provider_id == provider.id))
    await session.execute(delete(ProviderApiKey).where(ProviderApiKey.provider_id == provider.id))
    await session.delete(provider)
    await session.flush()


# ---- keys ------------------------------------------------------------------
async def list_keys(session: AsyncSession, provider_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[ProviderApiKey]]:
    grouped: dict[uuid.UUID, list[ProviderApiKey]] = {pid: [] for pid in provider_ids}
    if not provider_ids:
        return grouped
    result = await session.scalars(
        select(ProviderApiKey).where(ProviderApiKey.provider_id.in_(provider_ids)).order_by(ProviderApiKey.created_at)
    )
    for key in result.all():
        grouped[key.provider_id].append(key)
    return grouped


async def active_key_provider_ids(session: AsyncSession, provider_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    if not provider_ids:
        return set()
    stmt = (
        select(ProviderApiKey.provider_id)
        .where(ProviderApiKey.provider_id.in_(provider_ids), ProviderApiKey.is_active.is_(True))
        .distinct()
    )
    return set((await session.scalars(stmt)).all())


async def usable_key_provider_ids(
    session: AsyncSession, provider_ids: list[uuid.UUID], now: datetime
) -> set[uuid.UUID]:
    if not provider_ids:
        return set()
    stmt = (
        select(ProviderApiKey.provider_id)
        .where(
            ProviderApiKey.provider_id.in_(provider_ids),
            ProviderApiKey.is_active.is_(True),
            or_(ProviderApiKey.cooldown_until.is_(None), ProviderApiKey.cooldown_until <= now),
        )
        .distinct()
    )
    return set((await session.scalars(stmt)).all())


async def count_active_keys(session: AsyncSession, provider_id: uuid.UUID) -> int:
    return int(
        await session.scalar(
            select(func.count())
            .select_from(ProviderApiKey)
            .where(ProviderApiKey.provider_id == provider_id, ProviderApiKey.is_active.is_(True))
        )
        or 0
    )


async def get_key(session: AsyncSession, key_id: uuid.UUID, provider_id: uuid.UUID) -> ProviderApiKey | None:
    return await session.scalar(
        select(ProviderApiKey).where(ProviderApiKey.id == key_id, ProviderApiKey.provider_id == provider_id)
    )


async def usable_keys(session: AsyncSession, provider_id: uuid.UUID, now: datetime) -> list[ProviderApiKey]:
    result = await session.scalars(
        select(ProviderApiKey)
        .where(ProviderApiKey.provider_id == provider_id, ProviderApiKey.is_active.is_(True))
        .order_by(ProviderApiKey.total_requests, ProviderApiKey.created_at)
    )
    return [k for k in result.all() if k.cooldown_until is None or k.cooldown_until <= now]


async def record_key_result(
    session: AsyncSession,
    key_id: uuid.UUID,
    *,
    failed: bool,
    now: datetime,
    cooldown_until: datetime | None = None,
    error: str | None = None,
) -> None:
    values: dict[str, object] = {"total_requests": ProviderApiKey.total_requests + 1, "updated_at": now}
    if failed:
        values["total_failures"] = ProviderApiKey.total_failures + 1
        values["last_error"] = (error or "")[:500]
        if cooldown_until is not None:
            values["cooldown_until"] = cooldown_until
    else:
        # A cooldown still running was set by another Item that was just rejected, so it stays with its error.
        cooling = ProviderApiKey.cooldown_until > now
        values["cooldown_until"] = case((cooling, ProviderApiKey.cooldown_until), else_=None)
        values["last_error"] = case((cooling, ProviderApiKey.last_error), else_=None)
    await session.execute(update(ProviderApiKey).where(ProviderApiKey.id == key_id).values(**values))


async def clear_key_health(session: AsyncSession, key_id: uuid.UUID) -> None:
    await session.execute(
        update(ProviderApiKey)
        .where(ProviderApiKey.id == key_id)
        .values(last_error=None, cooldown_until=None)
    )


async def set_key_error(session: AsyncSession, key_id: uuid.UUID, error: str) -> None:
    await session.execute(
        update(ProviderApiKey)
        .where(ProviderApiKey.id == key_id)
        .values(last_error=error[:500])
    )


# ---- models ----------------------------------------------------------------
async def list_models(
    session: AsyncSession, scope: CatalogScope, active_only: bool = False
) -> list[tuple[AIModel, AIProvider]]:
    stmt = (
        select(AIModel, AIProvider)
        .join(AIProvider, AIProvider.id == AIModel.provider_id)
        .where(scope_clause(scope))
        .order_by(AIModel.tier, AIModel.fallback_priority, AIModel.label)
    )
    if active_only:
        stmt = stmt.where(AIModel.is_active.is_(True), AIProvider.is_active.is_(True))
    result = await session.execute(stmt)
    return [(m, p) for m, p in result.all()]


async def get_model_with_provider(session: AsyncSession, model_row_id: uuid.UUID) -> tuple[AIModel, AIProvider] | None:
    result = await session.execute(
        select(AIModel, AIProvider)
        .join(AIProvider, AIProvider.id == AIModel.provider_id)
        .where(AIModel.id == model_row_id)
    )
    row = result.first()
    return None if row is None else (row[0], row[1])


async def get_model_by_provider_and_model_id(
    session: AsyncSession,
    provider_id: uuid.UUID,
    model_id: str,
    *,
    exclude_id: uuid.UUID | None = None,
) -> AIModel | None:
    stmt = select(AIModel).where(AIModel.provider_id == provider_id, AIModel.model_id == model_id)
    if exclude_id is not None:
        stmt = stmt.where(AIModel.id != exclude_id)
    return await session.scalar(stmt)


async def list_models_for_provider(
    session: AsyncSession, provider_id: uuid.UUID, *, active_only: bool = True
) -> list[AIModel]:
    stmt = select(AIModel).where(AIModel.provider_id == provider_id)
    if active_only:
        stmt = stmt.where(AIModel.is_active.is_(True))
    return list((await session.scalars(stmt.order_by(AIModel.fallback_priority, AIModel.label))).all())


async def deactivate_models(session: AsyncSession, scope: CatalogScope) -> int:
    """Turn every Model of the scope off, and say how many were on."""
    result = await session.execute(
        update(AIModel)
        .where(
            AIModel.provider_id.in_(select(AIProvider.id).where(scope_clause(scope))), AIModel.is_active.is_(True)
        )
        .values(is_active=False)
        .execution_options(synchronize_session="fetch")
    )
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def clear_default(session: AsyncSession, scope: CatalogScope) -> None:
    provider_ids = select(AIProvider.id).where(scope_clause(scope))
    await session.execute(update(AIModel).where(AIModel.provider_id.in_(provider_ids)).values(is_default=False))


# ---- prompt modules --------------------------------------------------------
async def list_modules(session: AsyncSession, active_only: bool = False) -> list[PromptModule]:
    stmt = select(PromptModule).order_by(PromptModule.sort_order, PromptModule.slug)
    if active_only:
        stmt = stmt.where(PromptModule.is_active.is_(True))
    return list((await session.scalars(stmt)).all())


async def get_module(session: AsyncSession, module_id: uuid.UUID) -> PromptModule | None:
    return await session.get(PromptModule, module_id)


async def get_module_by_slug(session: AsyncSession, slug: str) -> PromptModule | None:
    return await session.scalar(select(PromptModule).where(PromptModule.slug == slug))
