"""Production Mode refuses to start while a secret is still the example value from .env.example."""

from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings

ENV_EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"
STRONG: dict[str, Any] = {
    "secret_key": "a" * 64,
    "encryption_key": "b" * 64,
    "database_url": "postgresql+asyncpg://metadata:strong-db-password@postgres:5432/metadata",
    "redis_url": "redis://:strong-redis-password@redis:6379/0",
}
EXAMPLES: dict[str, Any] = {
    "secret_key": "replace-with-a-64-char-random-secret",
    "encryption_key": "REPLACE-WITH-a-distinct-64-char-random-secret",
    "database_url": "postgresql+asyncpg://metadata:replace-with-strong-postgres-password@postgres:5432/metadata",
    "redis_url": "redis://:Replace-With-strong-redis-password@redis:6379/0",
}


@pytest.fixture(autouse=True)
def _no_settings_in_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Process variables win over `_env_file`, so none of them may leak into these settings."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
        monkeypatch.delenv(name, raising=False)


def _settings(env_file: Path | None = None, **overrides: Any) -> Settings:
    values = {"app_env": "production", "cookie_secure": True, **overrides}
    return Settings(_env_file=env_file, **values)


def test_copied_env_example_cannot_start_production() -> None:
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        _settings(ENV_EXAMPLE).validate_production_security()


@pytest.mark.parametrize("field", list(EXAMPLES))
def test_each_example_value_is_refused_without_printing_it(field: str) -> None:
    settings = _settings(**{**STRONG, field: EXAMPLES[field]})

    with pytest.raises(RuntimeError) as refused:
        settings.validate_production_security()

    message = str(refused.value)
    assert field.upper() in message
    assert "openssl rand -hex 32" in message
    assert EXAMPLES[field] not in message


def test_strong_values_pass_production() -> None:
    _settings(**STRONG).validate_production_security()


def test_local_mode_accepts_the_example_values() -> None:
    _settings(ENV_EXAMPLE, app_env="development", cookie_secure=False).validate_production_security()
    _settings(app_env="development", **EXAMPLES).validate_production_security()
