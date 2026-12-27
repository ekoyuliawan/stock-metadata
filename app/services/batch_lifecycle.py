"""Deep Batch & Item lifecycle coordinator (submissions, CAS transitions, worker runs, Recovery)."""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum, auto
from typing import Any, Literal, assert_never

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.constants import MAX_REGENERATE
from app.core.exceptions import (
    ConflictError,
    DomainValidationError,
    NotFoundError,
)
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.session import commit_or_conflict, commit_with_retry, flush_or_conflict
from app.domain import item_failure
from app.domain.batch_lifecycle import (
    MAX_ITEM_TIMEOUT,
    STALE_PROCESSING,
    TERMINAL_ITEM_STATUSES,
    ClaimedItem,
    CompleteItem,
    FailItem,
    ItemSettlement,
    ItemTallies,
    SourceCounts,
    compute_can_regenerate,
    derive_batch_status,
    last_run_activity,
)
from app.domain.item_failure import ItemFailureCode
from app.domain.temporary_preview import PREVIEW_TTL
from app.models import GenerationBatch, GenerationItem, TemporaryPreview, User
from app.models.enums import (
    RUNNING_BATCH_STATUSES,
    BatchStatus,
    ExportFormat,
    InputMode,
    ItemStatus,
    LogCategory,
)
from app.repositories import credit_repo, generation_repo, log_repo, provider_repo, user_repo
from app.schemas.generation import BatchCreate, BatchOut, ItemOut
from app.services import batch_events, csv_service, model_access
from app.services.events import EventBus
from app.services.rpm_pacer import SlotWaits, StillWanted
from app.services.temporary_previews import TemporaryPreviews
from app.services.turnstile_service import TurnstileService
from app.worker.queue import TaskQueue

log = get_logger("batch_lifecycle")
DEFAULT_ITEM_TIMEOUT_FLOOR = 120.0
ENQUEUE_TIMEOUT_SECONDS = 10.0
SETTLED_PUBLISH_TIMEOUT_SECONDS = 2.0
# Below STALE_PROCESSING by far, and the longest that Cancel takes to reach a waiting Item.
SLOT_HEARTBEAT_SECONDS = 15.0
# How often a waiting Item looks for Cancel when it is about to ask for a slot again.
SLOT_RECHECK_SECONDS = 1.0
type SessionFactory = async_sessionmaker[AsyncSession]
type Clock = Callable[[], datetime]
type ItemExecutor = Callable[[ClaimedItem, SlotWaits], Awaitable[ItemSettlement]]


class _WaitOver(Enum):
    """Why an Item stopped waiting for a Peak RPM slot without getting one."""

    QUEUE_TOO_LONG = auto()
    CANCELED = auto()
    SETTLED_ELSEWHERE = auto()


# The waits that end without the Item having anything to settle from its own work.
type _Stopped = Literal[_WaitOver.CANCELED, _WaitOver.SETTLED_ELSEWHERE]


class _ItemTime:
    """The time of one claimed Item: its work and its waits for a Peak RPM slot are limited separately.

    `beat` marks a waiting Item as alive and says whether it must stop. `announce` publishes whether it waits.
    """

    def __init__(
        self,
        item: ClaimedItem,
        *,
        beat: Callable[[], Awaitable[_WaitOver | None]],
        announce: Callable[[bool], Awaitable[None]],
        heartbeat_seconds: float,
    ) -> None:
        self._item = item
        self._beat = beat
        self._announce = announce
        self._every = heartbeat_seconds
        self._wait_ends = asyncio.get_running_loop().time() + item.max_wait_seconds
        self._limit: asyncio.Timeout | None = None
        self._over: _WaitOver | None = None
        self._looked_at = 0.0  # when `beat` last ran, on the loop's clock

    async def run(self, work: Callable[[], Awaitable[ItemSettlement]]) -> ItemSettlement | _Stopped:
        """The result of `work` within the Item's limits, or why its wait was stopped."""
        try:
            async with asyncio.timeout(self._item.timeout_seconds) as self._limit:
                return await work()
        except TimeoutError:
            match self._over:
                case _WaitOver.CANCELED | _WaitOver.SETTLED_ELSEWHERE as stopped:
                    return stopped
                case _WaitOver.QUEUE_TOO_LONG:
                    log.warning("item_queue_timeout", item_id=str(self._item.item_id))
                    return FailItem(ItemFailureCode.TIMEOUT, item_failure.QUEUE_TIMEOUT)
                case None:
                    log.warning("item_timeout", item_id=str(self._item.item_id))
                    return FailItem(ItemFailureCode.TIMEOUT, item_failure.TIMEOUT)

    @asynccontextmanager
    async def waiting(self) -> AsyncIterator[StillWanted]:
        limit = self._limit
        assert limit is not None, "only the work given to `run` waits"
        work_ends = limit.when()
        assert work_ends is not None
        async def still_wanted() -> None:
            await self._look_again(limit)

        if limit.expired():
            yield still_wanted  # out of time already; the cancellation is on its way
            return
        loop = asyncio.get_running_loop()
        work_left = work_ends - loop.time()
        limit.reschedule(self._wait_ends)
        left = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat(limit, left))
        try:
            yield still_wanted
        finally:
            left.set()
            await heartbeat
            if limit.expired():
                self._over = self._over or _WaitOver.QUEUE_TOO_LONG
            else:
                self._over = None  # it got its slot just as a heartbeat stopped it
                limit.reschedule(loop.time() + work_left)
        await self._announce(False)

    async def _heartbeat(self, limit: asyncio.Timeout, left: asyncio.Event) -> None:
        while not left.is_set():
            over = await self._look()
            if left.is_set():
                return
            if over is not None:
                self._stop(limit, over)
                return
            await self._announce(True)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._every):
                    await left.wait()

    async def _look(self) -> _WaitOver | None:
        self._looked_at = asyncio.get_running_loop().time()
        try:
            return await self._beat()
        except Exception as exc:
            log.warning("item_heartbeat_failed", item_id=str(self._item.item_id), error=type(exc).__name__)
            return None

    async def _look_again(self, limit: asyncio.Timeout) -> None:
        if asyncio.get_running_loop().time() - self._looked_at < SLOT_RECHECK_SECONDS:
            return
        over = await self._look()
        if over is not None:
            self._stop(limit, over)
            await asyncio.get_running_loop().create_future()  # never set: the cancellation ends it

    def _stop(self, limit: asyncio.Timeout, over: _WaitOver) -> None:
        """End the wait at once, by letting the Item's time run out."""
        if not limit.expired():
            self._over = over
            limit.reschedule(asyncio.get_running_loop().time())


@dataclass(frozen=True, slots=True)
class BatchCsvExport:
    filename: str
    content: str


def _item_to_out(item: GenerationItem) -> ItemOut:
    out = ItemOut.model_validate(item)
    out.title_length = len(item.title)
    out.keyword_count = len([k for k in item.keywords.split(",") if k.strip()])
    return out


def _build_batch_out(
    batch: GenerationBatch,
    *,
    sources: SourceCounts,
    items: list[ItemOut] | None = None,
) -> BatchOut:
    out = BatchOut.model_validate(batch)
    out.regenerable_items = sources.items
    out.retryable_items = sources.failed_items
    out.max_regenerations = MAX_REGENERATE
    out.can_regenerate = compute_can_regenerate(
        status=batch.status,
        regen_count=batch.regen_count,
        regenerable_items=sources.items,
        max_regenerations=MAX_REGENERATE,
    )
    if items is not None:
        out.items = items
    return out


class BatchLifecycle:
    """Sole coordinator of Batch & Item transitions, CAS refunds, Recovery, and post-commit SSE."""

    def __init__(
        self,
        session_factory: SessionFactory,
        previews: TemporaryPreviews,
        events: EventBus,
        queue: TaskQueue,
        turnstile: TurnstileService,
        *,
        clock: Clock = utcnow,
        slot_heartbeat_seconds: float = SLOT_HEARTBEAT_SECONDS,
    ) -> None:
        self._sf = session_factory
        self._previews = previews
        self._events = events
        self._queue = queue
        self._turnstile = turnstile
        self._clock = clock
        self._slot_heartbeat_seconds = slot_heartbeat_seconds

    async def _require_user(self, session: AsyncSession, user_id: uuid.UUID) -> User:
        user = await user_repo.get_user(session, user_id)
        if user is None:
            raise NotFoundError("Account not found.")
        return user

    async def _owned_batch(
        self, session: AsyncSession, user_id: uuid.UUID, batch_id: uuid.UUID
    ) -> GenerationBatch:
        batch = await generation_repo.get_batch_for_user(session, batch_id, user_id)
        if batch is None:
            raise NotFoundError("Batch not found.")
        return batch

    async def _build_batch_detail(
        self, session: AsyncSession, batch: GenerationBatch, *, now: datetime
    ) -> BatchOut:
        items = [_item_to_out(i) for i in await generation_repo.list_items(session, batch.id)]
        counts = await generation_repo.count_items_with_source_by_batch(session, [batch.id], now=now)
        return _build_batch_out(batch, sources=counts.get(batch.id, SourceCounts()), items=items)

    async def _eligible_items_with_source(
        self,
        session: AsyncSession,
        user_id: uuid.UUID,
        items: list[GenerationItem],
        *,
        now: datetime,
    ) -> list[GenerationItem]:
        preview_ids = [i.asset_id for i in items if i.asset_id is not None]
        available = await self._previews.lock_available(session, user_id, preview_ids, now=now)
        return [i for i in items if (i.asset_id in available if i.asset_id is not None else i.text_input)]

    @staticmethod
    async def _complete_if_settled(
        session: AsyncSession, batch: GenerationBatch, *, now: datetime
    ) -> tuple[dict[str, int], dict[str, Any] | None]:
        counts = await generation_repo.recount_batch(session, batch.id, now=now)
        tallies = ItemTallies.from_counts(counts)
        if tallies.has_active:
            return counts, None
        batch.status = derive_batch_status(tallies, cancel_requested=batch.cancel_requested)
        batch.completed_at = batch.completed_at or now
        batch.updated_at = now
        return counts, batch_events.terminal_event(batch, counts)

    async def _publish_all(self, batch_id: uuid.UUID, payloads: list[dict[str, Any]]) -> None:
        channel = str(batch_id)
        for payload in payloads:
            await batch_events.safe_publish(self._events, channel, payload)

    # --- Contributor Write Commands ---

    async def submit(
        self,
        user_id: uuid.UUID,
        payload: BatchCreate,
        *,
        client_ip: str | None = None,
    ) -> BatchOut:
        await self._turnstile.verify(payload.cf_turnstile_response, client_ip, identity=str(user_id))
        async with self._sf() as session:
            user = await self._require_user(session, user_id)
            cfg = await provider_repo.get_settings_row(session)
            now = self._clock()
            access = await model_access.resolve(
                session,
                user,
                payload.model_row_id,
                needs_vision=payload.input_mode == InputMode.MEDIA,
                now=now,
            )
            previews: list[TemporaryPreview] = []
            if payload.input_mode == InputMode.MEDIA:
                if len(payload.asset_ids) > cfg.max_bulk_files:
                    raise DomainValidationError(
                        f"A batch can contain at most {cfg.max_bulk_files} files."
                    )
                previews = await self._previews.validate_for_batch(session, user.id, payload.asset_ids, now=now)
            total = len(previews) if payload.input_mode == InputMode.MEDIA else 1

            batch = GenerationBatch(
                user_id=user.id,
                input_mode=payload.input_mode,
                model_row_id=access.model.id,
                key_source=access.key_source,
                user_context=payload.user_context.strip(),
                status=BatchStatus.PENDING,
                total_items=total,
                created_at=now,
                updated_at=now,
            )
            session.add(batch)
            await session.flush()

            items: list[GenerationItem] = []
            if payload.input_mode == InputMode.MEDIA:
                for idx, preview in enumerate(previews):
                    item_ts = now + timedelta(microseconds=idx)
                    items.append(
                        GenerationItem(
                            batch_id=batch.id,
                            user_id=user.id,
                            asset_id=preview.id,
                            original_filename=preview.original_filename,
                            mime_type=preview.mime_type,
                            created_at=item_ts,
                            updated_at=item_ts,
                        )
                    )
            else:
                items.append(
                    GenerationItem(
                        batch_id=batch.id,
                        user_id=user.id,
                        original_filename="text_concept.txt",
                        text_input=payload.text_input.strip(),
                        created_at=now,
                        updated_at=now,
                    )
                )
            session.add_all(items)
            await flush_or_conflict(session, "One of the temporary previews was already used by another batch.")
            for item in items:
                item.credits_reserved = await credit_repo.reserve_item(
                    session, user_id=user.id, cost=access.cost, batch_id=batch.id, item_id=item.id
                )
            detail = await self._build_batch_detail(session, batch, now=now)
            await commit_or_conflict(
                session, "Could not finalize batch submission due to a concurrent update."
            )
        return await self._queue_or_settle(detail, queued_at=now)

    async def _queue_or_settle(
        self, detail: BatchOut, *, queued_at: datetime, is_regenerate: bool = False
    ) -> BatchOut:
        """Queue a committed Batch; if that fails, refund its waiting Items now instead of waiting for Recovery."""
        try:
            async with asyncio.timeout(ENQUEUE_TIMEOUT_SECONDS):
                await self._queue.enqueue_batch(detail.id)
        except Exception as exc:
            log.exception("batch_enqueue_failed", batch_id=str(detail.id), error=f"{type(exc).__name__}: {exc}")
        else:
            return detail

        now = self._clock()
        outbound: list[dict[str, Any]] = []
        async with self._sf() as session:
            claimed = await generation_repo.claim_unstarted_batch(
                session, detail.id, queued_at=queued_at, undo_regenerate=is_regenerate, now=now
            )
            batch = await generation_repo.get_batch(session, detail.id)
            if batch is None:
                return detail
            if claimed:
                for item in await generation_repo.items_by_status(session, batch.id, [ItemStatus.PENDING]):
                    won, err_msg = await self._fail_item_cas(
                        session,
                        batch_id=batch.id,
                        item=item,
                        allowed_statuses=(ItemStatus.PENDING,),
                        failure=FailItem(
                            ItemFailureCode.INTERRUPTED,
                            item_failure.NOT_STARTED,
                            refund_note="Batch could not be queued",
                        ),
                        now=now,
                        log_message=f"Item {item.id} failed: its Batch could not be queued",
                    )
                    if won:
                        outbound.append(
                            batch_events.item_event(
                                batch.id, item.id, ItemStatus.FAILED, item.original_filename, err_msg
                            )
                        )
                _counts, terminal_payload = await self._complete_if_settled(session, batch, now=now)
                if terminal_payload is not None:
                    outbound.append(terminal_payload)
            settled = await self._build_batch_detail(session, batch, now=now)
            await commit_with_retry(session)
        # Events usually share the unreachable Redis; the response already carries what they would say.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(SETTLED_PUBLISH_TIMEOUT_SECONDS):
                await self._publish_all(detail.id, outbound)
        return settled

    async def cancel(self, user_id: uuid.UUID, batch_id: uuid.UUID) -> BatchOut:
        now = self._clock()
        async with self._sf() as session:
            batch = await self._owned_batch(session, user_id, batch_id)
            if not await generation_repo.request_batch_cancel_cas(
                session, batch_id, user_id=user_id, now=now
            ):
                raise ConflictError("This batch is not running.")
            for item in await generation_repo.items_by_status(session, batch.id, [ItemStatus.PENDING]):
                await self._cancel_item_cas(session, item, allowed_statuses=(ItemStatus.PENDING,), now=now)
            _counts, terminal_payload = await self._complete_if_settled(session, batch, now=now)
            sse_payload = terminal_payload or batch_events.snapshot_event(batch)
            detail = await self._build_batch_detail(session, batch, now=now)
            await commit_with_retry(session)
        await batch_events.safe_publish(self._events, str(batch_id), sse_payload)
        return detail

    async def _requeue(
        self,
        session: AsyncSession,
        user: User,
        batch: GenerationBatch,
        items: list[GenerationItem],
        model_row_id: uuid.UUID | None,
        *,
        allowed_item_statuses: tuple[ItemStatus, ...],
        is_regenerate: bool,
        now: datetime,
    ) -> BatchOut:
        access = await model_access.resolve(
            session,
            user,
            model_row_id or batch.model_row_id or uuid.UUID(int=0),
            needs_vision=batch.input_mode == InputMode.MEDIA,
            now=now,
        )
        claimed = await generation_repo.claim_batch_for_requeue(
            session,
            batch.id,
            user_id=user.id,
            model_row_id=access.model.id,
            key_source=access.key_source,
            increment_regen=is_regenerate,
            max_regenerations=MAX_REGENERATE if is_regenerate else None,
            now=now,
        )
        if not claimed:
            raise ConflictError("Could not requeue batch due to a concurrent state change.")

        for item in items:
            if (
                item.credits_reserved > 0
                and not item.credits_refunded
                and item.status != ItemStatus.COMPLETED
            ):
                await credit_repo.refund_item_cas(session, item, "Superseded by a new Batch")
            new_reserved = await credit_repo.reserve_item(
                session, user_id=user.id, cost=access.cost, batch_id=batch.id, item_id=item.id
            )
            reset_values: dict[str, object] = {
                "credits_reserved": new_reserved,
                "credits_refunded": False,
                "status": ItemStatus.PENDING,
                "error_code": "",
                "error_message": "",
                "available_fallbacks": [],
                "fallback_chain": [],
                "retry_count": item.retry_count + 1,
            }
            if is_regenerate:
                reset_values.update(
                    {
                        "title": "",
                        "keywords": "",
                        "category": "",
                        "content_type": "",
                        "commercial_concept": "",
                        "category_id": 0,
                    }
                )
            won = await generation_repo.transition_item_cas(
                session,
                item.id,
                allowed_statuses=allowed_item_statuses,
                values=reset_values,
                now=now,
            )
            if not won:
                raise ConflictError("Could not requeue batch items due to a concurrent state change.")

        await generation_repo.recount_batch(session, batch.id, now=now)
        return await self._build_batch_detail(session, batch, now=now)

    async def retry_failed(
        self,
        user_id: uuid.UUID,
        batch_id: uuid.UUID,
        *,
        model_row_id: uuid.UUID | None = None,
    ) -> BatchOut:
        now = self._clock()
        async with self._sf() as session:
            user = await self._require_user(session, user_id)
            batch = await self._owned_batch(session, user_id, batch_id)
            if batch.status in RUNNING_BATCH_STATUSES:
                raise ConflictError("This batch is still running.")
            failed = await generation_repo.items_by_status(session, batch.id, [ItemStatus.FAILED])
            eligible = await self._eligible_items_with_source(session, user.id, failed, now=now)
            if not eligible:
                raise ConflictError(
                    "No failed Items can be retried because their temporary previews are gone. "
                    "Please add the files again."
                )
            detail = await self._requeue(
                session,
                user,
                batch,
                eligible,
                model_row_id,
                allowed_item_statuses=(ItemStatus.FAILED,),
                is_regenerate=False,
                now=now,
            )
            await commit_or_conflict(
                session, "Could not requeue batch items due to a concurrent state change."
            )
        return await self._queue_or_settle(detail, queued_at=now)

    async def regenerate(
        self,
        user_id: uuid.UUID,
        batch_id: uuid.UUID,
        *,
        model_row_id: uuid.UUID | None = None,
    ) -> BatchOut:
        now = self._clock()
        async with self._sf() as session:
            user = await self._require_user(session, user_id)
            batch = await self._owned_batch(session, user_id, batch_id)
            if batch.status in RUNNING_BATCH_STATUSES:
                raise ConflictError("This batch is still running.")
            if batch.regen_count >= MAX_REGENERATE:
                raise ConflictError(f"Regenerate limit reached ({MAX_REGENERATE}).")
            all_items = await generation_repo.list_items(session, batch.id)
            items = await self._eligible_items_with_source(session, user.id, all_items, now=now)
            if not items:
                raise ConflictError(
                    "The temporary previews were removed or expired. Please add the files again to regenerate."
                )
            detail = await self._requeue(
                session,
                user,
                batch,
                items,
                model_row_id,
                allowed_item_statuses=TERMINAL_ITEM_STATUSES,
                is_regenerate=True,
                now=now,
            )
            await commit_or_conflict(
                session, "Could not requeue batch items due to a concurrent state change."
            )
        return await self._queue_or_settle(detail, queued_at=now, is_regenerate=True)

    # --- Contributor Read & Export Projections ---

    async def detail(self, user_id: uuid.UUID, batch_id: uuid.UUID) -> BatchOut:
        async with self._sf() as session:
            batch = await self._owned_batch(session, user_id, batch_id)
            return await self._build_batch_detail(session, batch, now=self._clock())

    async def list_for_contributor(
        self,
        user_id: uuid.UUID,
        *,
        limit: int = 30,
        offset: int = 0,
        with_names: bool = False,
    ) -> list[BatchOut]:
        async with self._sf() as session:
            rows = await generation_repo.list_batches(session, user_id, limit=limit, offset=offset)
            counts = await generation_repo.count_items_with_source_by_batch(
                session, [b.id for b in rows], now=self._clock()
            )
            out = [_build_batch_out(b, sources=counts.get(b.id, SourceCounts())) for b in rows]
            if with_names:
                names = await generation_repo.first_item_names_by_batch(session, user_id, [b.id for b in rows])
                for batch in out:
                    batch.first_item_name = names.get(batch.id, "")
            return out

    async def active_batch_id(self, user_id: uuid.UUID) -> str:
        async with self._sf() as session:
            rows = await generation_repo.list_batches(session, user_id, limit=1)
            if rows and rows[0].status in RUNNING_BATCH_STATUSES:
                return str(rows[0].id)
            return ""

    async def export_csv(
        self,
        user_id: uuid.UUID,
        batch_id: uuid.UUID,
        export_format: str = ExportFormat.ADOBE_STOCK,
    ) -> BatchCsvExport:
        async with self._sf() as session:
            batch = await self._owned_batch(session, user_id, batch_id)
            items = await generation_repo.list_items(session, batch.id)
            csv_text = csv_service.build_csv(items, export_format, batch.user_context)
            filename = f"aidoforyou_{export_format}_{str(batch.id)[:8]}.csv"
            return BatchCsvExport(filename=filename, content=csv_text)

    # --- Worker Execution & Recovery Sweeps ---

    async def _fail_item_cas(
        self,
        session: AsyncSession,
        *,
        batch_id: uuid.UUID,
        item: GenerationItem,
        allowed_statuses: tuple[str, ...],
        failure: FailItem,
        now: datetime,
        elapsed_ms: int | None = None,
        storage_key: str | None = None,
        log_message: str | None = None,
    ) -> tuple[bool, str]:
        err_msg = item_failure.final_message(
            failure.error_message,
            refunded=item.credits_reserved > 0 and not item.credits_refunded,
        )
        admin_detail = failure.log_detail or failure.error_message
        values: dict[str, Any] = {
            "status": ItemStatus.FAILED,
            "error_code": failure.error_code,
            "error_message": err_msg,
        }
        if failure.fallback_chain:
            values["fallback_chain"] = list(failure.fallback_chain)
        if failure.available_fallbacks:
            values["available_fallbacks"] = list(failure.available_fallbacks)
        if elapsed_ms is not None:
            values["processing_time_ms"] = elapsed_ms
        won = await generation_repo.transition_item_cas(
            session,
            item.id,
            allowed_statuses=allowed_statuses,
            values=values,
            now=now,
        )
        if not won:
            return False, err_msg
        refund_note = failure.refund_note or f"Failed: {failure.error_code}"
        await credit_repo.refund_item_cas(session, item, refund_note)
        await log_repo.add_log(
            session,
            LogCategory.BATCH,
            (log_message or f"Item {item.id} failed: {failure.error_code}")[:1000],
            0,
            {
                "batch_id": str(batch_id),
                "fallback_chain": list(failure.fallback_chain),
                "error": admin_detail[:300],
            },
        )
        if failure.error_code == ItemFailureCode.STORAGE_ERROR and storage_key:
            await log_repo.add_log(
                session,
                LogCategory.STORAGE,
                f"Item {item.id} storage read failed: {admin_detail}"[:1000],
                503,
                {"batch_id": str(batch_id), "item_id": str(item.id), "storage_key": storage_key},
            )
        return True, err_msg

    async def _cancel_item_cas(
        self,
        session: AsyncSession,
        item: GenerationItem,
        *,
        allowed_statuses: tuple[str, ...],
        now: datetime,
    ) -> bool:
        won = await generation_repo.transition_item_cas(
            session,
            item.id,
            allowed_statuses=allowed_statuses,
            values={"status": ItemStatus.CANCELED},
            now=now,
        )
        if won:
            await credit_repo.refund_item_cas(session, item, "Batch canceled")
        return won

    async def _start_batch(self, batch_id: uuid.UUID) -> list[uuid.UUID] | None:
        now = self._clock()
        async with self._sf() as session:
            batch = await generation_repo.get_batch(session, batch_id)
            if batch is None or batch.status not in RUNNING_BATCH_STATUSES or batch.cancel_requested:
                return None
            stale = now - STALE_PROCESSING
            if batch.status == BatchStatus.PROCESSING:
                items = await generation_repo.list_items(session, batch_id)
                if last_run_activity(batch.started_at or batch.updated_at, items) >= stale:
                    # A queue may deliver a Batch again while its first run is still working on it.
                    log.info("batch_already_running", batch_id=str(batch_id))
                    return None
            if not await generation_repo.claim_batch_run(
                session, batch_id, status=batch.status, started_at=batch.started_at, now=now
            ):
                return None
            for item in await generation_repo.items_by_status(session, batch_id, [ItemStatus.PROCESSING]):
                if item.updated_at < stale:
                    await generation_repo.transition_item_cas(
                        session,
                        item.id,
                        allowed_statuses=(ItemStatus.PROCESSING,),
                        values={"status": ItemStatus.PENDING},
                        now=now,
                    )
            pending = [
                i.id for i in await generation_repo.items_by_status(session, batch_id, [ItemStatus.PENDING])
            ]
            await commit_with_retry(session)
        await batch_events.safe_publish(
            self._events,
            str(batch_id),
            {"type": "batch", "status": BatchStatus.PROCESSING, "batch_id": str(batch_id)},
        )
        return pending

    async def _claim_item_tx(
        self, batch_id: uuid.UUID, item_id: uuid.UUID, timeout_override: float | None
    ) -> tuple[ClaimedItem | None, dict[str, Any] | None]:
        now = self._clock()
        async with self._sf() as session:
            if not await generation_repo.claim_pending_item(session, item_id, now):
                await commit_with_retry(session)
                return None, None
            item = await generation_repo.get_item(session, item_id)
            batch = await generation_repo.get_batch(session, batch_id)
            if item is None or batch is None:
                await commit_with_retry(session)
                return None, None
            if batch.cancel_requested:
                await self._cancel_item_cas(session, item, allowed_statuses=(ItemStatus.PROCESSING,), now=now)
                await generation_repo.recount_batch(session, batch_id, now=now)
                await commit_with_retry(session)
                ev = batch_events.item_event(
                    batch_id, item_id, ItemStatus.CANCELED, item.original_filename, ""
                )
                return None, ev
            preview = None
            if item.asset_id is not None:
                available = await self._previews.lock_available(session, item.user_id, [item.asset_id], now=now)
                preview = available.get(item.asset_id)
            cfg = await provider_repo.get_settings_row(session)
            timeout_s = (
                timeout_override
                if timeout_override is not None
                else min(
                    max(float(cfg.api_timeout_seconds) * 2.5, DEFAULT_ITEM_TIMEOUT_FLOOR),
                    MAX_ITEM_TIMEOUT.total_seconds(),
                )
            )
            claimed = ClaimedItem(
                batch_id=batch_id,
                item_id=item_id,
                user_id=item.user_id,
                model_id=batch.model_row_id,
                asset_id=item.asset_id,
                storage_key=preview.storage_key if preview else None,
                mime_type=item.mime_type,
                text_input=item.text_input,
                user_context=batch.user_context,
                filename=item.original_filename,
                timeout_seconds=timeout_s,
                max_wait_seconds=((preview.expires_at if preview else now + PREVIEW_TTL) - now).total_seconds(),
            )
            await commit_with_retry(session)
            return claimed, None

    async def _settle_complete(
        self,
        session: AsyncSession,
        item: GenerationItem,
        s: CompleteItem,
        *,
        now: datetime,
    ) -> bool:
        meta, audit = s.metadata, s.metadata.pre_generation_audit
        return await generation_repo.transition_item_cas(
            session,
            item.id,
            allowed_statuses=(ItemStatus.PROCESSING,),
            require_unrefunded=True,
            now=now,
            values={
                "status": ItemStatus.COMPLETED,
                "content_type": meta.content_type,
                "category": meta.category,
                "category_id": meta.category_id,
                "title": meta.title,
                "keywords": meta.keywords,
                "audit": audit.model_dump(),
                "active_modules": audit.detected_modules,
                "commercial_concept": audit.commercial_concept,
                "model_row_id": s.model_id,
                "model_label_used": s.model_label,
                "provider_name_used": s.provider_name,
                "fallback_chain": list(s.fallback_chain),
                "processing_time_ms": s.elapsed_ms,
                "completed_at": now,
            },
        )

    async def _settle_item(
        self,
        data: ClaimedItem,
        settlement: ItemSettlement | Literal[_WaitOver.CANCELED],
        *,
        started_at: datetime,
    ) -> None:
        now = self._clock()
        status, err_msg, counts = ItemStatus.FAILED, "", {}
        async with self._sf() as session:
            item = await generation_repo.get_item(session, data.item_id)
            if item is None or item.credits_refunded or item.status != ItemStatus.PROCESSING:
                return
            match settlement:
                case _WaitOver.CANCELED:
                    if not await self._cancel_item_cas(
                        session, item, allowed_statuses=(ItemStatus.PROCESSING,), now=now
                    ):
                        return
                    status = ItemStatus.CANCELED
                case CompleteItem():
                    if not await self._settle_complete(session, item, settlement, now=now):
                        return
                    status = ItemStatus.COMPLETED
                case FailItem():
                    elapsed_ms = int(max(0.0, (now - started_at).total_seconds() * 1000))
                    won, err_msg = await self._fail_item_cas(
                        session,
                        batch_id=data.batch_id,
                        item=item,
                        allowed_statuses=(ItemStatus.PROCESSING,),
                        failure=settlement,
                        now=now,
                        elapsed_ms=elapsed_ms,
                        storage_key=data.storage_key,
                    )
                    if not won:
                        return
                case _ as unreachable:
                    assert_never(unreachable)
            counts = await generation_repo.recount_batch(session, data.batch_id, now=now)
            if status == ItemStatus.COMPLETED and data.asset_id is not None:
                await self._previews.purge_and_commit(session, data.user_id, data.asset_id)
            else:
                await commit_with_retry(session)
        await self._publish_all(
            data.batch_id,
            [
                batch_events.item_event(data.batch_id, data.item_id, status, data.filename, err_msg),
                batch_events.progress_event(data.batch_id, counts),
            ],
        )

    async def _process_single_item(
        self,
        batch_id: uuid.UUID,
        item_id: uuid.UUID,
        execute_item: ItemExecutor,
        *,
        timeout_override: float | None,
    ) -> None:
        started = self._clock()
        claimed, cancel_ev = await self._claim_item_tx(batch_id, item_id, timeout_override)
        if cancel_ev is not None:
            await batch_events.safe_publish(self._events, str(batch_id), cancel_ev)
        if claimed is None:
            return
        await batch_events.safe_publish(
            self._events,
            str(batch_id),
            batch_events.item_event(batch_id, item_id, ItemStatus.PROCESSING, claimed.filename, ""),
        )
        item_time = _ItemTime(
            claimed,
            beat=lambda: self._beat_waiting_item(claimed),
            announce=lambda waiting: self._announce_waiting(claimed, waiting),
            heartbeat_seconds=self._slot_heartbeat_seconds,
        )
        settlement: ItemSettlement | _Stopped
        try:
            settlement = await item_time.run(lambda: execute_item(claimed, item_time))
        except Exception as exc:
            log.exception("item_failed", item_id=str(item_id), error=type(exc).__name__)
            settlement = FailItem(
                ItemFailureCode.INTERNAL_ERROR, item_failure.internal_error(type(exc).__name__)
            )
        if settlement is not _WaitOver.SETTLED_ELSEWHERE:
            await self._settle_item(claimed, settlement, started_at=started)

    async def _beat_waiting_item(self, claimed: ClaimedItem) -> _WaitOver | None:
        """Keep a waiting Item from looking stalled, in a session of its own (DATA-2)."""
        now = self._clock()
        async with self._sf() as session:
            alive = await generation_repo.transition_item_cas(
                session,
                claimed.item_id,
                allowed_statuses=(ItemStatus.PROCESSING,),
                values={},
                now=now,
            )
            batch = await generation_repo.get_batch(session, claimed.batch_id)
            await commit_with_retry(session)
        if not alive or batch is None:
            return _WaitOver.SETTLED_ELSEWHERE
        return _WaitOver.CANCELED if batch.cancel_requested else None

    async def _announce_waiting(self, claimed: ClaimedItem, waiting: bool) -> None:
        await batch_events.safe_publish(
            self._events,
            str(claimed.batch_id),
            batch_events.item_event(
                claimed.batch_id,
                claimed.item_id,
                ItemStatus.PROCESSING,
                claimed.filename,
                "",
                waiting=waiting,
            ),
        )

    async def _finalize_batch(self, batch_id: uuid.UUID) -> None:
        now = self._clock()
        outbound: list[dict[str, Any]] = []
        async with self._sf() as session:
            batch = await generation_repo.get_batch(session, batch_id)
            if batch is None or batch.status not in RUNNING_BATCH_STATUSES:
                return
            stranded = await generation_repo.items_by_status(
                session, batch_id, [ItemStatus.PENDING, ItemStatus.PROCESSING]
            )
            for item in stranded:
                won, err_msg = await self._fail_item_cas(
                    session,
                    batch_id=batch_id,
                    item=item,
                    allowed_statuses=(ItemStatus.PENDING, ItemStatus.PROCESSING),
                    failure=FailItem(
                        ItemFailureCode.INTERRUPTED,
                        item_failure.INTERRUPTED,
                        refund_note=f"Recovered: {ItemFailureCode.INTERRUPTED}",
                    ),
                    now=now,
                    log_message=f"Item {item.id} stranded after Batch processing and marked failed",
                )
                if won:
                    outbound.append(
                        batch_events.item_event(
                            batch_id, item.id, ItemStatus.FAILED, item.original_filename, err_msg
                        )
                    )
            counts, terminal_payload = await self._complete_if_settled(session, batch, now=now)
            await commit_with_retry(session)
            if terminal_payload is not None:
                outbound.append(terminal_payload)
            elif outbound:
                outbound.append(batch_events.progress_event(batch_id, counts))
        await self._publish_all(batch_id, outbound)

    async def run_batch(
        self,
        batch_id: uuid.UUID,
        execute_item: ItemExecutor,
        *,
        concurrency: int = 4,
        item_timeout_seconds: float | None = None,
    ) -> None:
        pending = await self._start_batch(batch_id)
        if pending is None:
            return
        try:
            sem = asyncio.Semaphore(concurrency)

            async def _run(item_id: uuid.UUID) -> None:
                async with sem:
                    await self._process_single_item(
                        batch_id, item_id, execute_item, timeout_override=item_timeout_seconds
                    )

            results = await asyncio.gather(*(_run(i) for i in pending), return_exceptions=True)
            for item_id, res in zip(pending, results, strict=False):
                if isinstance(res, BaseException):
                    log.error(
                        "batch_item_unhandled",
                        batch_id=str(batch_id),
                        item_id=str(item_id),
                        error=f"{type(res).__name__}: {res}",
                        exc_info=res,
                    )
        except Exception as exc:
            log.exception(
                "batch_processing_error", batch_id=str(batch_id), error=f"{type(exc).__name__}: {exc}"
            )
        finally:
            await self._finalize_batch(batch_id)

    async def _recover_batch(
        self,
        session: AsyncSession,
        batch: GenerationBatch,
        cutoff: datetime,
        fail_all_inflight: bool,
        now: datetime,
    ) -> tuple[int, list[dict[str, Any]]]:
        items = await generation_repo.list_items(session, batch.id)
        active = [i for i in items if i.status in (ItemStatus.PENDING, ItemStatus.PROCESSING)]
        activity = last_run_activity(batch.started_at or batch.updated_at, items)
        recovered = 0
        events_out: list[dict[str, Any]] = []
        for item in active:
            ref_time = activity if item.status == ItemStatus.PENDING else item.updated_at
            if not fail_all_inflight and ref_time >= cutoff:
                continue
            won, err_msg = await self._fail_item_cas(
                session,
                batch_id=batch.id,
                item=item,
                allowed_statuses=(item.status,),  # skip an Item claimed since it was read as waiting
                failure=FailItem(
                    ItemFailureCode.INTERRUPTED,
                    item_failure.INTERRUPTED,
                    refund_note="Recovered Interrupted Item",
                ),
                now=now,
                log_message=f"Item {item.id} interrupted and recovered",
            )
            if won:
                recovered += 1
                events_out.append(
                    batch_events.item_event(
                        batch.id, item.id, ItemStatus.FAILED, item.original_filename, err_msg
                    )
                )
        if not (recovered or fail_all_inflight or (not active and activity < cutoff)):
            return recovered, events_out
        counts, terminal_payload = await self._complete_if_settled(session, batch, now=now)
        if terminal_payload is not None:
            events_out.append(terminal_payload)
        elif recovered:
            events_out.append(batch_events.progress_event(batch.id, counts))
        return recovered, events_out

    async def recover_stale(
        self,
        *,
        stale_after: timedelta = STALE_PROCESSING,
        fail_all_inflight: bool = False,
    ) -> int:
        """Transition stranded pending/processing items to `failed` and refund credits."""
        now = self._clock()
        cutoff = now - stale_after
        recovered_items = 0
        finalized_batches = 0
        outbound_by_batch: list[tuple[uuid.UUID, list[dict[str, Any]]]] = []
        async with self._sf() as session:
            for batch in await generation_repo.list_inflight_batches(session):
                recovered, events_out = await self._recover_batch(
                    session, batch, cutoff, fail_all_inflight, now
                )
                recovered_items += recovered
                if any(ev.get("type") == "batch" for ev in events_out):
                    finalized_batches += 1
                if events_out:
                    outbound_by_batch.append((batch.id, events_out))
            if recovered_items or finalized_batches:
                await commit_with_retry(session)
        for batch_id, payloads in outbound_by_batch:
            await self._publish_all(batch_id, payloads)
        if recovered_items:
            log.warning(
                "stale_items_recovered", count=recovered_items, batches=finalized_batches
            )
        return recovered_items
