"""Pure media temporary preview policy, magic-byte sniffing, and transit path invariants."""

import re
import unicodedata
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import Final

from app.core.exceptions import DomainValidationError, StorageError

ALLOWED_PREVIEW_MIME_TYPES: Final[frozenset[str]] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
    }
)

DEFAULT_MAX_PREVIEW_MB: Final[int] = 5
MAX_PREVIEW_UPLOAD_MB_CAP: Final[int] = 10
MAX_INLINE_MEDIA_BYTES: Final[int] = MAX_PREVIEW_UPLOAD_MB_CAP * 1024 * 1024
PREVIEW_TTL: Final[timedelta] = timedelta(minutes=30)
HEADER_BYTES: Final[int] = 64
ACTIVE_PREVIEW_BATCHES: Final[int] = 3  # an account may hold this many full Batches of active previews
MAX_ACTIVE_PREVIEW_BYTES: Final[int] = 80 * 1024 * 1024
MAX_FILENAME_CHARS: Final[int] = 255  # the original_filename columns are String(255)

VIDEO_EXTENSIONS: Final[frozenset[str]] = frozenset({".mp4", ".mov", ".webm"})
VECTOR_EXTENSIONS: Final[frozenset[str]] = frozenset({".svg"})
RASTER_EXTENSIONS: Final[frozenset[str]] = frozenset({".jpg", ".jpeg", ".png", ".webp"})


class SourceMediaKind(StrEnum):
    VIDEO = "video"
    VECTOR = "vector"
    RASTER = "raster"
    TEXT = "text"


def infer_source_media_kind(original_filename: str | None, *, has_image: bool = True) -> SourceMediaKind:
    """Infer original asset modality from filename extension with zero I/O."""
    if not has_image:
        return SourceMediaKind.TEXT
    if not original_filename or not original_filename.strip():
        return SourceMediaKind.RASTER
    suffix = Path(clean_original_filename(original_filename)).suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        return SourceMediaKind.VIDEO
    if suffix in VECTOR_EXTENSIONS:
        return SourceMediaKind.VECTOR
    return SourceMediaKind.RASTER

_UNSAFE_FILENAME_CHARS = re.compile(r"[^\w.\- ()\[\]]+")


def clamp_preview_limit_mb(configured_mb: int | None) -> int:
    """Enforce the strict 1..10 MB ceiling regardless of legacy DB seed values."""
    if configured_mb is None:
        return DEFAULT_MAX_PREVIEW_MB
    return max(1, min(int(configured_mb), MAX_PREVIEW_UPLOAD_MB_CAP))


def exceeds_preview_quota(*, active_count: int, active_bytes: int, new_bytes: int, max_bulk_files: int) -> bool:
    """Whether one more upload would take an account past what it may hold in Transit."""
    return (
        active_count >= ACTIVE_PREVIEW_BATCHES * max_bulk_files
        or active_bytes + new_bytes > MAX_ACTIVE_PREVIEW_BYTES
    )


def clean_original_filename(raw: str | None) -> str:
    """Return the Contributor's real file name, for storing, showing and CSV export.

    Agencies match a CSV row to an upload by exact name, so only what cannot be part of a file name is
    removed: any path, control characters and surrounding whitespace. A long name is cut in the stem.
    """
    basename = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in basename if unicodedata.category(c) != "Cc").strip()
    if name in {"", ".", ".."}:
        return "preview.jpg"
    if len(name) <= MAX_FILENAME_CHARS:
        return name
    suffix = Path(name).suffix
    if len(suffix) >= MAX_FILENAME_CHARS:
        return name[:MAX_FILENAME_CHARS]
    return name[: MAX_FILENAME_CHARS - len(suffix)] + suffix


def sanitize_original_filename(raw: str | None) -> str:
    """Return the restricted form of a file name that is safe to put in a prompt.

    Never store or export this form; use ``clean_original_filename`` for that.
    """
    candidate = clean_original_filename(raw)
    cleaned = _UNSAFE_FILENAME_CHARS.sub("_", candidate).strip(" .")
    if not cleaned:
        return "preview.jpg"
    return cleaned[:200]


def validate_preview_magic_bytes(header: bytes) -> str:
    """Identify and allow only real JPEG, PNG, or WEBP raster byte headers."""
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    raise DomainValidationError(
        "The temporary preview must be a valid JPEG, PNG, or WEBP image.",
        details={"reason": "invalid_preview_magic_bytes"},
    )


def resolve_transit_path(root: Path, key: str) -> Path:
    """Resolve a storage key strictly beneath the configured transit root directory."""
    if not key or "\x00" in key:
        raise StorageError("Invalid transit storage key.")
    rel = Path(key)
    if rel.is_absolute() or ".." in rel.parts:
        raise StorageError("Invalid transit storage key.")
    resolved_root = root.resolve()
    target = (resolved_root / rel).resolve()
    if target == resolved_root or not target.is_relative_to(resolved_root):
        raise StorageError("Invalid transit storage key.")
    return target
