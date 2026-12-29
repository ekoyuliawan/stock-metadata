"""Password hashing, tokens, CSRF and at-rest encryption helpers."""

import base64
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography.fernet import Fernet, InvalidToken
from pwdlib import PasswordHash

from app.core.config import Settings, get_settings
from app.core.exceptions import AuthError

_hasher = PasswordHash.recommended()


class SecretDecryptError(AuthError):
    """A stored secret was not encrypted with the current key."""


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password, password_hash)
    except Exception:
        return False


def generate_token(nbytes: int = 32) -> str:
    return secrets.token_urlsafe(nbytes)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(24)


def verify_csrf(cookie_value: str | None, header_value: str | None) -> bool:
    if not cookie_value or not header_value:
        return False
    return hmac.compare_digest(cookie_value, header_value)


def _create_jwt(sub: str, kind: str, ttl: timedelta, settings: Settings, extra: dict[str, Any]) -> str:
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": sub,
        "type": kind,
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
        "jti": secrets.token_hex(8),
        **extra,
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)


def create_access_token(user_id: str, settings: Settings | None = None, **extra: Any) -> str:
    s = settings or get_settings()
    return _create_jwt(user_id, "access", timedelta(minutes=s.access_token_expire_minutes), s, extra)


def create_refresh_token(user_id: str, session_id: str, settings: Settings | None = None) -> str:
    s = settings or get_settings()
    return _create_jwt(user_id, "refresh", timedelta(days=s.refresh_token_expire_days), s, {"sid": session_id})


OAUTH_STATE_TYPE = "google_state"


def create_oauth_state_token(claims: dict[str, str], ttl: timedelta, settings: Settings) -> str:
    """What one sign-in with Google must come back with, signed for the browser to hold."""
    return _create_jwt("google", OAUTH_STATE_TYPE, ttl, settings, claims)


def decode_token(token: str, expected_type: str, settings: Settings | None = None) -> dict[str, Any]:
    s = settings or get_settings()
    try:
        payload: dict[str, Any] = jwt.decode(token, s.secret_key, algorithms=[s.jwt_algorithm])
    except jwt.PyJWTError as exc:
        raise AuthError("Invalid or expired token.") from exc
    if payload.get("type") != expected_type:
        raise AuthError("Invalid token type.")
    return payload


def _fernet(settings: Settings | None = None) -> Fernet:
    s = settings or get_settings()
    raw = s.encryption_key or s.secret_key
    try:
        return Fernet(raw.encode("utf-8"))
    except ValueError, TypeError:
        derived = base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest())
        return Fernet(derived)


def encrypt_secret(plain: str, settings: Settings | None = None) -> str:
    return _fernet(settings).encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt_secret(token: str, settings: Settings | None = None) -> str:
    try:
        return _fernet(settings).decrypt(token.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise SecretDecryptError("Stored secret cannot be decrypted (wrong ENCRYPTION_KEY?).") from exc


def mask_key(key: str) -> str:
    if len(key) <= 10:
        return "***"
    return f"{key[:4]}...{key[-4:]}"
