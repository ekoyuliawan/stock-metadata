"""Demo data for `scripts/check.py shots`: a normal set, and a worst-case set that strains the layout.

Run as a script, it creates the schema in DATABASE_URL, fills it and prints who can sign in, as one JSON line.
No AI Provider is called: Batches are stored as finished.
"""

import argparse
import asyncio
import json
from dataclasses import asdict, dataclass
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.constants import ADOBE_STOCK_CATEGORIES
from app.core.security import encrypt_secret, mask_key
from app.db.base import Base, utcnow
from app.db.seed import seed_database
from app.db.session import create_engine, create_session_factory
from app.domain import item_failure
from app.domain.catalog_scope import PLATFORM_SCOPE, ByokUserScope
from app.models import AIModel, AIProvider, GenerationBatch, GenerationItem, ProviderApiKey, User
from app.models.enums import (
    BatchStatus,
    CreditReason,
    InputMode,
    ItemStatus,
    KeySource,
    LogCategory,
    ModelTier,
    PlanSlug,
    ProviderProtocol,
    UserRole,
)
from app.repositories import credit_repo, generation_repo, log_repo, provider_repo, user_repo
from app.schemas.auth import ContextPresetIn
from app.services import billing_service, preset_service

EMPTY_EMAIL = "empty@example.com"
WORST_USERS = 60
TIER_COSTS = {ModelTier.LITE: 2, ModelTier.FLASH: 5, ModelTier.PRO: 10}

TITLES = [
    "Ceramic coffee mug on a wooden desk in warm morning sunlight",
    "Fresh green salad with cherry tomatoes on a white marble table",
    "Golden retriever puppy running through a sunny meadow",
    "Modern glass office towers against a clear blue sky",
    "Hands typing on a laptop beside a notebook and reading glasses",
    "Misty pine forest at sunrise with soft layered hills",
]
FILE_STEMS = ["coffee-mug", "green-salad", "puppy-meadow", "office-towers", "laptop-hands", "pine-forest"]
KEYWORDS = "coffee, mug, ceramic, wooden, desk, morning, sunlight, drink, beverage, workspace"


@dataclass(frozen=True)
class Accounts:
    """Identifiers to sign in with; every account uses the bootstrap admin password."""

    admin: str
    empty: str | None


def _stretch(text: str, length: int) -> str:
    """`text` repeated without spaces until it is exactly `length` characters."""
    word = "".join(part.capitalize() for part in text.split())
    return (word * (length // len(word) + 1))[:length]


def _long_email(prefix: str) -> str:
    """A valid address of exactly 90 characters."""
    return f"{_stretch(prefix, 40)}@{_stretch('very long domain', 45)}.com".lower()


class _Demo:
    def __init__(self, session: AsyncSession, settings: Settings, *, worst: bool) -> None:
        self.session = session
        self.settings = settings
        self.worst = worst
        self.now = utcnow()

    def name(self, normal: str, length: int = 80) -> str:
        return _stretch(normal, length) if self.worst else normal

    async def users(self) -> tuple[User, str | None]:
        """The signed-in admin plus four Contributors, one per plan; the worst set has 60 accounts."""
        admin = await user_repo.get_user_by_email(self.session, self.settings.bootstrap_admin_email.lower())
        assert admin is not None
        if self.worst:
            admin.email = _long_email("administrator")
            admin.username = _stretch("Administrator Of Everything", 64)
        await billing_service.activate_plan(self.session, admin, PlanSlug.AGENCY)
        if self.worst:
            await credit_repo.adjust(self.session, admin.id, 7_654_321, "Bulk top-up")

        # One password hash for all: hashing is slow by design.
        password_hash = admin.password_hash
        people = [
            ("sari.wulandari", PlanSlug.TRIAL),
            ("budi.santoso", PlanSlug.BYOK_FREE),
            ("maya.lestari", PlanSlug.PRO),
            ("studio.nusantara", PlanSlug.AGENCY),
        ]
        if self.worst:
            # One of the 60 is the account with nothing at all.
            extra = WORST_USERS - len(people) - 2
            plans = list(PlanSlug)
            people += [(f"contributor.{n:02d}", plans[n % len(plans)]) for n in range(1, extra + 1)]
        for number, (handle, plan_slug) in enumerate(people):
            user = User(
                email=_long_email(f"{handle} {number}") if self.worst else f"{handle}@example.com",
                username=f"{_stretch(handle, 60)}{number:04d}" if self.worst else handle.replace(".", "_"),
                password_hash=password_hash,
                role=UserRole.MEMBER,
            )
            self.session.add(user)
            await self.session.flush()
            await billing_service.activate_plan(self.session, user, plan_slug)
            if plan_slug == PlanSlug.TRIAL:
                user.trial_expires_at = self.now + timedelta(days=9)
                await credit_repo.grant(self.session, user.id, 20, CreditReason.TRIAL_GRANT, note="Trial Credits")
            if self.worst and plan_slug == PlanSlug.PRO:
                await credit_repo.adjust(self.session, user.id, 7_654_321, "Bulk top-up")

        if not self.worst:
            return admin, None
        self.session.add(User(email=EMPTY_EMAIL, username="empty", password_hash=password_hash, role=UserRole.MEMBER))
        return admin, EMPTY_EMAIL

    async def google_sign_in(self) -> None:
        """On, so the sign-in pages show their button. The keys are not real."""
        cfg = await provider_repo.get_settings_row(self.session)
        cfg.google_login_enabled = True
        cfg.google_client_id = self.name("123456789012-demo.apps.googleusercontent.com", 200)
        cfg.google_client_secret_encrypted = encrypt_secret("demo-google-secret", self.settings)

    async def _add_key(
        self, provider: AIProvider, raw_key: str, *, resting: bool = False, requests: int = 412
    ) -> None:
        self.session.add(
            ProviderApiKey(
                provider_id=provider.id,
                label=self.name("Main key"),
                encrypted_key=encrypt_secret(raw_key, self.settings),
                key_hint=mask_key(raw_key),
                total_requests=requests,
                total_failures=7 if resting else 0,
                cooldown_until=self.now + timedelta(hours=1) if resting else None,
                last_error="429 RESOURCE_EXHAUSTED: rate limit reached for this key." if resting else None,
            )
        )

    async def platform_catalog(self) -> list[AIModel]:
        """Three Providers: one working, one with a resting key, one without a key."""
        providers = {p.slug: p for p in await provider_repo.list_providers(self.session, PLATFORM_SCOPE)}
        for slug in ("anthropic", "9router"):
            # The seeded `pro` Model of Gemini keeps every Tier filled.
            await provider_repo.delete_provider(self.session, providers.pop(slug))
        await self._add_key(providers["gemini"], "demo-gemini-platform-key-7f3a")
        await self._add_key(providers["deepseek"], "demo-deepseek-platform-key-19cd", resting=True)
        models = await provider_repo.list_models_for_provider(self.session, providers["gemini"].id)
        if self.worst:
            for number, provider in enumerate(providers.values()):
                provider.name = f"{_stretch(provider.name, 79)}{number}"
                for model in await provider_repo.list_models_for_provider(self.session, provider.id):
                    model.label = _stretch(model.label, 80)
        return models

    async def byok_catalog(self, owner: User) -> list[AIModel]:
        scope = ByokUserScope(owner.id)
        rows = [
            ("gemini", "My Gemini", ProviderProtocol.GEMINI_NATIVE, "https://generativelanguage.googleapis.com"),
            ("deepseek", "My DeepSeek", ProviderProtocol.OPENAI_COMPATIBLE, "https://api.deepseek.com/v1"),
            ("glm", "My GLM", ProviderProtocol.OPENAI_COMPATIBLE, "https://api.z.ai/api/paas/v4"),
        ]
        models: list[AIModel] = []
        # Rows are added directly: the catalog service resolves each URL, which needs the network.
        for order, (slug, label, protocol, base_url) in enumerate(rows):
            provider = AIProvider(
                owner_user_id=scope.owner_user_id,
                slug=slug,
                name=self.name(label, 79) + (str(order) if self.worst else ""),
                protocol=protocol,
                base_url=base_url,
                sort_order=order,
            )
            self.session.add(provider)
            await self.session.flush()
            if slug == "gemini":
                await self._add_key(provider, "demo-own-gemini-key-b21e", requests=38)
            elif slug == "deepseek":
                await self._add_key(provider, "demo-own-deepseek-key-44aa", resting=True, requests=21)
            for priority, tier in enumerate(ModelTier, start=1):
                model = AIModel(
                    provider_id=provider.id,
                    model_id=f"{slug}-demo-{tier}",
                    label=self.name(f"{label.removeprefix('My ')} {tier.title()}"),
                    tier=tier,
                    fallback_priority=priority,
                )
                self.session.add(model)
                models.append(model)
        await self.session.flush()
        return models

    async def batch(
        self,
        user: User,
        model: AIModel,
        statuses: list[ItemStatus],
        *,
        status: BatchStatus,
        days_ago: int,
        key_source: KeySource = KeySource.PLATFORM,
        input_mode: InputMode = InputMode.MEDIA,
    ) -> None:
        created = self.now - timedelta(days=days_ago, hours=2)
        batch = GenerationBatch(
            user_id=user.id,
            input_mode=input_mode,
            model_row_id=model.id,
            key_source=key_source,
            user_context=_stretch("context", 400) if self.worst else "Lifestyle series for a cafe brand",
            status=status,
            total_items=len(statuses),
            cancel_requested=status == BatchStatus.CANCELED,
            created_at=created,
            started_at=created,
            completed_at=created + timedelta(minutes=3),
        )
        self.session.add(batch)
        await self.session.flush()
        cost = TIER_COSTS[ModelTier(model.tier)] if key_source == KeySource.PLATFORM else 0
        for index, item_status in enumerate(statuses):
            item = GenerationItem(
                batch_id=batch.id,
                user_id=user.id,
                model_row_id=model.id,
                model_label_used=model.label,
                provider_name_used="Google Gemini",
                created_at=created + timedelta(seconds=index),
                **self._source(index, input_mode),
            )
            self.session.add(item)
            await self.session.flush()
            item.credits_reserved = await credit_repo.reserve_item(
                self.session, user_id=user.id, cost=cost, batch_id=batch.id, item_id=item.id
            )
            item.status = item_status
            if item_status == ItemStatus.COMPLETED:
                self._complete(item, index)
            elif item_status == ItemStatus.FAILED:
                item.error_code = item_failure.ItemFailureCode.ALL_MODELS_EXHAUSTED
                item.error_message = (
                    ("The AI Provider did not answer. " * 70)[:2000]
                    if self.worst
                    else item_failure.final_message(item_failure.PLATFORM_EXHAUSTED, refunded=cost > 0)
                )
            if item_status != ItemStatus.COMPLETED:
                await credit_repo.refund_item_cas(self.session, item, "Item did not complete")
        await generation_repo.recount_batch(self.session, batch.id)

    def _source(self, index: int, input_mode: InputMode) -> dict[str, str]:
        if input_mode == InputMode.TEXT:
            return {"text_input": TITLES[index % len(TITLES)]}
        stem = FILE_STEMS[index % len(FILE_STEMS)]
        if self.worst:
            stem = _stretch(stem, 150)
        return {"original_filename": f"{stem}-{index + 1:03d}.jpg", "mime_type": "image/jpeg"}

    def _complete(self, item: GenerationItem, index: int) -> None:
        title = TITLES[index % len(TITLES)]
        keywords = KEYWORDS
        if self.worst:
            title = (f"{title} " * 5)[:199] + "s"
            keywords = ", ".join(f"descriptive keyword {n}" for n in range(1, 50))
        item.title = title
        item.keywords = keywords
        item.content_type = "Photos"
        item.category = "Drinks"
        item.category_id = ADOBE_STOCK_CATEGORIES["Drinks"]
        item.commercial_concept = "Morning workspace routine"
        item.processing_time_ms = 2400 + index * 130
        item.completed_at = self.now

    async def batches(self, admin: User, platform: list[AIModel], byok: list[AIModel]) -> None:
        ok, bad, stop = ItemStatus.COMPLETED, ItemStatus.FAILED, ItemStatus.CANCELED
        by_tier = {m.tier: m for m in platform}
        lite, flash, pro = by_tier[ModelTier.LITE], by_tier[ModelTier.FLASH], by_tier[ModelTier.PRO]
        big = 50 if self.worst else 12
        await self.batch(admin, flash, [ok] * big, status=BatchStatus.COMPLETED, days_ago=0)
        await self.batch(
            admin, lite, [ok] * 3, status=BatchStatus.COMPLETED, days_ago=1, input_mode=InputMode.TEXT
        )
        await self.batch(admin, pro, [ok, ok, bad, ok, bad], status=BatchStatus.PARTIAL, days_ago=2)
        await self.batch(admin, flash, [bad] * 2, status=BatchStatus.FAILED, days_ago=4)
        await self.batch(admin, lite, [ok, stop, stop, stop], status=BatchStatus.CANCELED, days_ago=6)
        await self.batch(
            admin, byok[1], [ok] * 4, status=BatchStatus.COMPLETED, days_ago=9, key_source=KeySource.BYOK
        )

    async def logs(self) -> None:
        rows = [
            (LogCategory.PROVIDER, 429, "Gemini Lite: rate_limit — Too many requests"),
            (LogCategory.PROVIDER, 503, "GLM 5.3 Flash: transient — Upstream unavailable"),
            (LogCategory.STORAGE, 500, "Temporary preview could not be written to Transit"),
            (LogCategory.TURNSTILE, 403, "Turnstile verification failed"),
            (LogCategory.AUTH, 401, "Password reset email could not be sent"),
            (LogCategory.BATCH, 0, "Recovery marked 2 interrupted Items as failed"),
            (LogCategory.SYSTEM, 500, "Unexpected processing error (TimeoutError)"),
            (LogCategory.PROVIDER, 400, "DeepSeek V4.1 Flash: rejected — Request was rejected"),
        ]
        for number, (category, status, message) in enumerate(rows):
            if self.worst:
                message = (f"{message}. " * 100)[:2000]
            details = {"provider": self.name("Google Gemini"), "attempt": number % 3 + 1, "key": "demo...7f3a"}
            await log_repo.add_log(self.session, category, message, status, details)

    async def presets(self, admin: User) -> None:
        for name, content in [
            ("Cafe lifestyle", "Warm morning light, small business owners, no visible brands."),
            ("Indonesian travel", "Locations across Indonesia, editorial tone, natural colours."),
        ]:
            if self.worst:
                content = (f"{content} " * 40)[:2000]
            await preset_service.create_preset(
                self.session, admin.id, ContextPresetIn(name=self.name(name), content=content)
            )


async def load(session: AsyncSession, settings: Settings, *, worst: bool) -> Accounts:
    """Fill an empty schema. `settings` must carry a bootstrap admin password."""
    await seed_database(session, settings)
    demo = _Demo(session, settings, worst=worst)
    admin, empty = await demo.users()
    await demo.google_sign_in()
    platform = await demo.platform_catalog()
    byok = await demo.byok_catalog(admin)
    await demo.batches(admin, platform, byok)
    await demo.logs()
    await demo.presets(admin)
    await session.commit()
    return Accounts(admin=admin.email, empty=empty)


async def _main(*, worst: bool) -> Accounts:
    settings = get_settings()
    engine = create_engine(settings)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with create_session_factory(engine)() as session:
            return await load(session, settings, worst=worst)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worst", action="store_true")
    print(json.dumps(asdict(asyncio.run(_main(worst=parser.parse_args().worst)))))
