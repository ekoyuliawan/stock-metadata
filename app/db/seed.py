"""Idempotent database seeding."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.constants import (
    BUILTIN_BASE_PROMPT,
    BUILTIN_PROMPT_MODULES,
    DEFAULT_SEED_MODELS,
    PROVIDER_PRESETS,
    normalize_base_prompt,
)
from app.core.default_prompts import load_default_prompts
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

    prompts = load_default_prompts(settings)
    if (cfg := await session.get(AppSettings, 1)) is None:
        session.add(AppSettings(id=1, base_prompt=prompts.base_prompt, max_upload_mb=5))
    else:
        if cfg.max_upload_mb > 10 or cfg.max_upload_mb < 1:
            cfg.max_upload_mb = 5
        # Only the untouched built-in text gives way to the private prompts file, never an Admin's own.
        if normalize_base_prompt(cfg.base_prompt) == normalize_base_prompt(BUILTIN_BASE_PROMPT):
            cfg.base_prompt = prompts.base_prompt

    existing_modules = {m.slug: m for m in (await session.scalars(select(PromptModule))).all()}
    builtin_modules = {m["slug"]: m for m in BUILTIN_PROMPT_MODULES}
    for idx, mod in enumerate(prompts.modules):
        row = existing_modules.get(mod.slug)
        if row is None:
            session.add(PromptModule(sort_order=idx, **mod.model_dump()))
        elif {
            "slug": row.slug,
            "title": row.title,
            "trigger_condition": row.trigger_condition,
            "content": row.content,
        } == builtin_modules.get(mod.slug):
            row.title, row.trigger_condition, row.content = mod.title, mod.trigger_condition, mod.content
            row.sort_order = idx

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
