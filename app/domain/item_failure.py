"""Failure codes of an Item and the text a Contributor reads for each.

A Provider's own text belongs in a message only for the Contributor's own BYOK Connection (SEC-3).
"""

from enum import StrEnum
from typing import Final

_MAX_MESSAGE_CHARS: Final = 1000
_MAX_REASON_CHARS: Final = 300
_REFUND_SENTENCE: Final = " Your reserved Credits were refunded."


class ItemFailureCode(StrEnum):
    ALL_MODELS_EXHAUSTED = "all_models_exhausted"
    PROVIDER_REJECTED = "provider_rejected"
    UNSUPPORTED_MEDIA = "unsupported_media"
    ASSET_EXPIRED = "asset_expired"
    STORAGE_ERROR = "storage_error"
    TIMEOUT = "timeout"
    INTERRUPTED = "interrupted"
    MODEL_MISSING = "model_missing"
    INTERNAL_ERROR = "internal_error"


PLATFORM_EXHAUSTED: Final = (
    "All available Models in this Tier are busy or unreachable. Try again shortly or choose another Model."
)
NO_USABLE_BYOK_KEY: Final = (
    "None of your API keys for this Model can be used right now. "
    "Check your BYOK Connections, or try again in a few minutes."
)
PLATFORM_REJECTED: Final = (
    "The AI Provider rejected this request. Try another Model or adjust your Contributor Context."
)
PREVIEW_TOO_LARGE: Final = "The temporary preview exceeds the 10 MB limit for AI inspection."
PREVIEW_NOT_AN_IMAGE: Final = "The temporary preview is not a valid JPEG, PNG, or WEBP image."
ASSET_EXPIRED: Final = (
    "The temporary preview is no longer available. Previews are kept for up to 30 minutes. "
    "Please add the file again in a new batch."
)
STORAGE_ERROR: Final = "Temporary preview storage is unavailable. Please try again shortly."
TIMEOUT: Final = "Generation timed out waiting for the AI Provider. Try again or choose another Model."
QUEUE_TIMEOUT: Final = "The AI Provider's queue was too long. Try again later or choose another Model."
INTERRUPTED: Final = "Processing was interrupted. Please try again."
NOT_STARTED: Final = "Processing could not be started. Please try again in a moment."
MODEL_MISSING: Final = "The selected Model was removed. Please choose another Model."


def byok_exhausted(reason: str) -> str:
    return f"The AI Provider could not complete this request: {reason[:_MAX_REASON_CHARS]}"


def byok_rejected(reason: str) -> str:
    return f"The AI Provider rejected this request: {reason[:_MAX_REASON_CHARS]}"


def internal_error(error_type: str) -> str:
    return f"Unexpected processing error ({error_type})."


def final_message(message: str, *, refunded: bool) -> str:
    """The message as stored on the Item. A long one is cut, never the refund sentence."""
    suffix = _REFUND_SENTENCE if refunded else ""
    return message[: _MAX_MESSAGE_CHARS - len(suffix)] + suffix
