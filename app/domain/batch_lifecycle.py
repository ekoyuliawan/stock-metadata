"""Pure batch lifecycle value objects, item settlement union, and status state machine."""

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal, Protocol

from app.domain.item_failure import ItemFailureCode
from app.models.enums import RUNNING_BATCH_STATUSES, BatchStatus, ItemStatus
from app.schemas.ai import GeneratedMetadata

STALE_PROCESSING: Final[timedelta] = timedelta(minutes=10)
# Below STALE_PROCESSING, so a healthy Item is never taken for a stalled one.
MAX_ITEM_TIMEOUT: Final[timedelta] = timedelta(minutes=9)
TERMINAL_ITEM_STATUSES: Final[tuple[ItemStatus, ...]] = (
    ItemStatus.COMPLETED,
    ItemStatus.FAILED,
    ItemStatus.CANCELED,
)


@dataclass(frozen=True, slots=True)
class ItemTallies:
    pending: int = 0
    processing: int = 0
    completed: int = 0
    failed: int = 0
    canceled: int = 0

    @classmethod
    def from_counts(cls, counts: Mapping[str, int]) -> ItemTallies:
        return cls(
            pending=counts.get(ItemStatus.PENDING, 0),
            processing=counts.get(ItemStatus.PROCESSING, 0),
            completed=counts.get(ItemStatus.COMPLETED, 0),
            failed=counts.get(ItemStatus.FAILED, 0),
            canceled=counts.get(ItemStatus.CANCELED, 0),
        )

    @property
    def has_active(self) -> bool:
        return self.pending > 0 or self.processing > 0


@dataclass(frozen=True, slots=True)
class SourceCounts:
    """Items of one Batch whose source can still be processed again."""

    items: int = 0
    failed_items: int = 0


@dataclass(frozen=True, slots=True)
class ClaimedItem:
    batch_id: uuid.UUID
    item_id: uuid.UUID
    user_id: uuid.UUID
    model_id: uuid.UUID | None
    asset_id: uuid.UUID | None
    storage_key: str | None
    mime_type: str
    text_input: str
    user_context: str
    filename: str
    timeout_seconds: float  # for the work on the Item; the wait for a Peak RPM slot is not counted
    max_wait_seconds: float  # for that wait, until the Temporary Preview expires


@dataclass(frozen=True, slots=True)
class CompleteItem:
    metadata: GeneratedMetadata
    model_id: uuid.UUID
    model_label: str
    provider_name: str
    fallback_chain: tuple[str, ...]
    elapsed_ms: int
    refund_due: Literal[False] = False


@dataclass(frozen=True, slots=True)
class FailItem:
    error_code: ItemFailureCode
    error_message: str
    fallback_chain: tuple[str, ...] = ()
    available_fallbacks: tuple[dict[str, Any], ...] = ()
    refund_note: str = ""
    refund_due: Literal[True] = True
    log_detail: str = ""  # for the Admin only


type ItemSettlement = CompleteItem | FailItem


class ItemActivity(Protocol):
    @property
    def status(self) -> str: ...
    @property
    def error_code(self) -> str: ...
    @property
    def updated_at(self) -> datetime: ...


def last_run_activity(run_started_at: datetime, items: Iterable[ItemActivity]) -> datetime:
    """When a run of a Batch last made progress: its start, or the latest claim or settlement of an Item.

    Items failed as `interrupted` are ignored: Recovery sets that itself and must not prolong a stopped run.
    """
    progress = (
        item.updated_at
        for item in items
        if item.status != ItemStatus.PENDING and item.error_code != ItemFailureCode.INTERRUPTED
    )
    return max([run_started_at, *progress])


def derive_batch_status(tallies: ItemTallies, *, cancel_requested: bool) -> BatchStatus:
    """Resolve terminal batch status strictly from item counts and cancel intent."""
    if tallies.failed == 0 and tallies.canceled == 0:
        return BatchStatus.COMPLETED
    if tallies.failed == 0 and (cancel_requested or tallies.canceled > 0):
        return BatchStatus.CANCELED
    if tallies.completed == 0:
        return BatchStatus.FAILED
    return BatchStatus.PARTIAL


def compute_can_regenerate(
    *,
    status: str,
    regen_count: int,
    regenerable_items: int,
    max_regenerations: int,
) -> bool:
    """Return True iff the Batch is terminal, under the Regenerate cap, and has live item sources."""
    return (
        status not in RUNNING_BATCH_STATUSES
        and regen_count < max_regenerations
        and regenerable_items > 0
    )
