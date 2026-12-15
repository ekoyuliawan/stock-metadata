"""User BYOK provider, key, model, preset and connection-test endpoints."""

from app.api.v1.catalog_router import build_scoped_catalog_router

router = build_scoped_catalog_router(prefix="/byok", tag="byok", mode="byok", include_presets=True)
