"""MyAPI Mods engine — declarative rules, JS scripts, builtin rules & scheduler.

Integration surface for the lead (``myapi/app.py``, ``myapi/relay.py`` and
``myapi/admin/mods_routes.py``)::

    from myapi.mods import ModEngine, ModScheduler
    from myapi.mods import service as mods_service

    engine = ModEngine(db, settings, http_client=http_client)
    scheduler = ModScheduler(db, settings, engine)
    await scheduler.start() / await scheduler.stop()

    # request hooks (never raise; see ModEngine docstrings)
    ctx = await engine.prepare_request(ctx)
    candidates = await engine.filter_channels(ctx, candidates)
    await engine.on_response(ctx, {"status": status, "usage": usage})
    await engine.on_usage(ctx)

    # admin service (sync)
    mods_service.ensure_builtin_mods(db)
    mods_service.list_mods(db, runs_limit=30)
    mods_service.get_mod(db, mod_id)
    mods_service.create_mod(db, payload)
    mods_service.update_mod(db, mod_id, payload)
    mods_service.delete_mod(db, mod_id)
    mods_service.toggle_mod(db, mod_id, enabled)
    mods_service.list_mod_runs(db, mod_id, limit=50)
"""

from __future__ import annotations

from . import builtin, declarative, jssandbox, scheduler, service
from .declarative import DeclarativeError
from .engine import MAX_MOD_RUNS, ModEngine
from .jssandbox import JSSandboxError
from .scheduler import (
    CronError,
    ModScheduler,
    bind_scheduler,
    cron_matches,
    get_active_scheduler,
    get_scheduler_status,
    is_mod_due,
    parse_cron,
    validate_cron,
)
from .service import (
    ACTION_HELP,
    CONDITION_HELP,
    JS_TEMPLATE,
    ModNotFoundError,
    ModValidationError,
    create_mod,
    delete_mod,
    ensure_builtin_mods,
    get_mod,
    get_mod_runs,
    list_mod_runs,
    list_mods,
    seed_builtin_mods,
    toggle_mod,
    update_mod,
)


def js_available() -> bool:
    """True when a JS engine backend (quickjs / quickjs-ng / mini-racer) is importable."""
    return jssandbox.available()


def js_backend() -> str:
    """``"quickjs"``, ``"mini-racer"`` or ``""`` (unavailable)."""
    return jssandbox.backend_name()


__all__ = [
    "ModEngine",
    "ModScheduler",
    "MAX_MOD_RUNS",
    "CronError",
    "DeclarativeError",
    "JSSandboxError",
    "ModValidationError",
    "ModNotFoundError",
    # service
    "ensure_builtin_mods",
    "seed_builtin_mods",
    "list_mods",
    "get_mod",
    "get_mod_runs",
    "list_mod_runs",
    "create_mod",
    "update_mod",
    "delete_mod",
    "toggle_mod",
    "CONDITION_HELP",
    "ACTION_HELP",
    "JS_TEMPLATE",
    # scheduler helpers
    "bind_scheduler",
    "get_active_scheduler",
    "get_scheduler_status",
    "is_mod_due",
    "cron_matches",
    "parse_cron",
    "validate_cron",
    # js backend info
    "js_available",
    "js_backend",
    "jssandbox",
    "builtin",
    "declarative",
    "scheduler",
    "service",
]
