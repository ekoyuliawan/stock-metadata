"""Master /api/v1 router."""

from fastapi import APIRouter

from app.api.v1 import admin, assets, auth, batches, byok, presets

router = APIRouter(prefix="/api/v1")
router.include_router(auth.router)
router.include_router(assets.router)
router.include_router(batches.router)
router.include_router(byok.router)
router.include_router(presets.router)
router.include_router(admin.router)
