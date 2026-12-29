"""Who Google says is signing in, and what may be done with that."""

import re
from dataclasses import dataclass
from enum import StrEnum

GOOGLE_PROVIDER = "google"
USERNAME_MAX = 24
USERNAME_FALLBACK = "contributor"


class GoogleLoginFailure(StrEnum):
    """The only values `/login?error=` shows a sentence for."""

    CANCELED = "canceled"
    EXPIRED = "expired"
    GOOGLE = "google"
    UNVERIFIED = "unverified"
    PASSWORD_NEEDED = "password_needed"
    ADMIN = "admin"
    DISABLED = "disabled"
    TOO_MANY = "too_many"
    OFF = "off"


@dataclass(frozen=True)
class GoogleIdentity:
    """The parts of an ID token that are used. The email and `sub` are the only ones kept."""

    sub: str
    email: str
    email_verified: bool
    hosted_domain: str = ""

    @property
    def google_is_authoritative(self) -> bool:
        """Whether Google runs this mailbox, so that nobody else can own the address."""
        return self.email_verified and (self.email.endswith("@gmail.com") or bool(self.hosted_domain))


def username_base(email: str) -> str:
    """A username from the part of the address before `@`, within the rules of registration."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "", email.partition("@")[0])[:USERNAME_MAX]
    return cleaned if len(cleaned) >= 3 else USERNAME_FALLBACK
