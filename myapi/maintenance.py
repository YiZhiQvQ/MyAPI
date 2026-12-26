"""Database storage maintenance (v1.6.0).

The gateway's SQLite file grows only because usage logs accumulate (every
relay call adds one ``logs`` row plus its index entries).  This module keeps
that growth bounded and lets administrators reclaim space safely:

* **Retention** – delete usage logs older than ``logs_retention_days``
  (default 90 days; 0 = keep forever), old ``mod_runs`` / ``audit_logs``.
* **Payload compaction** – imported logs can carry a large legacy ``other``
  JSON blob that nothing in the application reads.  Rows older than
  ``logs_trim_days`` have ``other`` reset to ``{}`` (the last few days keep the
  original payload for debugging).
* **Space reclamation** – the first run converts the database to
  ``auto_vacuum=INCREMENTAL`` (one ``VACUUM``); after every later cleanup a
  WAL checkpoint + ``PRAGMA incremental_vacuum`` releases freed pages without a
  full rewrite.  ``wal_checkpoint(TRUNCATE)`` keeps the ``-wal`` file bounded.
* **Runtime state** – a single background job at a time; progress and the last
  result/history are persisted in ``options`` so the admin page can show them
  after a restart.  The manager also exposes a small relay gate: while a job
  runs, new ``/v1`` requests wait briefly for it to finish instead of racing
  the VACUUM write lock.
* **Backups** – ``<data>/backups/pre-upgrade-*.db`` files (one full DB copy per
  upgrade) are listed so their footprint is visible; rotation itself is done
  by the host upgrade worker.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .db import Database, get_json_option, get_quota_per_unit, get_timezone_offset, get_option, set_json_option
from .timeutil import now_ts, ts_to_local_datetime

logger = logging.getLogger("myapi.maintenance")

SETTINGS_KEY = "maintenance.settings"
LAST_RUN_KEY = "maintenance.last_run"
HISTORY_KEY = "maintenance.history"

HISTORY_LIMIT = 10
MOD_RUNS_HARD_CAP = 2000  # matches myapi.mods.engine.MAX_MOD_RUNS
BATCH_SIZE = 2000
LOG_OTHER_KEEP_BYTES = 64  # "other" <= this is already negligible and left as-is
LOG_TRIM_MIN_DAYS_NONZERO = 1
LOG_RETENTION_MIN_NONZERO = 35  # keep >= 1 monthly budget window + margin

DEFAULT_SETTINGS: Dict[str, Any] = {
    # 0 = keep forever.  Default keeps ~3 months (covers 1m budgets and the
    # dashboard's 92-day custom range with a little margin).
    "logs_retention_days": 90,
    # Older rows lose the (write-only) logs.other payload; 0 = never trim.
    "logs_trim_days": 7,
    "mod_runs_retention_days": 7,
    "audit_logs_retention_days": 365,
    "auto_enabled": True,
    "auto_hour": 4,
    "vacuum_enabled": True,
}

CHOICES: Dict[str, List[int]] = {
    "logs_retention_days": [0, 60, 90, 180, 365, 730],
    "logs_trim_days": [0, 1, 3, 7, 14, 30],
    "mod_runs_retention_days": [0, 3, 7, 30, 90],
    "audit_logs_retention_days": [0, 90, 180, 365, 730],
}

INT_RANGES: Dict[str, Tuple[int, int]] = {
    "logs_retention_days": (0, 3650),
    "logs_trim_days": (0, 365),
    "mod_runs_retention_days": (0, 365),
    "audit_logs_retention_days": (0, 3650),
    "auto_hour": (0, 23),
}

LABELS = {
    "logs_retention_days": "日志保留天数",
    "logs_trim_days": "日志附加字段压缩天数",
    "mod_runs_retention_days": "规则运行记录保留天数",
    "audit_logs_retention_days": "审计日志保留天数",
    "auto_enabled": "自动维护",
    "auto_hour": "自动维护时段",
    "vacuum_enabled": "清理后整理空间",
}

TABLE_NAMES = (
    "logs", "users", "tokens", "channels", "models", "user_subscriptions",
    "subscription_plans", "budget_rules", "quota_reservations", "audit_logs",
    "mods", "mod_runs", "deleted_entities", "options",
)


class MaintenanceError(Exception):
    """Validation / state error with a stable code for the admin routes."""

    def __init__(self, message: str, code: str = "maintenance_error", status: int = 400) -> None:
        super().__init__(message)
        self.message = str(message)
        self.code = str(code or "maintenance_error")
        self.status = int(status or 400)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _coerce_int(value: Any, key: str) -> int:
    label = LABELS.get(key, key)
    if isinstance(value, bool) or not isinstance(value, int):
        # Accept integral floats (JSON numbers like 90.0) but not 90.5 / strings.
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        else:
            raise MaintenanceError("%s必须为整数" % label, "invalid_maintenance_setting")
    lo, hi = INT_RANGES[key]
    if value < lo or value > hi:
        raise MaintenanceError("%s需在 %d–%d 之间" % (label, lo, hi), "invalid_maintenance_setting")
    if key == "logs_retention_days" and 0 < value < LOG_RETENTION_MIN_NONZERO:
        raise MaintenanceError(
            "日志保留天数需为 0（永久）或不少于 %d 天（避免影响 1 个月预算与月度统计）" % LOG_RETENTION_MIN_NONZERO,
            "invalid_maintenance_setting",
        )
    return int(value)


def normalize_settings(raw: Any, base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Merge a (possibly partial) settings payload over ``base`` and validate."""
    merged: Dict[str, Any] = dict(DEFAULT_SETTINGS if base is None else base)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise MaintenanceError("维护设置必须为对象", "invalid_maintenance_setting")
    unknown = [k for k in raw.keys() if k not in DEFAULT_SETTINGS]
    if unknown:
        raise MaintenanceError("不支持的维护设置项：%s" % ", ".join(str(k) for k in unknown[:5]), "invalid_maintenance_setting")
    for key, value in raw.items():
        if key in ("auto_enabled", "vacuum_enabled"):
            if isinstance(value, bool):
                merged[key] = value
            elif isinstance(value, int) and value in (0, 1):
                merged[key] = bool(value)
            else:
                raise MaintenanceError("%s必须为布尔值" % LABELS[key], "invalid_maintenance_setting")
        else:
            merged[key] = _coerce_int(value, key)
    return merged


def get_settings(db: Database) -> Dict[str, Any]:
    raw = get_json_option(db, SETTINGS_KEY, None)
    base = dict(DEFAULT_SETTINGS)
    if isinstance(raw, dict):
        for key in DEFAULT_SETTINGS:
            if key not in raw:
                continue
            try:
                base[key] = normalize_settings({key: raw[key]}, base)[key]
            except MaintenanceError:
                # Corrupt/out-of-range stored value falls back to the default.
                base[key] = DEFAULT_SETTINGS[key]
    return base


def save_settings(db: Database, payload: Any) -> Dict[str, Any]:
    current = get_settings(db)
    new = normalize_settings(payload, current)
    set_json_option(db, SETTINGS_KEY, new)
    return new


def public_settings() -> Dict[str, Any]:
    return {
        "defaults": dict(DEFAULT_SETTINGS),
        "choices": {k: list(v) for k, v in CHOICES.items()},
        "auto_hour_choices": list(range(24)),
        "log_retention_min_nonzero": LOG_RETENTION_MIN_NONZERO,
        "trim_keep_bytes": LOG_OTHER_KEEP_BYTES,
    }


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _file_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except OSError:
        return 0


def _mb(num: Any) -> float:
    try:
        return round(float(num) / (1024.0 * 1024.0), 2)
    except (TypeError, ValueError):
        return 0.0


def _db_file_info(db_path: Path) -> Dict[str, Any]:
    main = _file_size(Path(db_path))
    wal = _file_size(Path(str(db_path) + "-wal"))
    shm = _file_size(Path(str(db_path) + "-shm"))
    return {"file_bytes": main, "wal_bytes": wal, "shm_bytes": shm, "total_bytes": main + wal + shm}


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _local_date(ts: int, tz: int):
    return ts_to_local_datetime(int(ts), int(tz)).date()


def next_auto_at(settings: Dict[str, Any], now: int, tz: int) -> int:
    """Next local date/time at or after ``now`` matching ``auto_hour`` (0 when off)."""
    if not settings.get("auto_enabled"):
        return 0
    local = ts_to_local_datetime(int(now), int(tz))
    target = local.replace(hour=_int_or_zero(settings.get("auto_hour")), minute=0, second=0, microsecond=0)
    if target <= local:
        target = target + timedelta(days=1)
    return int(target.timestamp())


def auto_due(settings: Dict[str, Any], last_run: Optional[Dict[str, Any]], now: int, tz: int) -> bool:
    """True when the daily auto-maintenance should start now (at most once per day)."""
    if not settings.get("auto_enabled"):
        return False
    local = ts_to_local_datetime(int(now), int(tz))
    if local.hour != _int_or_zero(settings.get("auto_hour")):
        return False
    last = last_run if isinstance(last_run, dict) else {}
    if last.get("trigger") == "auto":
        finished = _int_or_zero(last.get("finished_at") or last.get("started_at"))
        if finished and _local_date(finished, tz) == local.date():
            return False
    return True


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

def _pragma(conn: sqlite3.Connection, name: str, default: Any = None) -> Any:
    try:
        row = conn.execute("PRAGMA " + name).fetchone()
        if row is None:
            return default
        return row[0]
    except sqlite3.Error:
        return default


def _table_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    out: Dict[str, int] = {}
    try:
        existing = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    except sqlite3.Error:
        existing = set()
    for name in TABLE_NAMES:
        if name not in existing:
            continue
        try:
            out[name] = int(conn.execute("SELECT COUNT(*) FROM " + name).fetchone()[0])
        except sqlite3.Error:
            pass
    return out


def _backup_list(data_dir: Path, now: int) -> Dict[str, Any]:
    """List the host upgrade worker's pre-upgrade DB copies (mounted under data/backups)."""
    backups_dir = Path(data_dir) / "backups"
    protected: set = set()
    try:
        last = json.loads((Path(data_dir) / "upgrades" / "last-success.json").read_text(encoding="utf-8"))
        dbp = str((last.get("backup") or {}).get("db") or "")
        if dbp:
            protected.add(os.path.basename(dbp))
    except Exception:
        pass
    items: List[Dict[str, Any]] = []
    try:
        for entry in sorted(backups_dir.glob("pre-upgrade-*.db"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                st = entry.stat()
            except OSError:
                continue
            if not entry.is_file():
                continue
            items.append({
                "name": entry.name,
                "size_bytes": int(st.st_size),
                "size_mb": _mb(st.st_size),
                "modified_at": int(st.st_mtime),
                "protected": entry.name in protected,
                "age_days": max(0, int((now - int(st.st_mtime)) // 86400)),
            })
    except OSError:
        items = []
    total = sum(int(i["size_bytes"]) for i in items)
    return {
        "items": items,
        "count": len(items),
        "total_bytes": total,
        "total_mb": _mb(total),
        "protected_count": sum(1 for i in items if i["protected"]),
        "protected_mb": _mb(sum(int(i["size_bytes"]) for i in items if i["protected"])),
        # The host upgrade worker (v1.6.0+) keeps the newest 2 pre-upgrade DB /
        # app backups; the last-success backup is always retained.
        "auto_keep": 2,
    }


def collect_overview(
    db: Database,
    data_dir: Path,
    *,
    manager: Any = None,
    now: Optional[int] = None,
    stats: bool = True,
) -> Dict[str, Any]:
    """Everything the 数据维护 page needs (``stats=False`` skips the heavy scans)."""
    current = int(now) if now is not None else now_ts()
    tz = int(get_timezone_offset(db))
    settings = get_settings(db)
    last_run = get_json_option(db, LAST_RUN_KEY, None)
    history = get_json_option(db, HISTORY_KEY, [])
    if not isinstance(history, list):
        history = []

    overview: Dict[str, Any] = {
        "ok": True,
        "now": current,
        "timezone_offset": tz,
        "settings": settings,
        "limits": public_settings(),
        "last_run": last_run if isinstance(last_run, dict) else None,
        "history": history[:HISTORY_LIMIT],
        "next_auto_at": next_auto_at(settings, current, tz),
    }
    if manager is not None:
        st = manager.status()
        overview.update({
            "running": bool(st.get("running")),
            "phase": st.get("phase") or "",
            "progress": int(st.get("progress") or 0),
            "started_at": int(st.get("started_at") or 0),
            "trigger": st.get("trigger") or "",
            "relay_paused": bool(st.get("relay_paused")),
            "auto_task_running": bool(st.get("auto_task_running")),
            "relay_wait_timeout_sec": float(st.get("relay_wait_timeout") or 0),
        })
    else:
        overview.update({"running": False, "phase": "", "progress": 0, "started_at": 0, "trigger": "", "relay_paused": False, "auto_task_running": False})

    if not stats:
        return overview

    # ---- database file / pragmas ------------------------------------------
    files = _db_file_info(db.path)
    conn = sqlite3.connect(str(db.path), timeout=10.0)
    try:
        page_size = int(_pragma(conn, "page_size", 4096) or 4096)
        page_count = int(_pragma(conn, "page_count", 0) or 0)
        freelist = int(_pragma(conn, "freelist_count", 0) or 0)
        journal_mode = str(_pragma(conn, "journal_mode", "") or "")
        auto_vacuum = int(_pragma(conn, "auto_vacuum", 0) or 0)
        tables = _table_counts(conn)
    finally:
        conn.close()
    overview["database"] = {
        "file_bytes": files["file_bytes"], "file_mb": _mb(files["file_bytes"]),
        "wal_bytes": files["wal_bytes"], "wal_mb": _mb(files["wal_bytes"]),
        "shm_bytes": files["shm_bytes"], "total_bytes": files["total_bytes"], "total_mb": _mb(files["total_bytes"]),
        "page_size": page_size, "page_count": page_count, "freelist_count": freelist,
        "reclaimable_bytes": freelist * page_size, "reclaimable_mb": _mb(freelist * page_size),
        "journal_mode": journal_mode, "auto_vacuum": auto_vacuum,
    }
    overview["tables"] = [{"name": k, "rows": v} for k, v in tables.items()]

    # ---- logs: age + payload footprint + cleanup candidates -----------------
    # One pass over the table computes every log statistic (payload bytes,
    # trim candidates, expired rows).  `other` is an overflow-column payload,
    # so each extra scan costs seconds on a deployment host-sized DB.
    retention = int(settings.get("logs_retention_days") or 0)
    trim_days = int(settings.get("logs_trim_days") or 0)
    retention_cutoff = current - retention * 86400 if retention > 0 else 0
    trim_cutoff = current - trim_days * 86400 if trim_days > 0 else 0
    rc = retention_cutoff or 0
    tc = trim_cutoff or 0
    conn = sqlite3.connect(str(db.path), timeout=20.0)
    try:
        row = conn.execute(
            "SELECT COUNT(*), COALESCE(MIN(created_at),0), COALESCE(MAX(created_at),0), "
            "COALESCE(SUM(LENGTH(CAST(other AS BLOB))),0), COALESCE(MAX(LENGTH(CAST(other AS BLOB))),0), "
            "COALESCE(SUM(CASE WHEN LENGTH(other) > ? THEN 1 ELSE 0 END),0), "
            "COALESCE(SUM(CASE WHEN LENGTH(other) > 512 THEN 1 ELSE 0 END),0), "
            "COALESCE(SUM(LENGTH(CAST(error_message AS BLOB))),0), COALESCE(SUM(LENGTH(CAST(request_id AS BLOB))),0), "
            "COALESCE(SUM(CASE WHEN created_at < ? THEN 1 ELSE 0 END),0), "
            "COALESCE(SUM(CASE WHEN created_at < ? THEN LENGTH(other) + LENGTH(error_message) + LENGTH(request_id) "
            "+ LENGTH(upstream_model) + LENGTH(model_name) ELSE 0 END),0), "
            # Trim candidates only count rows that survive the retention delete
            # (rows already older than the retention cutoff are deleted, not
            # trimmed), so the page estimate matches what the run will do.
            "COALESCE(SUM(CASE WHEN created_at < ? AND LENGTH(other) > ? AND (? = 0 OR created_at >= ?) THEN 1 ELSE 0 END),0), "
            "COALESCE(SUM(CASE WHEN created_at < ? AND LENGTH(other) > ? AND (? = 0 OR created_at >= ?) THEN LENGTH(other) ELSE 0 END),0) "
            "FROM logs",
            (LOG_OTHER_KEEP_BYTES, rc, rc, tc, LOG_OTHER_KEEP_BYTES, rc, rc, tc, LOG_OTHER_KEEP_BYTES, rc, rc),
        ).fetchone()
        trim_rows = int(row[11] or 0)
        trim_bytes_raw = int(row[12] or 0)
        trim_saved = max(0, trim_bytes_raw - trim_rows * len("{}"))
        logs_info = {
            "rows": int(row[0] or 0), "oldest_at": int(row[1] or 0), "newest_at": int(row[2] or 0),
            "other_bytes": int(row[3] or 0), "other_mb": _mb(row[3] or 0), "other_max_bytes": int(row[4] or 0),
            "other_nonempty_rows": int(row[5] or 0), "other_large_rows": int(row[6] or 0),
            "error_message_bytes": int(row[7] or 0), "error_message_mb": _mb(row[7] or 0),
            "request_id_bytes": int(row[8] or 0),
            "retention_days": retention, "retention_cutoff": retention_cutoff,
            "expired_rows": int(row[9] or 0), "expired_bytes_estimate": int(row[10] or 0),
            "expired_mb_estimate": _mb(row[10] or 0),
            "trim_days": trim_days, "trim_cutoff": trim_cutoff,
            "trim_candidate_rows": trim_rows,
            "trim_candidate_bytes": trim_saved,
            "trim_candidate_mb": _mb(trim_saved),
        }
    finally:
        conn.close()
    overview["logs"] = logs_info

    # ---- mod_runs / audit_logs / reservations -------------------------------
    conn = sqlite3.connect(str(db.path), timeout=10.0)
    try:
        def _age(table: str, days_key: str, time_col: str = "created_at") -> Dict[str, Any]:
            days = int(settings.get(days_key) or 0)
            cutoff = current - days * 86400 if days > 0 else 0
            base = conn.execute(
                "SELECT COUNT(*), COALESCE(MIN(%s),0), COALESCE(MAX(%s),0) FROM %s" % (time_col, time_col, table)
            ).fetchone()
            expired = 0
            if cutoff:
                expired = int(conn.execute("SELECT COUNT(*) FROM %s WHERE %s < ?" % (table, time_col), (cutoff,)).fetchone()[0] or 0)
            return {"rows": int(base[0] or 0), "oldest_at": int(base[1] or 0), "newest_at": int(base[2] or 0),
                    "retention_days": days, "cutoff": cutoff, "expired_rows": expired}

        overview["mod_runs"] = _age("mod_runs", "mod_runs_retention_days")
        overview["audit_logs"] = _age("audit_logs", "audit_logs_retention_days")
        qr = conn.execute("SELECT COUNT(*), COALESCE(SUM(CASE WHEN expires_at <= ? THEN 1 ELSE 0 END),0) FROM quota_reservations", (current,)).fetchone()
        overview["quota_reservations"] = {"rows": int(qr[0] or 0), "expired_rows": int(qr[1] or 0)}
    except sqlite3.Error:
        overview.setdefault("mod_runs", {"rows": 0, "expired_rows": 0})
        overview.setdefault("audit_logs", {"rows": 0, "expired_rows": 0})
    finally:
        conn.close()

    overview["backups"] = _backup_list(Path(data_dir), current)
    return overview


# ---------------------------------------------------------------------------
# The maintenance job itself
# ---------------------------------------------------------------------------

def _delete_batches(
    conn: sqlite3.Connection,
    *,
    table: str,
    time_col: str,
    cutoff: int,
    batch: int = BATCH_SIZE,
    progress: Optional[Callable[[int], None]] = None,
    max_batches: int = 100000,
) -> int:
    """Delete rows older than ``cutoff`` in short autocommit transactions."""
    total = 0
    for _ in range(max_batches):
        rows = conn.execute(
            # Order by the indexed time column (not by id): on a large table
            # ``ORDER BY id`` with a created_at filter makes SQLite scan the
            # whole table for every batch (and read every overflow page);
            # ordering by created_at uses the time index and keeps each batch a
            # short index range scan.
            "SELECT id FROM %s WHERE %s < ? ORDER BY %s, id LIMIT %d" % (table, time_col, time_col, int(batch)),
            (cutoff,),
        ).fetchall()
        ids = [int(r[0]) for r in rows]
        if not ids:
            break
        marks = ",".join("?" for _ in ids)
        conn.execute("DELETE FROM %s WHERE id IN (%s)" % (table, marks), ids)
        total += len(ids)
        if progress is not None:
            progress(total)
        if len(ids) < batch:
            break
    return total


def _trim_log_payloads(
    conn: sqlite3.Connection,
    *,
    cutoff: int,
    batch: int = BATCH_SIZE,
    progress: Optional[Callable[[int, int], None]] = None,
) -> Tuple[int, int]:
    """Reset oversized ``logs.other`` on rows older than ``cutoff``; returns (rows, bytes)."""
    rows_done = 0
    bytes_done = 0
    last_id = 0
    for _ in range(100000):
        found = conn.execute(
            "SELECT id, LENGTH(CAST(other AS BLOB)) FROM logs WHERE id > ? AND created_at < ? AND LENGTH(other) > ? "
            "ORDER BY id LIMIT %d" % int(batch),
            (last_id, cutoff, LOG_OTHER_KEEP_BYTES),
        ).fetchall()
        if not found:
            break
        ids = [int(r[0]) for r in found]
        last_id = ids[-1]
        old_bytes = sum(int(r[1] or 0) for r in found)
        marks = ",".join("?" for _ in ids)
        conn.execute("UPDATE logs SET other='{}' WHERE id IN (%s)" % marks, ids)
        freed = max(0, old_bytes - len(ids) * len("{}"))
        rows_done += len(ids)
        bytes_done += freed
        if progress is not None:
            progress(rows_done, bytes_done)
        if len(ids) < batch:
            break
    return rows_done, bytes_done


def _integrity_ok(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute("PRAGMA quick_check").fetchone()
        return bool(row) and str(row[0]).strip().lower() == "ok"
    except sqlite3.Error:
        return False


def run_maintenance(
    db: Database,
    data_dir: Path,
    *,
    vacuum: bool = True,
    trigger: str = "manual",
    run_id: Optional[str] = None,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
    progress: Optional[Callable[[str, int], None]] = None,
    allow_vacuum: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Run one maintenance pass synchronously and return the result record.

    ``allow_vacuum`` is consulted right before a full ``VACUUM``; returning False
    (e.g. relay traffic is still in flight) skips the exclusive step and only
    does the incremental cleanup/compaction.
    """
    current = int(now) if now is not None else now_ts()
    tz = int(tz_offset) if tz_offset is not None else int(get_timezone_offset(db))
    settings = get_settings(db)
    started_at = current
    run_id = str(run_id or ("mnt_" + uuid.uuid4().hex[:16]))
    start_mono = time.monotonic()
    before_files = _db_file_info(db.path)
    result: Dict[str, Any] = {
        "run_id": run_id, "trigger": str(trigger or "manual"), "status": "ok",
        "started_at": int(started_at), "finished_at": 0, "duration_ms": 0,
        "deleted_logs": 0, "trimmed_logs": 0, "trimmed_bytes": 0,
        "deleted_mod_runs": 0, "deleted_audit_logs": 0, "deleted_reservations": 0,
        "vacuumed": False, "vacuum_skipped": "", "auto_vacuum": 0,
        "before": {"file_bytes": before_files["file_bytes"], "file_mb": _mb(before_files["file_bytes"]),
                   "wal_bytes": before_files["wal_bytes"], "wal_mb": _mb(before_files["wal_bytes"]),
                   "freelist_count": 0, "reclaimable_bytes": 0},
        "after": {}, "freed_bytes": 0, "freed_mb": 0.0, "message": "",
    }

    def report(phase: str, pct: int) -> None:
        if progress is not None:
            try:
                progress(phase, int(max(0, min(100, pct))))
            except Exception:
                pass

    conn: Optional[sqlite3.Connection] = None
    try:
        report("prepare", 2)
        conn = sqlite3.connect(str(db.path), timeout=90.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=90000")
        conn.execute("PRAGMA foreign_keys=ON")
        page_size = int(_pragma(conn, "page_size", 4096) or 4096)
        result["auto_vacuum"] = int(_pragma(conn, "auto_vacuum", 0) or 0)
        free_before = int(_pragma(conn, "freelist_count", 0) or 0)
        result["before"]["freelist_count"] = free_before
        result["before"]["reclaimable_bytes"] = free_before * page_size
        result["before"]["page_count"] = int(_pragma(conn, "page_count", 0) or 0)

        retention = int(settings.get("logs_retention_days") or 0)
        trim_days = int(settings.get("logs_trim_days") or 0)
        mod_days = int(settings.get("mod_runs_retention_days") or 0)
        audit_days = int(settings.get("audit_logs_retention_days") or 0)
        retention_cutoff = current - retention * 86400 if retention > 0 else 0
        trim_cutoff = current - trim_days * 86400 if trim_days > 0 else 0

        # Count work first so progress is meaningful.
        total_logs = 0
        if retention_cutoff:
            total_logs = int(conn.execute("SELECT COUNT(*) FROM logs WHERE created_at < ?", (retention_cutoff,)).fetchone()[0] or 0)
        total_trim = 0
        if trim_cutoff:
            total_trim = int(conn.execute(
                "SELECT COUNT(*) FROM logs WHERE created_at < ? AND LENGTH(other) > ?", (trim_cutoff, LOG_OTHER_KEEP_BYTES)
            ).fetchone()[0] or 0)
        total_mods = 0
        if mod_days > 0:
            total_mods = int(conn.execute("SELECT COUNT(*) FROM mod_runs WHERE created_at < ?", (current - mod_days * 86400,)).fetchone()[0] or 0)
        total_audit = 0
        if audit_days > 0:
            total_audit = int(conn.execute("SELECT COUNT(*) FROM audit_logs WHERE created_at < ?", (current - audit_days * 86400,)).fetchone()[0] or 0)

        # ---- 1. retention: logs (batched, short transactions) ---------------
        if retention_cutoff and total_logs:
            report("logs_retention", 5)

            def _p_logs(done: int) -> None:
                report("logs_retention", 5 + int(35 * done / max(1, total_logs)))

            result["deleted_logs"] = _delete_batches(
                conn, table="logs", time_col="created_at", cutoff=retention_cutoff, progress=_p_logs
            )
        else:
            report("logs_retention", 40)

        # ---- 2. payload compaction: logs.other (batched by id cursor) -------
        if trim_cutoff and total_trim:
            report("logs_trim", 42)

            def _p_trim(done: int, nbytes: int) -> None:
                report("logs_trim", 42 + int(28 * done / max(1, total_trim)))

            result["trimmed_logs"], result["trimmed_bytes"] = _trim_log_payloads(conn, cutoff=trim_cutoff, progress=_p_trim)
        else:
            report("logs_trim", 70)

        # ---- 3. mod_runs / audit_logs / expired reservations ----------------
        report("aux_tables", 74)
        try:
            if mod_days > 0:
                result["deleted_mod_runs"] = int(conn.execute("DELETE FROM mod_runs WHERE created_at < ?", (current - mod_days * 86400,)).rowcount or 0)
        except sqlite3.Error:
            logger.exception("maintenance: mod_runs prune failed")
        try:
            if audit_days > 0:
                result["deleted_audit_logs"] = int(conn.execute("DELETE FROM audit_logs WHERE created_at < ?", (current - audit_days * 86400,)).rowcount or 0)
        except sqlite3.Error:
            logger.exception("maintenance: audit_logs prune failed")
        try:
            result["deleted_reservations"] = int(conn.execute("DELETE FROM quota_reservations WHERE expires_at <= ?", (current,)).rowcount or 0)
        except sqlite3.Error:
            pass

        # ---- 4. space reclamation -------------------------------------------
        report("checkpoint", 80)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass

        auto_vac = int(_pragma(conn, "auto_vacuum", 0) or 0)
        free_now = int(_pragma(conn, "freelist_count", 0) or 0)
        # On an already-incremental DB only whole free pages can be released
        # (``freelist_count > 0``).  Shrinking ``other`` in place frees space
        # inside existing pages (reused by later inserts) but does not create
        # free pages, so a trim-only run must not claim to have compacted.
        has_work = free_now > 0 or (
            auto_vac != 2 and (result["deleted_logs"] > 0 or result["trimmed_logs"] > 0)
        )
        if not vacuum:
            result["vacuum_skipped"] = "disabled"
        elif not has_work:
            result["vacuum_skipped"] = "nothing_to_reclaim"
        elif allow_vacuum is not None and not allow_vacuum():
            result["vacuum_skipped"] = "busy"
        elif auto_vac != 2:
            # First run on an existing DB: convert to incremental auto-vacuum and
            # compact once.  Later runs use the cheap incremental path below.
            report("vacuum", 84)
            try:
                conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                conn.execute("VACUUM")
                result["vacuumed"] = True
                result["converted_auto_vacuum"] = True
            except sqlite3.OperationalError as exc:
                result["vacuum_skipped"] = "busy" if "locked" in str(exc).lower() else "error"
                result["vacuum_error"] = str(exc)[:200]
        else:
            report("incremental_vacuum", 86)
            try:
                # Each result row corresponds to one released page: the pragma
                # only advances while the statement is stepped, so a bare
                # execute() would free a single page.  Drain all rows.
                conn.execute("PRAGMA incremental_vacuum").fetchall()
                free_after_incr = int(_pragma(conn, "freelist_count", 0) or 0)
                if free_after_incr < free_now:
                    result["vacuumed"] = True
                else:
                    result["vacuum_skipped"] = "nothing_to_reclaim"
            except sqlite3.OperationalError as exc:
                result["vacuum_skipped"] = "busy" if "locked" in str(exc).lower() else "error"
                result["vacuum_error"] = str(exc)[:200]
        report("checkpoint", 95)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        result["auto_vacuum"] = int(_pragma(conn, "auto_vacuum", 0) or 0)
        result["integrity_ok"] = bool(_integrity_ok(conn))
        after_free = int(_pragma(conn, "freelist_count", 0) or 0)
        result["after"] = {"page_count": int(_pragma(conn, "page_count", 0) or 0), "freelist_count": after_free}
    except Exception as exc:  # pragma: no cover - recorded for the admin page
        logger.exception("maintenance run failed")
        result["status"] = "error"
        result["message"] = "维护执行失败：%s" % str(exc)[:200]
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    files_after = _db_file_info(db.path)
    result["after"].update({
        "file_bytes": files_after["file_bytes"], "file_mb": _mb(files_after["file_bytes"]),
        "wal_bytes": files_after["wal_bytes"], "wal_mb": _mb(files_after["wal_bytes"]),
        "total_bytes": files_after["total_bytes"], "total_mb": _mb(files_after["total_bytes"]),
    })
    result["finished_at"] = int(now_ts())
    result["duration_ms"] = int((time.monotonic() - start_mono) * 1000)
    result["freed_bytes"] = int(before_files["file_bytes"] + before_files["wal_bytes"]) - int(files_after["file_bytes"] + files_after["wal_bytes"])
    result["freed_mb"] = _mb(result["freed_bytes"])
    if result["status"] == "ok":
        result["message"] = _summary_message(result)
    return result


def _summary_message(result: Dict[str, Any]) -> str:
    parts: List[str] = []
    if result.get("deleted_logs"):
        parts.append("清理日志 %d 条" % result["deleted_logs"])
    if result.get("trimmed_logs"):
        parts.append("压缩日志附加字段 %d 条（约 %.1f MB）" % (result["trimmed_logs"], _mb(result.get("trimmed_bytes"))))
    if result.get("deleted_mod_runs"):
        parts.append("清理规则运行记录 %d 条" % result["deleted_mod_runs"])
    if result.get("deleted_audit_logs"):
        parts.append("清理审计日志 %d 条" % result["deleted_audit_logs"])
    if result.get("deleted_reservations"):
        parts.append("清理过期预占 %d 条" % result["deleted_reservations"])
    if result.get("vacuumed"):
        parts.append("已整理数据库空间")
    elif result.get("vacuum_skipped") == "busy":
        parts.append("有请求进行中，本次未整理空间")
    elif result.get("vacuum_skipped") == "disabled":
        parts.append("已跳过空间整理")
    before_mb = (result.get("before") or {}).get("file_mb") or 0
    after_mb = (result.get("after") or {}).get("file_mb") or 0
    if not parts:
        parts.append("无需清理")
    if before_mb or after_mb:
        parts.append("数据库 %.2f MB → %.2f MB" % (before_mb, after_mb))
    return "；".join(parts)


# ---------------------------------------------------------------------------
# Runtime manager (one job at a time, relay gate, auto schedule)
# ---------------------------------------------------------------------------

class MaintenanceManager:
    """Owns the single maintenance worker thread and its visible state."""

    def __init__(
        self,
        db: Database,
        data_dir: Path,
        *,
        inflight_provider: Optional[Callable[[], int]] = None,
        # Production copy test: first run ≈ 32 s (20 s payload compaction +
        # ~7 s VACUUM + counts).  New relay requests may wait for the job, so
        # allow up to 90 s; wait at most 20 s for in-flight requests to drain
        # before deciding whether the exclusive VACUUM is safe.
        relay_wait_timeout: float = 90.0,
        idle_wait_timeout: float = 20.0,
        auto_loop_interval: float = 20.0,
    ) -> None:
        self.db = db
        self.data_dir = Path(data_dir)
        self._inflight_provider = inflight_provider
        self.relay_wait_timeout = float(relay_wait_timeout)
        self.idle_wait_timeout = float(idle_wait_timeout)
        self.auto_loop_interval = float(auto_loop_interval)
        self._lock = threading.Lock()
        self._running = False
        self._phase = ""
        self._progress = 0
        self._started_at = 0
        self._trigger = ""
        self._run_id = ""
        self._relay_paused = False
        self._thread: Optional[threading.Thread] = None
        self._auto_task: Optional[asyncio.Task] = None
        self._auto_task_running = False

    # ---- status -----------------------------------------------------------
    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": self._running, "phase": self._phase, "progress": self._progress,
                "started_at": self._started_at, "trigger": self._trigger, "run_id": self._run_id,
                "relay_paused": self._relay_paused, "auto_task_running": self._auto_task_running,
                "relay_wait_timeout": self.relay_wait_timeout,
            }

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._running)

    @property
    def relay_paused(self) -> bool:
        return bool(self._relay_paused)

    async def wait_for_relay_slot(self, timeout: Optional[float] = None) -> bool:
        """Wait until a running maintenance job releases the relay gate."""
        limit = float(self.relay_wait_timeout if timeout is None else timeout)
        deadline = time.monotonic() + max(0.0, limit)
        while self._relay_paused:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.1)
        return True

    # ---- start / worker ---------------------------------------------------
    def _inflight(self) -> int:
        if self._inflight_provider is None:
            return 0
        try:
            return int(self._inflight_provider() or 0)
        except Exception:
            return 0

    def start(self, *, trigger: str = "manual", vacuum: Optional[bool] = None, actor: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        with self._lock:
            if self._running:
                raise MaintenanceError("已有维护任务正在进行，请稍候", "maintenance_running", 409)
            settings = get_settings(self.db)
            use_vacuum = bool(settings.get("vacuum_enabled")) if vacuum is None else bool(vacuum)
            self._running = True
            self._relay_paused = True
            self._phase = "waiting_idle"
            self._progress = 1
            self._started_at = now_ts()
            self._trigger = str(trigger or "manual")
            self._run_id = "mnt_" + uuid.uuid4().hex[:16]
            info = {"run_id": self._run_id, "started_at": self._started_at, "trigger": self._trigger}
        thread = threading.Thread(
            target=self._worker, kwargs={"trigger": self._trigger, "vacuum": use_vacuum, "actor": actor},
            name="myapi-maintenance", daemon=True,
        )
        self._thread = thread
        thread.start()
        return info

    def _set_phase(self, phase: str, progress: int) -> None:
        with self._lock:
            self._phase = str(phase)
            self._progress = int(max(0, min(100, progress)))

    def _worker(self, *, trigger: str, vacuum: bool, actor: Optional[Dict[str, Any]]) -> None:
        result: Dict[str, Any]
        try:
            # Give in-flight requests a moment to finish so their final usage
            # write does not collide with the maintenance connection.
            idle = self._inflight() <= 0
            deadline = time.monotonic() + self.idle_wait_timeout
            while not idle and time.monotonic() < deadline:
                time.sleep(0.2)
                idle = self._inflight() <= 0

            def _progress(phase: str, pct: int) -> None:
                self._set_phase(phase, pct)

            result = run_maintenance(
                self.db, self.data_dir, vacuum=vacuum, trigger=trigger,
                run_id=self._run_id,
                # Re-read in_flight live right before VACUUM instead of trusting
                # the startup snapshot: a request that slipped past the gate
                # before this job paused relay traffic must still be drained
                # before the exclusive VACUUM runs.
                progress=_progress, allow_vacuum=(lambda: self._inflight() <= 0),
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("maintenance worker crashed")
            result = {
                "run_id": self._run_id, "trigger": trigger, "status": "error",
                "started_at": self._started_at, "finished_at": now_ts(), "duration_ms": 0,
                "message": "维护执行失败：%s" % str(exc)[:200],
            }
        if isinstance(result, dict):
            result["run_id"] = self._run_id
        try:
            self._record(result, actor=actor)
        except Exception:
            logger.exception("maintenance: failed to persist run record")
        finally:
            with self._lock:
                self._running = False
                self._relay_paused = False
                self._phase = "idle"
                self._progress = 100
                self._thread = None

    def _record(self, result: Dict[str, Any], *, actor: Optional[Dict[str, Any]] = None) -> None:
        # Persist only compact fields (no huge detail payloads).
        record = dict(result)
        set_json_option(self.db, LAST_RUN_KEY, record)
        history = get_json_option(self.db, HISTORY_KEY, [])
        if not isinstance(history, list):
            history = []
        history.insert(0, record)
        set_json_option(self.db, HISTORY_KEY, history[:HISTORY_LIMIT])
        try:
            from .admin.common import audit  # local import: admin layer depends on core, not vice versa

            summary = str(record.get("message") or "")[:400]
            audit(
                self.db, actor, "maintenance.run", "database", record.get("run_id") or "",
                summary or "数据库维护", {
                    "run_id": record.get("run_id"), "trigger": record.get("trigger"),
                    "status": record.get("status"), "deleted_logs": record.get("deleted_logs"),
                    "trimmed_logs": record.get("trimmed_logs"), "deleted_mod_runs": record.get("deleted_mod_runs"),
                    "deleted_audit_logs": record.get("deleted_audit_logs"),
                    "vacuumed": record.get("vacuumed"), "vacuum_skipped": record.get("vacuum_skipped"),
                    "file_mb_before": (record.get("before") or {}).get("file_mb"),
                    "file_mb_after": (record.get("after") or {}).get("file_mb"),
                },
            )
        except Exception:
            logger.debug("maintenance audit record skipped", exc_info=True)

    # ---- auto schedule ----------------------------------------------------
    def auto_due_now(self, now: Optional[int] = None) -> bool:
        current = int(now) if now is not None else now_ts()
        tz = int(get_timezone_offset(self.db))
        settings = get_settings(self.db)
        last = get_json_option(self.db, LAST_RUN_KEY, None)
        return auto_due(settings, last if isinstance(last, dict) else None, current, tz)

    async def auto_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.auto_loop_interval)
                if not self._auto_task_running:
                    continue
                if self.is_running():
                    continue
                if self.auto_due_now():
                    try:
                        self.start(trigger="auto", vacuum=None, actor=None)
                        logger.info("auto maintenance started")
                    except MaintenanceError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("auto maintenance loop error")

    def start_auto(self) -> None:
        if self._auto_task is not None and not self._auto_task.done():
            return
        self._auto_task_running = True
        loop = asyncio.get_running_loop()
        self._auto_task = loop.create_task(self.auto_loop(), name="myapi-maintenance-auto")

    async def stop_auto(self) -> None:
        self._auto_task_running = False
        task = self._auto_task
        self._auto_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Block until the current job (if any) finishes; for tests/shutdown."""
        deadline = time.monotonic() + float(timeout)
        while self.is_running() and time.monotonic() < deadline:
            time.sleep(0.05)
        return not self.is_running()


__all__ = [
    "DEFAULT_SETTINGS", "SETTINGS_KEY", "LAST_RUN_KEY", "HISTORY_KEY", "LOG_OTHER_KEEP_BYTES",
    "MaintenanceError", "MaintenanceManager", "normalize_settings", "get_settings", "save_settings",
    "public_settings", "next_auto_at", "auto_due", "collect_overview", "run_maintenance",
]
