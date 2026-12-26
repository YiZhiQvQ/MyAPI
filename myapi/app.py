"""FastAPI application assembly for MyAPI."""

from __future__ import annotations

import logging
import os
import sqlite3
import time
from html import escape as html_escape
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.templating import Jinja2Templates

from . import __version__
from . import branding
from .admin.api import api_router
from .auth import bootstrap_admin, get_session_user
from .config import Settings, load_settings
from .concurrency import ConcurrencyConfig, ConcurrencyGate
from .concurrency_middleware import ConcurrencyMiddleware
from .db import Database, get_option, init_database
from .errors import install_error_handlers
from .health import build_health
from .maintenance import MaintenanceManager
from .relay import create_relay_router
from .request_scope import install_request_scope
from .security import SECURITY_HEADERS, apply_security_headers
from .timeutil import now_ts

logger = logging.getLogger("myapi")


class ProductionDemoError(RuntimeError):
    """Production start-up was refused because the data looks like demo data."""


# ---------------------------------------------------------------------------
# Data-isolation guard: MYAPI_ENV=production must never load a demo database
# ---------------------------------------------------------------------------

_DEMO_TRUTHY = ("1", "true", "yes", "on")
_PRODUCTION_ENV_VALUES = ("production", "prod")
_DEVELOPMENT_ENV_VALUES = ("", "development", "dev", "test", "testing")


def myapi_environment() -> str:
    """Return ``"production"`` or ``"development"`` from ``MYAPI_ENV``.

    Unset/``development``/``dev``/``test`` -> development (demo DBs allowed).
    ``production``/``prod`` -> strict guard.  Unknown values fail safe to
    production so a typo cannot silently disable demo protection.
    """
    raw = os.environ.get("MYAPI_ENV", "").strip().lower()
    if raw in _DEVELOPMENT_ENV_VALUES:
        return "development"
    if raw in _PRODUCTION_ENV_VALUES:
        return "production"
    return "production"


def _demo_mode_from_db(db: Any) -> bool:
    try:
        row = db.query_one("SELECT value FROM options WHERE key='system.demo_mode'")
    except Exception:
        return False
    return bool(row is not None and str(row.get("value") or "").strip().lower() in _DEMO_TRUTHY)


def _demo_mode_from_file(db_path: Path) -> bool:
    """Read-only peep at options.system.demo_mode; never creates or modifies the file."""
    if not db_path.is_file():
        return False
    conn = None
    try:
        conn = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5.0)
        row = conn.execute("SELECT value FROM options WHERE key='system.demo_mode'").fetchone()
        return bool(row is not None and str(row[0] or "").strip().lower() in _DEMO_TRUTHY)
    except (sqlite3.Error, OSError, ValueError):
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _demo_guard_message(settings: Settings, db_path: Path, in_demo_dir: bool, demo_mode: bool) -> str:
    reasons = []
    if demo_mode:
        reasons.append("数据库标记为演示库（options.system.demo_mode=1），含演示账号、演示 Key 与演示日志")
    if in_demo_dir:
        reasons.append("数据库位于演示专用目录 demo/ 内")
    reason = "；".join(reasons) or "检测到演示数据"
    base = Path(getattr(settings, "base_dir", None) or Path.cwd())
    try:
        shown = str(db_path.resolve().relative_to(base.resolve()))
    except (ValueError, OSError):
        shown = str(db_path)
    return (
        "【启动被拒绝】MyAPI 正以生产模式（MYAPI_ENV=production）加载演示数据，已停止启动。\n"
        "  当前数据库: %s\n"
        "  拒绝原因  : %s\n"
        "  生产环境绝不能使用演示库（演示凭据、demo- Key、演示日志与演示预算都不得进入生产），\n"
        "  因此这里直接拒绝，不提供跳过本检查的环境变量。\n"
        "\n"
        "  处理步骤：\n"
        "  1. 停止当前进程，不要将演示数据用于生产环境。\n"
        "  2. 准备一个干净的数据目录（默认 data/；Docker 为挂载卷 /data）：全新部署时保持为空，\n"
        "     已有演示库请将其移走归档（保留，不要直接删除）。\n"
        "  3. 用新数据目录重新启动服务：python run.py 或 docker compose up -d。\n"
        "  4. 首次启动会创建管理员账号（见 .env 的 MYAPI_ADMIN_USERNAME / MYAPI_ADMIN_PASSWORD）。\n"
        "  5. 本地开发与试用：使用独立的数据目录与开发模式，不要与生产数据混用。\n"
        "  详见 README.md 与 README.md。"
    ) % (shown, reason)


def production_demo_guard(settings: Settings, db: Any = None) -> None:
    """Refuse production start-up on a demo DB / a DB inside ``<base_dir>/demo``.

    * Development (default / unset / ``development``): no-op — demo works as before.
    * Production (``MYAPI_ENV=production``): an empty/nonexistent DB is allowed
      (bootstrap + import), an imported real DB is allowed; a DB with
      ``system.demo_mode=1`` or any DB under ``<base_dir>/demo`` raises
      :class:`ProductionDemoError`.

    Call with ``db=None`` as a pre-flight before uvicorn starts (run.py), or
    after ``init_database`` in the lifespan (where the options table exists).
    """
    if myapi_environment() != "production":
        return
    base = Path(getattr(settings, "base_dir", None) or Path.cwd()).resolve()
    db_path = Path(settings.db_path).resolve()
    try:
        db_path.relative_to((base / "demo").resolve())
        in_demo_dir = True
    except (ValueError, OSError):
        in_demo_dir = False
    demo_mode = _demo_mode_from_db(db) if db is not None else _demo_mode_from_file(db_path)
    if in_demo_dir or demo_mode:
        raise ProductionDemoError(_demo_guard_message(settings, db_path, in_demo_dir, demo_mode))

class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):  # type: ignore[override]
        response = await call_next(request)
        path = request.url.path
        apply_security_headers(
            response.headers,
            no_store=bool(path.startswith("/api/") or path in ("/", "/login")),
        )
        # Frontend JS/CSS have no content hash in their URLs.  Without an
        # explicit policy Cloudflare (and browsers) cache them for hours with
        # the previous release, so a hotfix can stay invisible after a normal
        # refresh.  Require revalidation; ETag/Last-Modified keep it cheap
        # (304 Not Modified) and a deploy is picked up on the next refresh.
        if path.startswith("/static/") and path.lower().endswith((".js", ".css")):
            response.headers["Cache-Control"] = "no-cache"
        return response


def _ensure_mods(db: Database) -> None:
    try:
        from .mods import service as mods_service

        mods_service.ensure_builtin_mods(db)
        return
    except ImportError:
        pass
    try:
        from .mods import ensure_builtin_mods

        ensure_builtin_mods(db)
    except Exception:
        logger.exception("Failed to seed builtin mods")


def _make_engine_and_scheduler(settings: Settings, db: Database, http_client: httpx.AsyncClient):
    try:
        from .mods import ModEngine, ModScheduler
    except ImportError:
        from .mods.engine import ModEngine
        from .mods.scheduler import ModScheduler
    engine = ModEngine(db, settings, http_client=http_client)
    scheduler = ModScheduler(db, settings, engine)
    return engine, scheduler


def _template_dir_ok(settings: Settings, name: str) -> bool:
    try:
        return (settings.templates_dir / name).is_file()
    except OSError:
        return False


def _static_asset_version(settings: Settings) -> str:
    """Cache-busting token for frontend JS/CSS.

    Cloudflare (and possibly a reverse proxy) caches static JS/CSS by extension
    and ignores the origin's Cache-Control in this deployment, so a normal
    browser refresh after a hotfix could keep running the previous release for
    hours.  Templates therefore reference ``*.js?v=<token>``; the token is the
    newest mtime of any frontend asset and changes automatically on deploy.
    """
    try:
        latest = 0
        static_dir = Path(settings.static_dir)
        for path in static_dir.rglob("*"):
            if path.suffix.lower() in (".js", ".css") and path.is_file():
                latest = max(latest, int(path.stat().st_mtime))
        if latest > 0:
            return str(latest)
    except OSError:
        pass
    return __version__


def create_app(settings: Optional[Settings] = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        started = int(time.time())
        app.state.settings = settings
        app.state.started_at = started
        app.state.db = Database(
            settings.db_path,
            admin_cache_kb=int(getattr(settings, "admin_sqlite_cache_kb", 8192) or 8192),
        )
        app.state.http_client = None
        app.state.mod_engine = None
        app.state.mod_scheduler = None
        app.state.concurrency_gate = ConcurrencyGate(ConcurrencyConfig.from_settings(settings))
        app.state.ready = False

        db: Database = app.state.db
        try:
            # Pass Settings so documented env defaults (timezone, daily budget,
            # auto-ban threshold/cooldown) seed a brand-new database.  Existing
            # option rows are never overwritten.
            init_database(db, settings=settings)
            _ensure_mods(db)
            # Keep the model catalogue in sync with legacy/imported channel and
            # billing configuration (auto-registers names, extends "all" tokens).
            try:
                from .model_registry import ensure_model_catalogue

                ensure_model_catalogue(db)
            except Exception:
                logger.exception("Model catalogue sync failed")
        except Exception:
            logger.exception("Database initialisation failed")
            raise
        # Data-isolation guard: after schema/seed exists (so an empty DB has no
        # demo_mode flag and is allowed), before bootstrap_admin creates anything.
        try:
            production_demo_guard(settings, db)
        except ProductionDemoError as exc:
            logger.error("%s", exc)
            raise
        try:
            boot = bootstrap_admin(db, settings)
        except Exception:
            logger.exception("Administrator bootstrap failed")
            boot = {"created": False, "username": "", "generated_password": None}
        if boot.get("created"):
            if boot.get("generated_password"):
                logger.warning(
                    "Initial administrator created: username=%s password=%s "
                    "(also saved to %s). Change it after first login.",
                    boot["username"], boot["generated_password"], settings.data_dir / "initial_admin.txt",
                )
            else:
                logger.info("Initial administrator created: username=%s", boot["username"])

        timeout = httpx.Timeout(
            connect=float(settings.upstream_connect_timeout),
            read=float(settings.upstream_read_timeout),
            write=60.0,
            pool=10.0,
        )
        # Upstream traffic must NOT inherit the desktop's system/env proxy by
        # default.  On Windows + Python 3.8, ``urllib.request.getproxies()``
        # reports the registry proxy as ``https://127.0.0.1:<port>``; httpx
        # then tries a TLS handshake with the local plain-HTTP proxy and every
        # upstream call fails with ConnectError (channels get auto-banned).
        # Operators behind a mandatory proxy can either opt back into the
        # system/env proxy (MYAPI_UPSTREAM_TRUST_ENV=1) or point
        # MYAPI_UPSTREAM_PROXY at an explicit proxy URL.
        client_kwargs: Dict[str, Any] = {
            "timeout": timeout,
            "limits": httpx.Limits(max_connections=100, max_keepalive_connections=20),
            "follow_redirects": False,
            "trust_env": bool(getattr(settings, "upstream_trust_env", False)),
        }
        upstream_proxy = str(getattr(settings, "upstream_proxy", "") or "").strip()
        if upstream_proxy:
            client_kwargs["proxy"] = upstream_proxy
        client = httpx.AsyncClient(**client_kwargs)
        app.state.http_client = client
        engine, scheduler = _make_engine_and_scheduler(settings, db, client)
        app.state.mod_engine = engine
        app.state.mod_scheduler = scheduler
        scheduler_enabled = bool(getattr(settings, "scheduler_enabled", True))
        # v1.6.0: storage maintenance manager (retention / compaction / vacuum).
        # The background daily auto-run follows the scheduler switch so tests
        # and deployments with the scheduler disabled never clean up on their own.
        app.state.maintenance = MaintenanceManager(
            db,
            settings.data_dir,
            inflight_provider=lambda: int(
                (app.state.concurrency_gate.stats() or {}).get("in_flight") or 0
            )
            if getattr(app.state, "concurrency_gate", None) is not None
            else 0,
        )
        if scheduler_enabled:
            try:
                await scheduler.start()
            except Exception:
                logger.exception("Failed to start mod scheduler")
            try:
                app.state.maintenance.start_auto()
            except Exception:
                logger.exception("Failed to start auto maintenance")
        app.state.ready = True
        logger.info(
            "MyAPI %s started (db=%s, scheduler=%s)", __version__, settings.db_path,
            "on" if scheduler_enabled else "off",
        )
        try:
            yield
        finally:
            app.state.ready = False
            try:
                await scheduler.stop()
            except Exception:
                logger.exception("Error stopping mod scheduler")
            try:
                await app.state.maintenance.stop_auto()
            except Exception:
                logger.exception("Error stopping maintenance task")
            try:
                app.state.maintenance.wait_idle(8.0)
            except Exception:
                pass
            try:
                await client.aclose()
            except Exception:
                logger.exception("Error closing http client")

    app = FastAPI(
        title=branding.DEFAULT_PRODUCT_NAME,
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    install_error_handlers(app)
    app.add_middleware(SecurityHeadersMiddleware)
    # Admission control sits inside RequestScopeMiddleware (so its read-only
    # API-key lookup reuses the request's SQLite connection) and outside the
    # route handlers; it holds a slot for the full streaming response lifetime.
    app.add_middleware(ConcurrencyMiddleware)
    # Outermost middleware: keep one SQLite connection per request thread for
    # the whole request (including streamed bodies) and close it afterwards.
    install_request_scope(app)

    templates: Optional[Jinja2Templates] = None
    if settings.templates_dir.is_dir():
        try:
            templates = Jinja2Templates(directory=str(settings.templates_dir))
        except Exception:
            templates = None
    asset_version = _static_asset_version(settings)

    def _site_name(db: Database) -> str:
        try:
            return branding.normalize_product_name(get_option(db, "site.name"))
        except Exception:
            return branding.DEFAULT_PRODUCT_NAME

    def _render(request: Request, name: str, context: Optional[Dict[str, Any]] = None):
        db = getattr(request.app.state, "db", None)
        site_name = _site_name(db) if db is not None else branding.DEFAULT_PRODUCT_NAME
        ctx = {
            "site_name": site_name,
            "version": __version__,
            "asset_version": asset_version,
            "request": request,
        }
        ctx.update(branding.template_context(site_name))
        if context:
            ctx.update(context)
        if templates is not None and _template_dir_ok(settings, name):
            return templates.TemplateResponse(request, name, ctx)
        safe_name = html_escape(str(ctx.get("product_title") or site_name))
        safe_version = html_escape(str(ctx.get("product_version_label") or ""))
        return HTMLResponse(
            "<!doctype html><meta charset=\"utf-8\"><title>%s</title>"
            "<body style=\"font-family:system-ui;background:#0b0c0f;color:#eee;padding:48px\">"
            "<h1>%s</h1><p>%s · 前端模板尚未就绪，请稍后刷新。</p></body>"
            % (safe_name, safe_name, safe_version),
            status_code=503,
        )

    @app.get("/", include_in_schema=False)
    def home(request: Request):
        user = None
        try:
            user = get_session_user(request)
        except Exception:
            user = None
        if user is None or int(user.get("role") or 0) < 100:
            return RedirectResponse(url="/login", status_code=302)
        return _render(request, "index.html")

    @app.get("/login", include_in_schema=False)
    def login_page(request: Request):
        user = None
        try:
            user = get_session_user(request)
        except Exception:
            user = None
        if user is not None and int(user.get("role") or 0) >= 100:
            return RedirectResponse(url="/", status_code=302)
        return _render(request, "login.html")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return RedirectResponse(url="/static/favicon.svg", status_code=302)

    @app.get("/health")
    def health() -> JSONResponse:
        return JSONResponse(
            {"status": "ok", "service": "myapi", "version": __version__, "time": now_ts()}
        )

    @app.get("/api/health")
    def api_health(request: Request) -> JSONResponse:
        return JSONResponse(build_health(request.app))

    try:
        settings.static_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    if settings.static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")

    app.include_router(api_router)
    app.include_router(create_relay_router(settings))
    return app


app = create_app()
