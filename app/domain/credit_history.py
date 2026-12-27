"""One line of a Contributor's credit history."""

import uuid
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class CreditEntry:
    """A single ledger row, or all Reservations and Refunds of one Batch together."""

    id: uuid.UUID
    reason: str
    delta: int
    balance_after: int
    note: str
    created_at: datetime
