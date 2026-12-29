"""Application settings (12-factor, loaded from environment / .env)."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_INSECURE_SECRET_KEY = "change-me-in-production-please-use-a-long-random-string"
# Every example secret in .env.example carries this text, and that file is public.
EXAMPLE_VALUE_MARKER = "replace-with"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    app_env: str = "development"
    app_name: str = "AIdoforyou Stock Metadata"
    app_url: str = "http://localhost:8000"
    secret_key: str = DEFAULT_INSECURE_SECRET_KEY
    encryption_key: str = ""

    database_url: str = "sqlite+aiosqlite:///./metadata.db"
    redis_url: str = "redis://localhost:6379/0"
    task_queue_backend: str = "inprocess"  # taskiq | inprocess
    storage_backend: str = "local"  # local | memory
    transit_storage_dir: str = "/var/tmp/stock-metadata-transit"

    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 14
    session_expire_hours: int = 24 * 7

    cors_origins: str = ""
    trusted_proxy_ips: str = ""
    cookie_secure: bool = False
    allow_private_byok_urls: bool = False
    # For the Production Mode check in CI, which has no Turnstile keys.
    allow_registration_without_turnstile: bool = False

    bootstrap_admin_email: str = "admin@example.com"
    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = ""

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = "no-reply@example.com"

    # The service's own prompts, kept out of this public repository. Without the file the built-in generic ones apply.
    prompts_file: str = "private/prompts.json"

    log_level: str = "INFO"
    seed_on_startup: bool = True

    @property
    def email_enabled(self) -> bool:
        return bool(self.smtp_host.strip())

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() == "production"

    @property
    def registration_needs_turnstile(self) -> bool:
        return self.is_production and not self.allow_registration_without_turnstile

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def trusted_proxy_set(self) -> set[str]:
        return {ip.strip() for ip in self.trusted_proxy_ips.split(",") if ip.strip()}

    def validate_production_security(self) -> None:
        if not self.is_production:
            return
        # The two URLs carry the database and Redis passwords.
        for name, source in (
            ("SECRET_KEY", "SECRET_KEY"),
            ("ENCRYPTION_KEY", "ENCRYPTION_KEY"),
            ("DATABASE_URL", "POSTGRES_PASSWORD"),
            ("REDIS_URL", "REDIS_PASSWORD"),
        ):
            if EXAMPLE_VALUE_MARKER in getattr(self, name.lower()).lower():
                raise RuntimeError(
                    f"Production {name} still contains an example value. "
                    f"Set {source} to a new secret made with `openssl rand -hex 32`."
                )
        secret = self.secret_key.strip()
        enc = self.encryption_key.strip()
        if secret == DEFAULT_INSECURE_SECRET_KEY or len(secret) < 32:
            raise RuntimeError("Production SECRET_KEY must be replaced with at least 32 random characters.")
        if len(enc) < 32 or enc == secret:
            raise RuntimeError("Production ENCRYPTION_KEY must be at least 32 chars and distinct from SECRET_KEY.")
        if not self.cookie_secure:
            raise RuntimeError("COOKIE_SECURE must be true in production.")
        if self.storage_backend.strip().lower() != "local" or not self.transit_storage_dir.strip():
            raise RuntimeError("Production requires STORAGE_BACKEND=local with a valid TRANSIT_STORAGE_DIR.")


@lru_cache
def get_settings() -> Settings:
    return Settings()
