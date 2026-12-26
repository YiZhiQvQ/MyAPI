"""Aggregate all `/api` routers."""

from __future__ import annotations

from fastapi import APIRouter

from .analytics_routes import router as analytics_router
from .auth_routes import router as auth_router
from .budgets_routes import router as budgets_router
from .channels_routes import router as channels_router
from .docs_routes import router as docs_router
from .employees_routes import router as employees_router
from .maintenance_routes import router as maintenance_router
from .models_routes import router as models_router
from .mods_routes import router as mods_router
from .settings_routes import router as settings_router
from .tokens_routes import router as tokens_router
from .upgrade_routes import router as upgrade_router

api_router = APIRouter()
api_router.include_router(auth_router)
api_router.include_router(budgets_router)
api_router.include_router(analytics_router)
api_router.include_router(employees_router)
api_router.include_router(maintenance_router)
api_router.include_router(tokens_router)
api_router.include_router(channels_router)
api_router.include_router(models_router)
api_router.include_router(mods_router)
api_router.include_router(settings_router)
api_router.include_router(upgrade_router)
api_router.include_router(docs_router)
