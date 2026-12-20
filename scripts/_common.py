"""Shared helpers for the MyAPI maintenance scripts.

Kept dependency-free (standard library only) and Python 3.8 compatible so the
scripts can run on the Linux even before/without importing the web app.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent

# Make ``import myapi`` work no matter where the script is launched from, and
# make sibling helpers importable when this module is loaded via importlib.
for _entry in (str(ROOT), str(SCRIPTS_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def default_db_path() -> Path:
    """Resolve the default MyAPI database path (same rules as myapi.config)."""
    try:
        from myapi.config import load_settings

        return Path(load_settings().db_path)
    except Exception:
        pass
    env_db = os.environ.get("MYAPI_DB_PATH", "").strip()
    if env_db:
        path = Path(env_db)
        return path if path.is_absolute() else ROOT / path
    env_dir = os.environ.get("MYAPI_DATA_DIR", "").strip()
    data_dir = Path(env_dir) if env_dir else ROOT / "data"
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    return data_dir / "myapi.db"


def demo_dir() -> Path:
    """Project-root ``demo/`` directory: the ONLY place demo data should live."""
    return ROOT / "demo"


def default_demo_db_path() -> Path:
    """Default demo database: ``<project>/demo/myapi.db`` (never production ``data/``)."""
    return demo_dir() / "myapi.db"


def is_path_within(path: Any, directory: Any) -> bool:
    """True when resolved *path* is inside (or equal to) resolved *directory*."""
    try:
        Path(path).resolve().relative_to(Path(directory).resolve())
        return True
    except (ValueError, OSError):
        return False


def default_backup_dir() -> Path:
    """Where backups live. ``MYAPI_BACKUP_DIR`` overrides the local default.

    Docker sets MYAPI_BACKUP_DIR=/data/backups so backups land on the mounted
    volume instead of the ephemeral container filesystem.
    """
    env_dir = os.environ.get("MYAPI_BACKUP_DIR", "").strip()
    if env_dir:
        path = Path(env_dir)
        return path if path.is_absolute() else ROOT / path
    return ROOT / "backups"


def resolve_path(value: Any, base: Optional[Path] = None) -> Path:
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = (base or Path.cwd()) / path
    return path.resolve()


def display_path(path: Any) -> str:
    """Prefer a path relative to the project root in console output."""
    try:
        resolved = Path(path).resolve()
        return str(resolved.relative_to(ROOT))
    except (ValueError, OSError):
        return str(path)


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------

def connect_ro(path: Any) -> sqlite3.Connection:
    """Open *path* through a read-only SQLite URI; never writes to the file."""
    resolved = Path(path).resolve()
    uri = "file:" + resolved.as_posix()
    # as_uri() percent-encodes spaces, '#', '?' and non-ASCII paths correctly.
    uri = resolved.as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        pass
    return conn


def connect_rw(path: Any) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
    except sqlite3.Error:
        pass
    return conn


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def table_columns(conn: sqlite3.Connection, table: str) -> List[str]:
    if not table_exists(conn, table):
        return []
    rows = conn.execute('PRAGMA table_info("%s")' % table.replace('"', '""')).fetchall()
    return [str(row["name"]) for row in rows]


def table_count(conn: sqlite3.Connection, table: str) -> int:
    if not table_exists(conn, table):
        return 0
    row = conn.execute('SELECT COUNT(*) AS n FROM "%s"' % table.replace('"', '""')).fetchone()
    return int(row["n"] or 0) if row is not None else 0


def db_summary_counts(conn: sqlite3.Connection) -> dict:
    """Small row-count snapshot used by backups and summaries."""
    out = {}
    for table in (
        "users", "tokens", "channels", "subscription_plans", "user_subscriptions",
        "logs", "mods", "mod_runs", "options", "models",
    ):
        if table_exists(conn, table):
            out[table] = table_count(conn, table)
    return out


# ---------------------------------------------------------------------------
# Online backup
# ---------------------------------------------------------------------------

def unique_backup_path(directory: Path, prefix: str, now: Optional[datetime] = None) -> Path:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / ("%s-%s.db" % (prefix, stamp))
    counter = 1
    while candidate.exists():
        candidate = directory / ("%s-%s-%d.db" % (prefix, stamp, counter))
        counter += 1
    return candidate


def backup_sqlite(
    db_path: Any,
    backup_dir: Any,
    prefix: str = "myapi",
    now: Optional[datetime] = None,
    verify: bool = True,
    extra_validator: Optional[Callable[[sqlite3.Connection], None]] = None,
) -> Path:
    """Create a consistent online SQLite backup via ``Connection.backup``.

    Returns the backup path. Never deletes anything; callers decide retention.
    """
    src_path = Path(db_path).resolve()
    if not src_path.is_file():
        raise FileNotFoundError("数据库不存在：%s" % src_path)
    dest_dir = Path(backup_dir).resolve()
    dest_path = unique_backup_path(dest_dir, prefix, now=now)

    src = sqlite3.connect(str(src_path), timeout=30.0)
    try:
        src.execute("PRAGMA busy_timeout = 10000")
        dst = sqlite3.connect(str(dest_path), timeout=30.0)
        try:
            src.backup(dst)
            if verify:
                row = dst.execute("PRAGMA integrity_check").fetchone()
                result = str(row[0]) if row is not None else "unknown"
                if result.lower() != "ok":
                    raise RuntimeError("备份完整性检查失败：%s" % result)
            if extra_validator is not None:
                extra_validator(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()
    return dest_path


def human_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return ("%d %s" % (int(value), unit)) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= 1024.0
    return "%d B" % size


def money(quota: int, quota_per_unit: int = 1_000_000) -> str:
    try:
        yuan = float(quota) / float(quota_per_unit or 1_000_000)
    except (TypeError, ValueError, ZeroDivisionError):
        yuan = 0.0
    return "¥%.2f" % yuan


def local_now(offset_hours: int = 8) -> datetime:
    return datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=offset_hours)))


def fmt_ts(ts: Optional[int], offset_hours: int = 8, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    if not ts:
        return "-"
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(
            timezone(timedelta(hours=offset_hours))
        ).strftime(fmt)
    except (TypeError, ValueError, OSError, OverflowError):
        return str(ts)


def configure_stdio() -> None:
    """Best-effort UTF-8 console output (Chinese text on Windows/PowerShell)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            encoding = str(getattr(stream, "encoding", "") or "").lower().replace("-", "")
            if encoding != "utf8" and hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


__all__ = [
    "ROOT", "SCRIPTS_DIR", "default_db_path", "demo_dir", "default_demo_db_path",
    "is_path_within", "default_backup_dir", "resolve_path",
    "display_path", "connect_ro", "connect_rw", "table_exists", "table_columns",
    "table_count", "db_summary_counts", "unique_backup_path", "backup_sqlite",
    "human_bytes", "money", "local_now", "fmt_ts", "configure_stdio",
]
