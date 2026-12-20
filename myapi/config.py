"""Environment / .env configuration for MyAPI."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (no dependency; does not overwrite real env vars)."""
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


@dataclass
class Settings:
    base_dir: Path
    data_dir: Path
    db_path: Path
    static_dir: Path
    templates_dir: Path
    host: str = "0.0.0.0"
    port: int = 3001
    secret_key: str = ""
    admin_username: str = "admin"
    admin_password: str = ""
    cookie_secure: bool = False
    trust_proxy: bool = False
    session_ttl: int = 7 * 24 * 3600
    timezone_offset: int = 8
    default_daily_budget: float = 50.0
    auto_ban_threshold: int = 5
    auto_ban_cooldown: int = 300
    # Soft memory budget shown by /api/health and used by the admin health card.
    # deployment host default is 150 MB (container hard limit 192 MB); see docker-compose.yml.
    memory_budget_mb: float = 150.0
    # Concurrency protection (see myapi/concurrency.py).  Generous defaults for
    # a small team: 64 relay requests in flight globally, 24 per API token, and
    # up to 45 s queued before returning HTTP 429 / concurrency_limited.
    concurrency_enabled: bool = True
    max_concurrent_global: int = 64
    max_concurrent_per_token: int = 24
    concurrency_queue_timeout_sec: float = 45.0
    # SQLite page cache for synchronous admin requests (dashboard/logs/...).
    # Each concurrent admin request opens its own connection; a large cache is
    # fast on the 190 MB imported DB but freed caches may stay resident in the
    # process allocator.  8 MB keeps hot dashboard queries fast while roughly
    # halving the retained high-water mark (measured on the deployment host).
    admin_sqlite_cache_kb: int = 8192
    max_body_bytes: int = 20 * 1024 * 1024
    # Release zip upload limit for the deployment host simple-upgrade feature (MB).  The
    # host worker's own MYAPI_UPGRADE_* settings live on the deployment host host, not here.
    upgrade_max_mb: int = 30
    upstream_connect_timeout: float = 10.0
    upstream_read_timeout: float = 600.0
    # Upstream (relay / MiniMax probe) HTTP client: ignore desktop/env proxies
    # by default (see app.py); opt in via MYAPI_UPSTREAM_TRUST_ENV=1 or route
    # through an explicit proxy with MYAPI_UPSTREAM_PROXY=http://host:port.
    upstream_trust_env: bool = False
    upstream_proxy: str = ""
    debug: bool = False
    scheduler_enabled: bool = True


def load_settings(base_dir: Optional[Path] = None, load_env: bool = True) -> Settings:
    """Build settings from the environment and optional .env file."""
    root = Path(base_dir).resolve() if base_dir else Path(__file__).resolve().parent.parent
    if load_env:
        _load_dotenv(root / ".env")
        _load_dotenv(Path.cwd() / ".env")

    package_dir = Path(__file__).resolve().parent
    data_dir_env = os.environ.get("MYAPI_DATA_DIR", "").strip()
    if data_dir_env:
        data_path = Path(data_dir_env)
        if not data_path.is_absolute():
            data_path = root / data_path
    else:
        data_path = root / "data"
    db_env = os.environ.get("MYAPI_DB_PATH", "").strip()
    if db_env:
        db_path = Path(db_env)
        if not db_path.is_absolute():
            db_path = root / db_path
    else:
        db_path = data_path / "myapi.db"

    return Settings(
        base_dir=root,
        data_dir=data_path,
        db_path=db_path,
        static_dir=package_dir / "static",
        templates_dir=package_dir / "templates",
        host=os.environ.get("MYAPI_HOST", "0.0.0.0").strip() or "0.0.0.0",
        port=_env_int("MYAPI_PORT", 3001),
        secret_key=os.environ.get("MYAPI_SECRET_KEY", "").strip(),
        admin_username=os.environ.get("MYAPI_ADMIN_USERNAME", "admin").strip() or "admin",
        admin_password=os.environ.get("MYAPI_ADMIN_PASSWORD", ""),
        cookie_secure=_env_bool("MYAPI_COOKIE_SECURE", False),
        trust_proxy=_env_bool("MYAPI_TRUST_PROXY", False),
        session_ttl=_env_int("MYAPI_SESSION_TTL", 7 * 24 * 3600),
        timezone_offset=_env_int("MYAPI_TIMEZONE_OFFSET", 8),
        default_daily_budget=_env_float("MYAPI_DEFAULT_DAILY_BUDGET", 50.0),
        auto_ban_threshold=_env_int("MYAPI_AUTO_BAN_THRESHOLD", 5),
        auto_ban_cooldown=_env_int("MYAPI_AUTO_BAN_COOLDOWN", 300),
        memory_budget_mb=max(16.0, _env_float("MYAPI_MEMORY_BUDGET_MB", 150.0)),
        concurrency_enabled=_env_bool("MYAPI_CONCURRENCY_ENABLED", True),
        max_concurrent_global=max(1, _env_int("MYAPI_MAX_CONCURRENT_GLOBAL", 64)),
        max_concurrent_per_token=max(1, _env_int("MYAPI_MAX_CONCURRENT_PER_TOKEN", 24)),
        concurrency_queue_timeout_sec=max(0.0, _env_float("MYAPI_CONCURRENCY_QUEUE_TIMEOUT_SEC", 45.0)),
        admin_sqlite_cache_kb=max(256, _env_int("MYAPI_ADMIN_SQLITE_CACHE_KB", 8192)),
        max_body_bytes=max(1024, _env_int("MYAPI_MAX_BODY_MB", 20) * 1024 * 1024),
        upgrade_max_mb=max(1, min(500, _env_int("MYAPI_UPGRADE_MAX_MB", 30))),
        upstream_connect_timeout=_env_float("MYAPI_UPSTREAM_CONNECT_TIMEOUT", 10.0),
        upstream_read_timeout=_env_float("MYAPI_UPSTREAM_READ_TIMEOUT", 600.0),
        upstream_trust_env=_env_bool("MYAPI_UPSTREAM_TRUST_ENV", False),
        upstream_proxy=os.environ.get("MYAPI_UPSTREAM_PROXY", "").strip(),
        debug=_env_bool("MYAPI_DEBUG", False),
    )
