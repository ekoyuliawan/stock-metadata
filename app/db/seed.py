"""Idempotent database seeding."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import (
    DEFAULT_BASE_PROMPT,
    DEFAULT_PROMPT_MODULES,
    DEFAULT_SEED_MODELS,
    LEGACY_DEFAULT_BASE_PROMPTS,
    PROVIDER_PRESETS,
    normalize_base_prompt,
)
from app.core.security import hash_password
from app.models import AIModel, AIProvider, AppSettings, Plan, PromptModule, User

_PLANS = [
    ("trial", "Trial", 0, False, 0),
    ("byok_free", "BYOK Free", 0, False, 0),
    ("pro", "Pro", 500, True, 1900),
    ("agency", "Agency", 3000, True, 7900),
]
_PLATFORM_PROVIDERS = ["gemini", "deepseek", "glm", "anthropic", "9router"]


async def seed_database(session: AsyncSession, settings: Settings) -> None:
    existing_plans = {p.slug: p for p in (await session.scalars(select(Plan))).all()}
    for slug, name, credits, allow_pro, price in _PLANS:
        if slug not in existing_plans:
            plan = Plan(
                slug=slug,
                name=name,
                monthly_credits=credits,
                allow_pro_tier=allow_pro,
                price_cents=price,
            )
            session.add(plan)
            existing_plans[slug] = plan

    if (cfg := await session.get(AppSettings, 1)) is None:
        session.add(AppSettings(id=1, base_prompt=DEFAULT_BASE_PROMPT, max_upload_mb=5))
    else:
        if cfg.max_upload_mb > 10 or cfg.max_upload_mb < 1:
            cfg.max_upload_mb = 5
        if normalize_base_prompt(cfg.base_prompt) in LEGACY_DEFAULT_BASE_PROMPTS:
            cfg.base_prompt = DEFAULT_BASE_PROMPT

    existing_modules = set((await session.scalars(select(PromptModule.slug))).all())
    for idx, mod in enumerate(DEFAULT_PROMPT_MODULES):
        if mod["slug"] not in existing_modules:
            session.add(PromptModule(sort_order=idx, **mod))

    providers = {
        p.slug: p for p in (await session.scalars(select(AIProvider).where(AIProvider.owner_user_id.is_(None)))).all()
    }
    for idx, slug in enumerate(_PLATFORM_PROVIDERS):
        if slug in providers:
            continue
        preset = PROVIDER_PRESETS[slug]
        provider = AIProvider(
            owner_user_id=None,
            slug=slug,
            name=preset.name,
            protocol=preset.protocol,
            base_url=preset.base_url,
            peak_rpm=preset.default_rpm,
            sort_order=idx,
            is_active=True,
            use_proxy=(slug == "gemini"),
        )
        session.add(provider)
        providers[slug] = provider
    await session.flush()

    existing_models = {(m.provider_id, m.model_id) for m in (await session.scalars(select(AIModel))).all()}
    for prov_slug, model_id, label, tier, priority, video, is_default in DEFAULT_SEED_MODELS:
        provider = providers[prov_slug]
        if (provider.id, model_id) in existing_models:
            continue
        session.add(
            AIModel(
                provider_id=provider.id,
                model_id=model_id,
                label=label,
                tier=tier,
                thinking_level="high",
                fallback_priority=priority,
                allow_auto_fallback=True,
                supports_vision=True,
                supports_video=video,
                is_active=True,
                is_default=is_default,
            )
        )

    if settings.bootstrap_admin_password:
        admin = await session.scalar(select(User).where(User.email == settings.bootstrap_admin_email.lower()))
        if admin is None:
            session.add(
                User(
                    email=settings.bootstrap_admin_email.lower(),
                    username=settings.bootstrap_admin_username,
                    password_hash=hash_password(settings.bootstrap_admin_password),
                    role="admin",
                    plan_id=existing_plans["agency"].id,
                    credit_balance=0,
                )
            )
    await session.commit()
