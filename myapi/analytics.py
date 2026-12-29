"""Read-side analytics for the employee usage dashboard and admin pages.

Everything here is deliberately SQLite-native and read-only except for
:func:`auth.get_budget_state`, which lazily applies an overdue subscription
period rollover.  Amounts are stored in quota units and converted to CNY here.
"""

from __future__ import annotations

import csv
import io
import logging
import math
import re
import time
import zipfile
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from xml.sax.saxutils import escape

from . import tombstones
from .auth import get_budget_state, mask_key
from .db import (
    Database,
    get_quota_per_unit,
    get_timezone_offset,
)
from .timeutil import (
    add_days,
    date_to_start_ts,
    format_date,
    format_local,
    iter_days,
    next_period_start_ts,
    period_start_ts,
    ts_to_date,
    now_ts,
)

logger = logging.getLogger("myapi.analytics")

MAX_DASHBOARD_DAYS = 92
MAX_LOG_DAYS = 366
MAX_EXPORT_ROWS = 100000


class AnalyticsError(ValueError):
    """Invalid analytics parameters (maps to HTTP 400)."""


class NotFoundError(AnalyticsError):
    """Requested entity does not exist (maps to HTTP 404)."""


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def _yuan(quota: Any, quota_per_unit: int, digits: int = 4) -> float:
    try:
        value = float(quota or 0) / float(quota_per_unit or 1)
    except (ZeroDivisionError, TypeError, ValueError):
        return 0.0
    return round(value, digits)


def _delta_pct(current: float, previous: float) -> Optional[float]:
    if previous is None or previous == 0:
        return None
    return round((float(current) - float(previous)) / float(previous) * 100.0, 1)


def _rate(part: float, total: float) -> Optional[float]:
    if not total:
        return None
    return round(float(part) / float(total) * 100.0, 2)


def _pct_text(value: float) -> str:
    """Render a percentage for titles without rounding 99.96 up to a misleading 100."""
    return ("%.2f" % float(value)).rstrip("0").rstrip(".")


def _int_or_none(value: Any) -> Optional[int]:
    if value is None:
        return None
    text = str(value).strip()
    if text == "" or text.lower() in ("all", "none", "null"):
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        raise AnalyticsError("筛选参数格式无效：%s" % value)


def _choice(value: Any, allowed: Sequence[str], default: str) -> str:
    text = str(value or "").strip().lower()
    if not text or text == "all":
        return default
    if text not in allowed:
        raise AnalyticsError("不支持的筛选值：%s" % value)
    return text


def _like_pattern(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped + "%"


def _display_name(user: Dict[str, Any]) -> str:
    return str(user.get("display_name") or "").strip() or str(user.get("username") or "未知成员")


def _uid_list_placeholders(ids: Sequence[int]) -> str:
    return ",".join("?" for _ in ids)


def _tz_modifier(tz_offset: int) -> str:
    return "%+d hours" % int(tz_offset)


def _base_users(db: Database) -> List[Dict[str, Any]]:
    """Employees: all members plus administrators who actually have usage logs,
    plus hard-deleted employees that still have historical usage logs.

    The deleted ones are returned as ghost rows (``deleted: True``, display
    name ending in “（已删除）”) so dashboard totals / filters / trend series
    keep counting their history after the user row is gone.
    """
    users = db.query(
        "SELECT * FROM users u WHERE u.role < 100 "
        "OR EXISTS (SELECT 1 FROM logs l WHERE l.user_id = u.id) "
        "ORDER BY u.id"
    )
    known = {int(u["id"]) for u in users}
    for eid, tomb in sorted(_deleted_entity_map(db, tombstones.EMPLOYEE).items()):
        if eid in known:
            continue
        if _has_logs_for(db, "user_id", eid):
            users.append(_ghost_user(eid, tomb))
    return users


def _all_non_admin_users(db: Database) -> List[Dict[str, Any]]:
    return db.query("SELECT * FROM users WHERE role < 100 ORDER BY id")


def _channels_map(db: Database) -> Dict[int, Dict[str, Any]]:
    channels = {int(c["id"]): c for c in db.query("SELECT * FROM channels ORDER BY id")}
    # Deleted channels still label their historical log rows in trend series.
    for cid, tomb in _deleted_entity_map(db, tombstones.CHANNEL).items():
        if cid in channels:
            continue
        channels[cid] = {
            "id": cid,
            "name": (tomb.get("name") or ("渠道 #%d" % cid)) + tombstones.DELETED_MARK,
            "provider": tomb.get("extra") or "",
            "status": 2,
            "deleted": True,
        }
    return channels


def _deleted_entity_map(db: Database, entity_type: str) -> Dict[int, Dict[str, Any]]:
    """Tombstone rows of one entity type: id -> {name, extra, parent_id, deleted_at}."""
    try:
        rows = db.query(
            "SELECT entity_id, name, extra, parent_id, deleted_at FROM deleted_entities "
            "WHERE entity_type=?",
            (entity_type,),
        )
    except Exception:  # very old DB before the table existed; read paths stay usable
        return {}
    return {
        int(r["entity_id"]): {
            "name": r.get("name") or "",
            "extra": r.get("extra") or "",
            "parent_id": int(r.get("parent_id") or 0),
            "deleted_at": int(r.get("deleted_at") or 0),
        }
        for r in rows
    }


def _has_logs_for(db: Database, column: str, value: int) -> bool:
    if column not in ("user_id", "token_id", "channel_id"):
        return False
    try:
        return bool(db.scalar("SELECT EXISTS(SELECT 1 FROM logs WHERE %s=?)" % column, (int(value),), default=0))
    except Exception:
        return False


def _deleted_model_names(db: Database) -> Set[str]:
    """Model names whose catalogue row was deleted and that are not live again.

    Logs store only the model *name*; matching it against tombstones lets
    readers show ``模型名（已删除）``.  A newly created model with the same name
    counts as live again, so old logs stop showing the marker (they are
    indistinguishable by design).
    """
    tomb = _deleted_entity_map(db, tombstones.MODEL)
    names = {str(t.get("name") or "").strip() for t in tomb.values()}
    names.discard("")
    if not names:
        return set()
    live = {str(r["model_name"]) for r in db.query("SELECT model_name FROM models")}
    return names - live


def _ghost_user(entity_id: int, tomb: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read-only pseudo user row for a deleted employee (never persisted)."""
    tomb = tomb or {}
    raw = str(tomb.get("name") or "").strip() or ("成员 #%d" % int(entity_id))
    return {
        "id": int(entity_id),
        "username": str(tomb.get("extra") or ""),
        "display_name": raw + tombstones.DELETED_MARK,
        "role": 1,
        "status": 2,  # treated like a disabled account: excluded from budgets/alerts
        "group_name": "",
        "quota": 0,
        "used_quota": 0,
        "email": "",
        "note": "",
        "created_at": 0,
        "updated_at": 0,
        "last_login_at": None,
        "deleted": True,
        "_deleted": True,
    }


def _user_for_analytics(db: Database, user_id: int) -> Optional[Dict[str, Any]]:
    """Live user row, or a ghost row for a deleted employee with history."""
    user = db.query_one("SELECT * FROM users WHERE id=?", (int(user_id),))
    if user is not None:
        return user
    tomb = _deleted_entity_map(db, tombstones.EMPLOYEE).get(int(user_id))
    if tomb is None or not _has_logs_for(db, "user_id", int(user_id)):
        return None
    return _ghost_user(int(user_id), tomb)


def _user_map(users: Iterable[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    return {int(u["id"]): u for u in users}


def _today_scope(eligible: List[Dict[str, Any]], employee_id: Optional[int]) -> List[Dict[str, Any]]:
    # eligible is already filtered by employee_id.
    return list(eligible)


def _today_window_start(today_start: int, budget: Optional[Dict[str, Any]]) -> int:
    """Start of the live budget window: local midnight, or a later manual reset."""
    last_reset = int((budget or {}).get("last_reset_at") or 0)
    if last_reset > today_start:
        return last_reset
    return today_start


# ---------------------------------------------------------------------------
# Bulk budget / today aggregation (dashboard + employees; avoids N+1)
# ---------------------------------------------------------------------------

def _empty_budget_state() -> Dict[str, Any]:
    """Same shape/values as auth.get_budget_state() when no subscription."""
    return {
        "has_subscription": False,
        "subscription_id": None,
        "limit": 0,
        "used": 0,
        "remaining": 0,
        "used_percent": 0.0,
        "reset_period": "",
        "period_start": 0,
        "next_reset_at": 0,
        "last_reset_at": 0,
        "start_time": 0,
        "end_time": 0,
        "amount_total": 0,
        "amount_used": 0,
    }


def _budget_state_from_sub(sub: Dict[str, Any], now: int, tz_offset: int) -> Dict[str, Any]:
    """Pure computation part of auth.get_budget_state() (sub already reset)."""
    limit = max(0, int(sub.get("amount_total") or 0))
    used = max(0, int(sub.get("amount_used") or 0))
    remaining = max(0, limit - used)
    percent = (float(used) / float(limit) * 100.0) if limit > 0 else 0.0
    period = str(sub.get("quota_reset_period") or "day")
    return {
        "has_subscription": True,
        "subscription_id": int(sub["id"]),
        "limit": limit,
        "used": used,
        "remaining": remaining,
        "used_percent": round(percent, 2),
        "reset_period": period,
        "period_start": period_start_ts(now, period, tz_offset) if period != "never" else 0,
        "next_reset_at": int(sub.get("next_reset_at") or 0),
        "last_reset_at": int(sub.get("last_reset_at") or 0),
        "start_time": int(sub.get("start_time") or 0),
        "end_time": int(sub.get("end_time") or 0),
        "amount_total": limit,
        "amount_used": used,
    }


def _batch_budget_states(
    db: Database, user_ids: Sequence[int], now: int, tz_offset: int
) -> Dict[int, Dict[str, Any]]:
    """Bulk equivalent of ``auth.get_budget_state`` for the dashboard/employees.

    One SELECT loads every user's active subscription and one UPDATE is issued
    only for subscriptions actually past their local period boundary (exactly
    the same lazy reset as ``auth.reset_subscription_if_due``).  Every
    requested user id gets an entry (empty state when there is no active
    subscription).  Output is identical to calling get_budget_state() in a
    loop; only the query count changes.
    """
    ids = sorted({int(u) for u in user_ids if u is not None})
    states: Dict[int, Dict[str, Any]] = {uid: _empty_budget_state() for uid in ids}
    if not ids:
        return states
    rows = db.query(
        "SELECT * FROM user_subscriptions WHERE status=1 AND user_id IN (%s) "
        "AND start_time<=? AND (end_time=0 OR end_time>?) "
        "ORDER BY user_id ASC, id DESC" % _uid_list_placeholders(ids),
        list(ids) + [int(now), int(now)],
    )
    chosen: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        uid = int(row["user_id"])
        if uid not in chosen:  # ORDER BY id DESC -> first row is the active one
            chosen[uid] = row
    for uid in ids:
        sub = chosen.get(uid)
        if sub is None:
            continue
        period_reset = str(sub.get("quota_reset_period") or "day").lower()
        if period_reset not in ("never", ""):
            start = period_start_ts(now, period_reset, tz_offset)
            try:
                last_reset = int(sub.get("last_reset_at") or 0)
            except (TypeError, ValueError):
                last_reset = 0
            if last_reset < start:
                next_reset = next_period_start_ts(now, period_reset, tz_offset)
                try:
                    db.execute(
                        "UPDATE user_subscriptions SET amount_used=0, last_reset_at=?, "
                        "next_reset_at=?, updated_at=? WHERE id=?",
                        (start, next_reset, now, int(sub["id"])),
                    )
                except Exception:
                    pass
                sub = dict(sub)
                sub["amount_used"] = 0
                sub["last_reset_at"] = start
                sub["next_reset_at"] = next_reset
        states[uid] = _budget_state_from_sub(sub, now, tz_offset)
    return states


_TODAY_SELECT = (
    "SELECT {uid_col} COUNT(*) AS calls, COALESCE(SUM(quota), 0) AS spend_q, "
    "COALESCE(SUM(prompt_tokens + completion_tokens + cache_read_tokens), 0) AS tokens "
    "FROM logs WHERE user_id {user_pred} AND created_at>=? AND created_at<?"
)


def _batch_today_rows(
    db: Database,
    user_ids: Sequence[int],
    budgets: Dict[int, Dict[str, Any]],
    today_start: int,
    today_end: int,
) -> List[Dict[str, Any]]:
    """Bulk equivalent of the per-employee "today" SUM over logs.

    Users are grouped by their effective window start (local midnight, or a
    later manual reset) and each distinct boundary costs one GROUP BY query.
    In the common case (all windows start at midnight) that is a single query;
    employees reset at the same moment share one query too.  Numbers stay
    bit-for-bit identical to the old per-employee loop.
    """
    ids = sorted({int(u) for u in user_ids if u is not None})
    rows: List[Dict[str, Any]] = []
    if not ids:
        return rows
    by_boundary: Dict[int, List[int]] = {}
    for uid in ids:
        boundary = _today_window_start(today_start, budgets.get(uid, {}))
        by_boundary.setdefault(int(boundary), []).append(uid)
    for boundary in sorted(by_boundary):
        group = by_boundary[boundary]
        sql = _TODAY_SELECT.format(
            uid_col="user_id AS uid,", user_pred="IN (%s)" % _uid_list_placeholders(group)
        )
        for row in db.query(sql + " GROUP BY user_id", list(group) + [int(boundary), int(today_end)]):
            if int(row.get("calls") or 0) > 0:
                rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Range / filter parsing
# ---------------------------------------------------------------------------

def resolve_range(
    db: Database,
    params: Dict[str, Any],
    now: Optional[int] = None,
    default_days: int = 30,
    max_days: int = MAX_DASHBOARD_DAYS,
) -> Dict[str, Any]:
    params = params or {}
    tz_offset = get_timezone_offset(db)
    current = int(now) if now else now_ts()
    today = ts_to_date(current, tz_offset)
    first_this = date(today.year, today.month, 1)
    prev_last = add_days(first_this, -1)
    prev_first = date(prev_last.year, prev_last.month, 1)
    start_raw = (params.get("start") or "").strip()
    end_raw = (params.get("end") or "").strip()
    preset_raw = str(params.get("preset") or "").strip().lower()
    try:
        # date.fromisoformat on Python 3.11+ also accepts compact (20261101) and
        # ISO-week (2026-W45-1) forms; require YYYY-MM-DD so behavior matches 3.8.
        def _parse_ymd(text: str) -> date:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(text)):
                raise ValueError("expected YYYY-MM-DD")
            return date.fromisoformat(text)

        if preset_raw in ("today", "yesterday", "last_month") and not start_raw and not end_raw:
            # Convenience for API callers: a bare preset picks today/yesterday
            # or the previous calendar month.  Explicit start/end always win.
            if preset_raw == "last_month":
                start, end = prev_first, prev_last
            else:
                end = today if preset_raw == "today" else add_days(today, -1)
                start = end
        else:
            end = _parse_ymd(end_raw) if end_raw else today
            if start_raw:
                start = _parse_ymd(start_raw)
            else:
                start = add_days(end, -(default_days - 1))
    except (ValueError, OverflowError):
        raise AnalyticsError("日期格式应为 YYYY-MM-DD")
    if start > end:
        raise AnalyticsError("开始日期不能晚于结束日期")
    days = (end - start).days + 1
    if days > max_days:
        raise AnalyticsError("日期范围最多支持 %d 天" % max_days)
    if days < 1:
        raise AnalyticsError("日期范围无效")
    try:
        prev_end = add_days(start, -1)
        prev_start = add_days(prev_end, -(days - 1))
        granularity = "hour" if days == 1 else "day"
        start_ts = date_to_start_ts(start, tz_offset)
        end_ts = date_to_start_ts(add_days(end, 1), tz_offset)
        prev_start_ts = date_to_start_ts(prev_start, tz_offset)
        prev_end_ts = date_to_start_ts(add_days(prev_end, 1), tz_offset)
    except (ValueError, OverflowError, OSError):
        # e.g. start=0001-01-01 (prev day underflows) or end=9999-12-31 (end+1 overflows).
        raise AnalyticsError("日期超出支持范围（请使用 1970-01-01 至 9999-12-30 之间的日期）")
    if days == 1:
        # Single-day detection comes first: on the 1st of a month "today" is
        # also a one-day month-to-date range, and "yesterday" can fall in the
        # previous month; both must still resolve to their own single-day preset.
        if start == today:
            preset = "today"
        elif start == add_days(today, -1):
            preset = "yesterday"
        else:
            preset = "custom"
    else:
        preset = "custom"
        if start == prev_first and end == prev_last:
            preset = "last_month"
        elif end == today:
            # "This month" wins over fixed-length presets: on the 7th/14th/30th the
            # month-to-date range has exactly 7/14/30 days but is still "month".
            if start == date(today.year, today.month, 1):
                preset = "month"
            elif days == 7 and start == add_days(today, -6):
                preset = "7d"
            elif days == 14 and start == add_days(today, -13):
                preset = "14d"
            elif days == 30 and start == add_days(today, -29):
                preset = "30d"
    return {
        "start": start,
        "end": end,
        "start_str": format_date(start),
        "end_str": format_date(end),
        "days": days,
        "granularity": granularity,
        "start_ts": start_ts,
        "end_ts": end_ts,
        "prev_start": format_date(prev_start),
        "prev_end": format_date(prev_end),
        "prev_start_ts": prev_start_ts,
        "prev_end_ts": prev_end_ts,
        "preset": preset,
        "today": today,
        "today_str": format_date(today),
        "tz_offset": tz_offset,
    }


def _public_range(rng: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "start": rng["start_str"],
        "end": rng["end_str"],
        "days": rng["days"],
        "granularity": rng["granularity"],
        "prev_start": rng["prev_start"],
        "prev_end": rng["prev_end"],
        "preset": rng["preset"],
    }


def _dashboard_filters(params: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "employee_id": _int_or_none(params.get("employee_id")),
        "token_id": _int_or_none(params.get("token_id")),
        "channel_id": _int_or_none(params.get("channel_id")),
        "model": (params.get("model") or "").strip() or None,
        "breakdown": _choice(params.get("breakdown"), ("employee", "channel", "model"), "employee"),
    }


def _filters_have_log_scope(filters: Dict[str, Any]) -> bool:
    return filters["token_id"] is not None or filters["channel_id"] is not None or bool(filters["model"])


def _last_active_by_user(db: Database, user_ids: Sequence[int]) -> Dict[int, int]:
    """Last log timestamp per user, using the (user_id, created_at) index.

    A correlated MAX() per user is an index-only seek; the previous
    ``WHERE user_id IN (...) GROUP BY user_id`` + MAX() form made SQLite walk
    every log row of every user, which took 4-6 s on the 88k-row production
    database whenever pages were not cached.
    """
    ids = [int(x) for x in user_ids]
    if not ids:
        return {}
    rows = db.query(
        "SELECT u.id AS uid, (SELECT MAX(l.created_at) FROM logs l WHERE l.user_id = u.id) AS last_ts "
        "FROM users u WHERE u.id IN (%s) ORDER BY u.id" % _uid_list_placeholders(ids),
        ids,
    )
    return {int(r["uid"]): int(r["last_ts"]) for r in rows if r["last_ts"] is not None}


def _log_model_names(db: Database) -> List[str]:
    """Distinct non-empty model names in logs via an index skip-scan.

    Recursive ``MIN(name) ... WHERE name > previous`` over
    ``idx_logs_model_created(model_name, created_at)`` visits only one index
    entry per distinct model.  ``SELECT DISTINCT model_name`` scanned the whole
    covering index (88k entries) and took ~8-10 s under deployment disk contention.
    """
    rows = db.query(
        "WITH RECURSIVE m(name) AS ("
        " SELECT (SELECT MIN(model_name) FROM logs WHERE model_name <> '')"
        " UNION ALL"
        " SELECT (SELECT MIN(l.model_name) FROM logs l WHERE l.model_name > m.name AND l.model_name <> '')"
        " FROM m WHERE m.name IS NOT NULL"
        ") SELECT name FROM m WHERE name IS NOT NULL ORDER BY name"
    )
    out: List[str] = []
    for r in rows:
        name = r.get("name")
        if name:
            out.append(str(name))
    return out


def log_model_counts(db: Database) -> Dict[str, int]:
    """Log row counts per distinct model_name (index-friendly).

    ``SELECT model_name, COUNT(*) FROM logs GROUP BY model_name`` scanned the
    whole covering index (5-9 s on production); the skip-scan + per-name
    COUNT with the equality range on the same index takes ~0.01 s.
    """
    counts: Dict[str, int] = {}
    for name in _log_model_names(db):
        try:
            cnt = db.scalar("SELECT COUNT(*) FROM logs WHERE model_name = ?", (name,), default=0)
        except TypeError:
            cnt = db.scalar("SELECT COUNT(*) FROM logs WHERE model_name = ?", (name,))
        counts[name] = int(cnt or 0)
    return counts


MODEL_PERF_SAMPLE_LIMIT = 20
# When the newest non-stream success is more than this much newer than the
# newest streaming success, the model has effectively moved to non-stream
# traffic; prefer the non-stream fallback over stale streaming metrics.
MODEL_PERF_STREAM_STALE_GAP_SECONDS = 24 * 3600


def empty_model_perf(limit: int = MODEL_PERF_SAMPLE_LIMIT) -> Dict[str, Any]:
    """Zero-sample shape of ``recent_model_perf`` for one model."""
    return {
        "sample_limit": max(1, int(limit)),
        "mode": None,
        "calls": 0,
        "avg_ttft_ms": None,
        "ttft_samples": 0,
        "tps": None,
        "tps_samples": 0,
        "output_tokens": 0,
        "latest_at": None,
    }


def _model_perf_cohort(rows: Sequence[Dict[str, Any]], mode: str, limit: int) -> Dict[str, Any]:
    """Aggregate one cohort of already newest-first successful calls.

    ``stream``: TTFT uses rows with ``first_token_ms>0``; TPS uses rows with
    output>0, ``first_token_ms>0`` and ``use_time*1000 > first_token_ms``
    (decode phase = ``use_time - first_token_ms/1000``).

    ``nonstream``: no TTFT; TPS uses rows with output>0 and ``use_time>0`` over
    the full duration.  ``output_tokens`` is the token total of the rows that
    actually feed TPS (not all rows).
    """
    ttft_sum = 0
    ttft_n = 0
    tps_tokens = 0
    tps_seconds = 0.0
    tps_n = 0
    for r in rows:
        ft_raw = r.get("first_token_ms")
        ft = int(ft_raw) if ft_raw is not None else 0
        use = float(r.get("use_time") or 0.0)
        out = int(r.get("completion_tokens") or 0)
        if mode == "stream":
            if ft > 0:
                ttft_sum += ft
                ttft_n += 1
            if out > 0 and ft > 0 and use * 1000.0 > ft:
                tps_tokens += out
                tps_seconds += use - ft / 1000.0
                tps_n += 1
        else:
            if out > 0 and use > 0:
                tps_tokens += out
                tps_seconds += use
                tps_n += 1
    latest_raw = rows[0].get("created_at") if rows else None
    return {
        "sample_limit": limit,
        "mode": mode if rows else None,
        "calls": len(rows),
        "avg_ttft_ms": int(round(ttft_sum / ttft_n)) if ttft_n else None,
        "ttft_samples": ttft_n,
        "tps": round(tps_tokens / tps_seconds, 1) if tps_seconds > 0 else None,
        "tps_samples": tps_n,
        "output_tokens": tps_tokens,
        "latest_at": int(latest_raw) if latest_raw is not None else None,
    }


def recent_model_perf(
    db: Database,
    model_names: Optional[Sequence[str]] = None,
    limit: int = MODEL_PERF_SAMPLE_LIMIT,
) -> Dict[str, Dict[str, Any]]:
    """Recent performance for the model cards ("近期性能").

    Sampling (v1.4.4): the latest ``limit`` (20) successful **streaming calls**
    form one cohort; TTFT and TPS are both computed from it, so the two numbers
    always describe the same requests.  Failed calls never enter any cohort.

    * Streaming calls only: they have a real first-token boundary and a
      well-defined decode phase (``use_time - first_token_ms/1000``).
      Non-stream rows have no independent TTFT and their total duration
      includes prefill/upload, so they are never mixed into the stream cohort.
    * Non-stream fallback (``mode="nonstream"``): latest 20 successful
      non-stream calls; TTFT is null and TPS uses the full ``use_time``.  It is
      used when the model has no usable recent stream cohort:
        (a) no successful streaming call at all;
        (b) the stream cohort has no usable TTFT *or* no usable TPS sample,
            while the non-stream cohort has a usable TPS sample;
        (c) the newest non-stream call is more than 24 hours newer than the
            newest streaming call (the model has moved to non-stream traffic)
            and the non-stream TPS is usable.
    * Otherwise the stream cohort wins (even with few samples, as long as its
      TTFT+TPS are usable or no usable non-stream fallback exists).  Models
      with no usable sample at all get :func:`empty_model_perf`.

    Returns per model ``{sample_limit, mode: "stream"|"nonstream"|null, calls,
    avg_ttft_ms, ttft_samples, tps, tps_samples, output_tokens, latest_at}``;
    ``latest_at`` is the newest sample's ``created_at`` (for freshness display).
    """
    sample_limit = max(1, int(limit))
    if model_names is None:
        names = [str(r["model_name"]) for r in db.query("SELECT model_name FROM models ORDER BY id")]
    else:
        names = [str(n) for n in model_names if str(n or "").strip()]
    result: Dict[str, Dict[str, Any]] = {}
    for name in names:
        if name in result:
            continue
        stream_rows = db.query(
            "SELECT created_at, first_token_ms, use_time, completion_tokens "
            "FROM logs WHERE model_name=? AND status=1 AND stream=1 "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (name, sample_limit),
        )
        nonstream_rows = db.query(
            "SELECT created_at, first_token_ms, use_time, completion_tokens "
            "FROM logs WHERE model_name=? AND status=1 AND stream=0 "
            "ORDER BY created_at DESC, id DESC LIMIT ?",
            (name, sample_limit),
        )
        stream_perf = _model_perf_cohort(stream_rows, "stream", sample_limit)
        nonstream_perf = _model_perf_cohort(nonstream_rows, "nonstream", sample_limit)
        stream_usable = (
            bool(stream_rows)
            and stream_perf["ttft_samples"] > 0
            and stream_perf["tps_samples"] > 0
        )
        nonstream_usable = bool(nonstream_rows) and nonstream_perf["tps_samples"] > 0
        choose_nonstream = False
        if nonstream_usable:
            if not stream_rows or not stream_usable:
                choose_nonstream = True
            elif (
                stream_perf["latest_at"] is not None
                and nonstream_perf["latest_at"] is not None
                and nonstream_perf["latest_at"] - stream_perf["latest_at"]
                > MODEL_PERF_STREAM_STALE_GAP_SECONDS
            ):
                choose_nonstream = True
        if choose_nonstream:
            result[name] = nonstream_perf
        elif stream_rows:
            result[name] = stream_perf
        else:
            result[name] = empty_model_perf(sample_limit)
    return result


def _log_where(
    user_ids: Sequence[int],
    start_ts: int,
    end_ts: int,
    token_id: Optional[int] = None,
    channel_id: Optional[int] = None,
    model: Optional[str] = None,
    alias: str = "l",
) -> Tuple[Optional[str], List[Any]]:
    if not user_ids:
        return None, []
    conds = ["%s.user_id IN (%s)" % (alias, _uid_list_placeholders(user_ids))]
    params: List[Any] = [int(x) for x in user_ids]
    conds.append("%s.created_at >= ?" % alias)
    params.append(int(start_ts))
    conds.append("%s.created_at < ?" % alias)
    params.append(int(end_ts))
    if token_id is not None:
        conds.append("%s.token_id = ?" % alias)
        params.append(int(token_id))
    if channel_id is not None:
        conds.append("%s.channel_id = ?" % alias)
        params.append(int(channel_id))
    if model:
        conds.append("%s.model_name = ?" % alias)
        params.append(str(model))
    return " AND ".join(conds), params


def _prepare_dashboard(db: Database, params: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    rng = resolve_range(db, params, now=now, default_days=30, max_days=MAX_DASHBOARD_DAYS)
    filters = _dashboard_filters(params)
    base = _base_users(db)
    base_map = _user_map(base)

    eligible: List[Dict[str, Any]] = []
    if filters["employee_id"] is not None:
        # May be a ghost row when the selected employee was deleted; their
        # history must stay filterable/drillable.
        user = _user_for_analytics(db, filters["employee_id"])
        if user is not None:
            eligible = [user]
    else:
        eligible = list(base)

    scope = list(eligible)
    if _filters_have_log_scope(filters) and eligible:
        where, where_params = _log_where(
            [int(u["id"]) for u in eligible],
            rng["start_ts"],
            rng["end_ts"],
            token_id=filters["token_id"],
            channel_id=filters["channel_id"],
            model=filters["model"],
        )
        if where is None:
            scope = []
        else:
            rows = db.query("SELECT DISTINCT l.user_id AS uid FROM logs l WHERE " + where, where_params)
            matched = {int(r["uid"]) for r in rows}
            if filters["employee_id"] is None:
                scope = [u for u in eligible if int(u["id"]) in matched]
            # With an explicit employee selected, keep the row even if all zeros.

    return {
        "db": db,
        "params": params,
        "now": int(now) if now else now_ts(),
        "rng": rng,
        "filters": filters,
        "base": base,
        "base_map": base_map,
        "eligible": eligible,
        "scope": scope,
        "tz_offset": rng["tz_offset"],
        "qpu": get_quota_per_unit(db),
    }


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------

def get_dashboard(db: Database, params: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    ctx = _prepare_dashboard(db, params, now=now)
    rng = ctx["rng"]
    filters = ctx["filters"]
    eligible = ctx["eligible"]
    scope = ctx["scope"]
    tz_offset = ctx["tz_offset"]
    qpu = ctx["qpu"]
    current = ctx["now"]
    granularity = rng["granularity"]
    hourly = granularity == "hour"
    today = rng["today"]
    today_start = date_to_start_ts(today, tz_offset)
    today_end = date_to_start_ts(add_days(today, 1), tz_offset)
    yesterday_start = date_to_start_ts(add_days(today, -1), tz_offset)

    scope_ids = [int(u["id"]) for u in scope]
    eligible_ids = [int(u["id"]) for u in eligible]

    where, where_params = _log_where(
        scope_ids,
        rng["start_ts"],
        rng["end_ts"],
        token_id=filters["token_id"],
        channel_id=filters["channel_id"],
        model=filters["model"],
    )
    period_rows: List[Dict[str, Any]] = []
    daily_rows: List[Dict[str, Any]] = []
    if where is not None:
        time_expr = (
            "strftime('%H', l.created_at, 'unixepoch', ?)"
            if hourly
            else "date(l.created_at, 'unixepoch', ?)"
        )
        period_rows = db.query(
            "SELECT l.user_id AS uid, COUNT(*) AS calls, "
            "COALESCE(SUM(CASE WHEN l.status=1 THEN 1 ELSE 0 END), 0) AS success_calls, "
            "COALESCE(SUM(l.quota), 0) AS spend_q, "
            "COALESCE(SUM(l.prompt_tokens), 0) AS prompt_tokens, "
            "COALESCE(SUM(l.completion_tokens), 0) AS completion_tokens, "
            "COALESCE(SUM(l.cache_read_tokens), 0) AS cache_read_tokens, "
            "COALESCE(SUM(l.use_time), 0) AS use_time_sum, "
            "COALESCE(SUM(CASE WHEN l.first_token_ms > 0 THEN l.first_token_ms ELSE 0 END), 0) AS ftm_sum, "
            "COALESCE(SUM(CASE WHEN l.first_token_ms > 0 THEN 1 ELSE 0 END), 0) AS ftm_cnt "
            "FROM logs l WHERE " + where + " GROUP BY l.user_id",
            where_params,
        )
        daily_rows = db.query(
            "SELECT l.user_id AS uid, COALESCE(l.channel_id, 0) AS cid, l.model_name AS model, "
            + time_expr + " AS d, COUNT(*) AS calls, "
            "COALESCE(SUM(l.quota), 0) AS spend_q, "
            "COALESCE(SUM(l.prompt_tokens + l.completion_tokens + l.cache_read_tokens), 0) AS tokens "
            "FROM logs l WHERE " + where +
            " GROUP BY l.user_id, COALESCE(l.channel_id, 0), l.model_name, d",
            [ _tz_modifier(tz_offset)] + where_params,
        )

    # Previous period summary uses the eligible set (not only current-period active users).
    prev_where, prev_params = _log_where(
        eligible_ids,
        rng["prev_start_ts"],
        rng["prev_end_ts"],
        token_id=filters["token_id"],
        channel_id=filters["channel_id"],
        model=filters["model"],
    )
    prev = {"calls": 0, "spend_q": 0, "tokens": 0}
    if prev_where is not None:
        row = db.query_one(
            "SELECT COUNT(*) AS calls, COALESCE(SUM(l.quota), 0) AS spend_q, "
            "COALESCE(SUM(l.prompt_tokens + l.completion_tokens + l.cache_read_tokens), 0) AS tokens "
            "FROM logs l WHERE " + prev_where,
            prev_params,
        )
        if row:
            prev = row

    # Budgets are needed before today's live stats: after an administrator
    # resets an employee's quota, the current budget window starts at
    # `last_reset_at` instead of local midnight.
    budgets: Dict[int, Dict[str, Any]] = {}
    eligible_ids_list = [int(u["id"]) for u in eligible]
    if eligible_ids_list:
        try:
            budgets = _batch_budget_states(
                db, eligible_ids_list, now=current, tz_offset=tz_offset
            )
        except Exception:
            logger.exception("bulk budget lookup failed; falling back to per-user")
            budgets = {}
    for user in eligible:
        uid = int(user["id"])
        if uid in budgets:
            continue
        try:
            budgets[uid] = get_budget_state(db, uid, now=current, tz_offset=tz_offset)
        except Exception:
            budgets[uid] = {
                "has_subscription": False, "limit": 0, "used": 0, "remaining": 0,
                "used_percent": 0.0, "reset_period": "", "next_reset_at": 0, "last_reset_at": 0,
            }

    # Today's live statistics ignore period/log-level filters (budget is real).
    # Each employee's live budget window starts at max(local midnight, last reset).
    today_rows: List[Dict[str, Any]] = []
    try:
        today_rows = _batch_today_rows(
            db, eligible_ids_list, budgets, today_start, today_end
        )
    except Exception:
        logger.exception("bulk today lookup failed; falling back to per-user")
        today_rows = []
        for user in eligible:
            uid = int(user["id"])
            boundary = _today_window_start(today_start, budgets.get(uid, {}))
            row = db.query_one(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(quota), 0) AS spend_q, "
                "COALESCE(SUM(prompt_tokens + completion_tokens + cache_read_tokens), 0) AS tokens "
                "FROM logs WHERE user_id=? AND created_at>=? AND created_at<?",
                (uid, boundary, today_end),
            )
            if row and int(row.get("calls") or 0) > 0:
                row["uid"] = uid
                today_rows.append(row)
    yesterday_spend_q = 0
    if eligible_ids:
        y_row = db.query_one(
            "SELECT COALESCE(SUM(l.quota), 0) AS spend_q FROM logs l "
            "WHERE l.user_id IN (%s) AND l.created_at >= ? AND l.created_at < ?" % _uid_list_placeholders(eligible_ids),
            [int(x) for x in eligible_ids] + [yesterday_start, today_start],
        )
        if y_row:
            yesterday_spend_q = int(y_row["spend_q"] or 0)

    today_by_user = {int(r["uid"]): r for r in today_rows}
    period_by_user = {int(r["uid"]): r for r in period_rows}

    # Last activity across all history for all eligible users.
    last_active = _last_active_by_user(db, eligible_ids)

    days = rng["days"]
    day_list = list(iter_days(rng["start"], rng["end"]))
    if hourly:
        # A single local day always yields 24 fixed buckets, including empty
        # hours, so the chart keeps its 24 columns.  `d` is the local hour.
        bucket_meta: List[Tuple[str, str, str]] = [
            ("%02d" % h, "%s %02d:00" % (rng["start_str"], h), "%02d:00" % h)
            for h in range(24)
        ]
    else:
        bucket_meta = [
            (format_date(d), format_date(d), "%02d/%02d" % (d.month, d.day))
            for d in day_list
        ]
    bucket_count = len(bucket_meta)
    bucket_index = {key: i for i, (key, _date, _label) in enumerate(bucket_meta)}

    # Sparkline and active-bucket aggregation by employee. Raw quota is summed
    # per (employee, bucket) across all models/channels first, then converted to
    # CNY, so multiple groups in the same bucket cannot overwrite each other.
    # Buckets are local days normally and local hours (0-23) for a single day.
    spark_q_by_user: Dict[int, List[int]] = {
        int(u["id"]): [0] * bucket_count for u in scope
    }
    active_buckets_by_user: Dict[int, Set[str]] = defaultdict(set)
    for row in daily_rows:
        uid = int(row["uid"])
        d = str(row["d"])
        if hourly:
            d = d.zfill(2)
        idx = bucket_index.get(d)
        if idx is not None and uid in spark_q_by_user:
            spark_q_by_user[uid][idx] += int(row["spend_q"] or 0)
            active_buckets_by_user[uid].add(d)
    spark_by_user: Dict[int, List[float]] = {
        uid: [round(float(q) / qpu, 4) for q in values]
        for uid, values in spark_q_by_user.items()
    }

    def budget_fields(user: Dict[str, Any], budget: Dict[str, Any]) -> Dict[str, Any]:
        limit_q = int(budget.get("limit") or 0)
        used_q = int(budget.get("used") or 0)
        limit_y = _yuan(limit_q, qpu)
        used_y = _yuan(used_q, qpu)
        remaining_y = _yuan(max(0, limit_q - used_q), qpu)
        pct = round(float(used_q) / float(limit_q) * 100.0, 2) if limit_q > 0 else 0.0
        if int(user.get("status") or 0) != 1:
            status = "disabled"
        elif not budget.get("has_subscription") or limit_q <= 0:
            status = "no_budget"
        elif used_q >= limit_q:
            status = "over"
        elif used_q * 100 >= limit_q * 80:
            status = "warning"
        else:
            status = "normal"
        return {
            "has_budget": bool(budget.get("has_subscription") and limit_q > 0),
            "daily_limit": limit_y,
            "today_spend": used_y,
            "today_quota": used_q,
            "remaining_today": remaining_y,
            "budget_pct": pct,
            "budget_status": status,
            "reset_period": budget.get("reset_period") or "",
            "next_reset_at": int(budget.get("next_reset_at") or 0),
        }

    employees: List[Dict[str, Any]] = []
    for user in scope:
        uid = int(user["id"])
        p = period_by_user.get(uid, {})
        t = today_by_user.get(uid, {})
        b = budget_fields(user, budgets.get(uid, {}))
        calls = int(p.get("calls") or 0)
        success = int(p.get("success_calls") or 0)
        today_calls = int(t.get("calls") or 0)
        today_tokens = int(t.get("tokens") or 0)
        today_q = int(t.get("spend_q") or 0)
        active_bucket_count = len(active_buckets_by_user.get(uid, set()))
        # `active_days` keeps its "days with usage" meaning even in hourly mode
        # (a single selected day is 0 or 1); `active_buckets` counts non-empty
        # hours for a single day and equals active_days for multi-day ranges.
        active_days = (1 if active_bucket_count > 0 else 0) if hourly else active_bucket_count
        row = {
            "id": uid,
            "username": user.get("username") or "",
            "display_name": _display_name(user),
            "status": int(user.get("status") or 0),
            "is_admin": int(user.get("role") or 0) >= 100,
            "deleted": bool(user.get("_deleted") or user.get("deleted")),
            "daily_limit": b["daily_limit"],
            "today_spend": _yuan(today_q, qpu),
            "today_quota": today_q,
            "today_calls": today_calls,
            "today_tokens": today_tokens,
            "remaining_today": b["remaining_today"],
            "budget_pct": b["budget_pct"],
            "budget_status": b["budget_status"],
            "period_spend": _yuan(p.get("spend_q") or 0, qpu),
            "period_calls": calls,
            "period_tokens": int(p.get("prompt_tokens") or 0)
            + int(p.get("completion_tokens") or 0)
            + int(p.get("cache_read_tokens") or 0),
            "success_rate": _rate(success, calls),
            "avg_latency_ms": round(float(p.get("use_time_sum") or 0) / calls * 1000.0)
            if calls
            else None,
            "last_active_at": last_active.get(uid),
            "sparkline": spark_by_user.get(uid, [0.0] * bucket_count),
            "active_days": active_days,
            "active_buckets": active_bucket_count,
        }
        employees.append(row)

    employees.sort(
        key=lambda r: (-float(r["period_spend"]), -float(r["today_spend"]), int(r["id"]))
    )

    # ---- Summary ----
    total_spend_q = sum(int(p.get("spend_q") or 0) for p in period_rows)
    total_calls = sum(int(p.get("calls") or 0) for p in period_rows)
    total_success = sum(int(p.get("success_calls") or 0) for p in period_rows)
    prompt_tokens = sum(int(p.get("prompt_tokens") or 0) for p in period_rows)
    completion_tokens = sum(int(p.get("completion_tokens") or 0) for p in period_rows)
    cache_read_tokens = sum(int(p.get("cache_read_tokens") or 0) for p in period_rows)
    total_tokens = prompt_tokens + completion_tokens + cache_read_tokens
    use_sum = sum(float(p.get("use_time_sum") or 0) for p in period_rows)
    ftm_sum = sum(int(p.get("ftm_sum") or 0) for p in period_rows)
    ftm_cnt = sum(int(p.get("ftm_cnt") or 0) for p in period_rows)
    prev_spend = _yuan(prev.get("spend_q") or 0, qpu)
    prev_calls = int(prev.get("calls") or 0)
    prev_tokens = int(prev.get("tokens") or 0)
    spend_y = _yuan(total_spend_q, qpu)
    active_employees = sum(1 for p in period_rows if int(p.get("calls") or 0) > 0)

    # Today's budget aggregates for eligible employees.
    today_spend_q = sum(int(t.get("spend_q") or 0) for t in today_rows)
    today_calls = sum(int(t.get("calls") or 0) for t in today_rows)
    today_tokens = sum(int(t.get("tokens") or 0) for t in today_rows)
    today_active = sum(1 for t in today_rows if int(t.get("calls") or 0) > 0)
    budget_total_q = 0
    budget_used_q = 0
    near_limit = 0
    over_limit = 0
    for user in eligible:
        uid = int(user["id"])
        b = budgets.get(uid, {})
        limit_q = int(b.get("limit") or 0)
        if int(user.get("status") or 0) == 1 and limit_q > 0:
            budget_total_q += limit_q
            used_q = int((today_by_user.get(uid) or {}).get("spend_q") or 0)
            budget_used_q += used_q
            if used_q >= limit_q:
                over_limit += 1
            elif used_q * 100 >= limit_q * 80:
                near_limit += 1

    summary = {
        "spend": spend_y,
        "prev_spend": prev_spend,
        "spend_delta_pct": _delta_pct(spend_y, prev_spend),
        "calls": total_calls,
        "prev_calls": prev_calls,
        "calls_delta_pct": _delta_pct(total_calls, prev_calls),
        "success_calls": total_success,
        "failed_calls": total_calls - total_success,
        "success_rate": _rate(total_success, total_calls),
        "tokens": total_tokens,
        "prev_tokens": prev_tokens,
        "tokens_delta_pct": _delta_pct(total_tokens, prev_tokens),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_hit_rate": round(
            float(cache_read_tokens) / float(prompt_tokens + cache_read_tokens) * 100.0, 2
        )
        if (prompt_tokens + cache_read_tokens) > 0
        else 0.0,
        "avg_latency_ms": round(use_sum / total_calls * 1000.0) if total_calls else None,
        "avg_first_token_ms": round(ftm_sum / ftm_cnt) if ftm_cnt else None,
        "active_employees": active_employees,
        # Deleted-employee ghost rows exist only to keep history visible; do
        # not count them as current staff in the KPI.
        "total_employees": sum(1 for u in eligible if not u.get("_deleted")),
        "today": {
            "date": rng["today_str"],
            "spend": _yuan(today_spend_q, qpu),
            "prev_day_spend": _yuan(yesterday_spend_q, qpu),
            "calls": today_calls,
            "tokens": today_tokens,
            "active_employees": today_active,
            "budget_total": _yuan(budget_total_q, qpu),
            "budget_used": _yuan(budget_used_q, qpu),
            "budget_pct": round(float(budget_used_q) / float(budget_total_q) * 100.0, 2)
            if budget_total_q > 0
            else 0.0,
            "near_limit_employees": near_limit,
            "over_limit_employees": over_limit,
        },
    }

    # ---- Attention ----
    attention: List[Dict[str, Any]] = []
    for user in eligible:
        uid = int(user["id"])
        if int(user.get("status") or 0) != 1:
            continue
        b = budgets.get(uid, {})
        limit_q = int(b.get("limit") or 0)
        if not b.get("has_subscription") or limit_q <= 0:
            continue
        used_q = int((today_by_user.get(uid) or {}).get("spend_q") or 0)
        if used_q <= 0:
            continue
        pct = round(float(used_q) / float(limit_q) * 100.0, 2)
        name = _display_name(user)
        if used_q >= limit_q:
            attention.append({
                "type": "budget_over",
                "severity": "danger",
                "employee_id": uid,
                "title": "%s 今日预算已用尽" % name,
                "message": "已用 ¥%.2f / ¥%.2f" % (used_q / qpu, limit_q / qpu),
                "value": pct,
                "_sort": (0, -pct, uid),
            })
        elif used_q * 100 >= limit_q * 80:
            attention.append({
                "type": "budget_warning",
                "severity": "warning",
                "employee_id": uid,
                "title": "%s 今日预算已用 %s%%" % (name, _pct_text(pct)),
                "message": "已用 ¥%.2f，剩余 ¥%.2f" % (used_q / qpu, max(0, limit_q - used_q) / qpu),
                "value": pct,
                "_sort": (1, -pct, uid),
            })
    budget_alerts = sorted(attention, key=lambda a: a["_sort"])
    for alert in budget_alerts:
        alert.pop("_sort", None)
    # Cap the flood of employee alerts; channel alerts are always included.
    attention = budget_alerts[:8]
    for ch in db.query(
        "SELECT * FROM channels WHERE auto_banned_until > ? ORDER BY id", (current,)
    ):
        attention.append({
            "type": "channel",
            "severity": "danger",
            "channel_id": int(ch["id"]),
            "title": "%s 渠道自动熔断中" % ch["name"],
            "message": "连续失败 %d 次，冷却结束后将自动尝试恢复" % int(ch.get("failure_count") or 0),
        })

    # ---- Trends ----
    channel_map = _channels_map(db)
    deleted_models = _deleted_model_names(db)
    trends = {
        "employee": _build_trend_dimension(
            daily_rows, "employee", scope, channel_map, bucket_meta, qpu, hourly=hourly
        ),
        "channel": _build_trend_dimension(
            daily_rows, "channel", scope, channel_map, bucket_meta, qpu, hourly=hourly
        ),
        "model": _build_trend_dimension(
            daily_rows, "model", scope, channel_map, bucket_meta, qpu, hourly=hourly,
            deleted_models=deleted_models,
        ),
    }

    return {
        "generated_at": current,
        "timezone_offset": tz_offset,
        "quota_per_unit": qpu,
        "currency": "CNY",
        "range": _public_range(rng),
        "filters": _filters_meta(db, ctx["base"], ctx["base_map"]),
        "summary": summary,
        "trends": trends,
        "employees": employees,
        "attention": attention,
    }


def _build_trend_dimension(
    rows: List[Dict[str, Any]],
    dimension: str,
    scope_users: List[Dict[str, Any]],
    channel_map: Dict[int, Dict[str, Any]],
    bucket_meta: List[Tuple[str, str, str]],
    quota_per_unit: int,
    hourly: bool = False,
    deleted_models: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Build one trend dimension for the prepared bucket list.

    ``bucket_meta`` is a list of ``(key, date, label)``: keys are local dates
    for multi-day ranges and ``"00"``..``"23"`` for a single local day.
    """
    user_map = _user_map(scope_users)
    labels: Dict[str, str] = {}
    totals: Dict[str, Dict[str, Any]] = {}

    def key_and_label(row: Dict[str, Any]) -> Tuple[str, str]:
        if dimension == "employee":
            uid = int(row["uid"])
            user = user_map.get(uid)
            if user is not None:
                label = _display_name(user)
            else:
                label = "成员 #%d%s" % (uid, tombstones.DELETED_MARK)
            return str(uid), label
        if dimension == "channel":
            cid = int(row["cid"] or 0)
            ch = channel_map.get(cid)
            if ch is not None:
                return str(cid), str(ch["name"])
            if cid == 0:
                return "0", "未记录渠道"
            return str(cid), "渠道 #%d%s" % (cid, tombstones.DELETED_MARK)
        model = str(row.get("model") or "")
        key = model or "未知模型"
        label = key + tombstones.DELETED_MARK if (deleted_models and key in deleted_models) else key
        return key, label

    for row in rows:
        key, label = key_and_label(row)
        labels[key] = label
        bucket = totals.setdefault(key, {"spend_q": 0, "calls": 0, "tokens": 0})
        bucket["spend_q"] += int(row.get("spend_q") or 0)
        bucket["calls"] += int(row.get("calls") or 0)
        bucket["tokens"] += int(row.get("tokens") or 0)

    ordered = sorted(
        totals.keys(),
        key=lambda k: (-totals[k]["spend_q"], -totals[k]["calls"], -totals[k]["tokens"], labels.get(k, k)),
    )
    top_keys = ordered[:7]
    rest_keys = ordered[7:]
    key_map: Dict[str, str] = {k: k for k in top_keys}
    for k in rest_keys:
        key_map[k] = "other"

    series: List[Dict[str, Any]] = []
    for idx, key in enumerate(top_keys):
        t = totals[key]
        series.append({
            "key": key,
            "label": labels.get(key, key),
            "color": idx,
            "is_other": False,
            "total": {
                "spend": _yuan(t["spend_q"], quota_per_unit),
                "calls": t["calls"],
                "tokens": t["tokens"],
            },
        })
    if rest_keys:
        other = {"spend_q": 0, "calls": 0, "tokens": 0}
        children: List[Dict[str, Any]] = []
        for key in rest_keys:
            other["spend_q"] += totals[key]["spend_q"]
            other["calls"] += totals[key]["calls"]
            other["tokens"] += totals[key]["tokens"]
            children.append({
                "key": key,
                "label": labels.get(key, key),
                "total": {
                    "spend": _yuan(totals[key]["spend_q"], quota_per_unit),
                    "calls": totals[key]["calls"],
                    "tokens": totals[key]["tokens"],
                },
            })
        series.append({
            "key": "other",
            "label": "其他",
            "color": -1,
            "is_other": True,
            # v1.5.1: make the folded group explainable/inspectable.  `count` is
            # the number of entities folded into "其他"; `children` lists each
            # one (same order as the Top-N ranking: spend desc, calls, tokens,
            # label) so the dashboard can show a breakdown on click.
            "count": len(rest_keys),
            "children": children,
            "total": {
                "spend": _yuan(other["spend_q"], quota_per_unit),
                "calls": other["calls"],
                "tokens": other["tokens"],
            },
        })

    # Per-bucket accumulators after folding into top-N + other.
    bucket_series: Dict[str, Dict[str, Dict[str, float]]] = {
        key: {} for key, _date, _label in bucket_meta
    }
    for row in rows:
        key, _label = key_and_label(row)
        out_key = key_map.get(key, "other")
        d = str(row["d"])
        if hourly:
            d = d.zfill(2)
        target = bucket_series.setdefault(d, {})
        acc = target.setdefault(out_key, {"spend_q": 0, "calls": 0, "tokens": 0})
        acc["spend_q"] += int(row.get("spend_q") or 0)
        acc["calls"] += int(row.get("calls") or 0)
        acc["tokens"] += int(row.get("tokens") or 0)

    buckets: List[Dict[str, Any]] = []
    for bucket_key, date_str, bucket_label in bucket_meta:
        values: Dict[str, Dict[str, Any]] = {}
        total_acc = {"spend_q": 0, "calls": 0, "tokens": 0}
        for out_key, acc in bucket_series.get(bucket_key, {}).items():
            if acc["spend_q"] == 0 and acc["calls"] == 0 and acc["tokens"] == 0:
                continue
            values[out_key] = {
                "spend": _yuan(acc["spend_q"], quota_per_unit),
                "calls": int(acc["calls"]),
                "tokens": int(acc["tokens"]),
            }
            total_acc["spend_q"] += acc["spend_q"]
            total_acc["calls"] += acc["calls"]
            total_acc["tokens"] += acc["tokens"]
        buckets.append({
            "date": date_str,
            "label": bucket_label,
            "total": {
                "spend": _yuan(total_acc["spend_q"], quota_per_unit),
                "calls": int(total_acc["calls"]),
                "tokens": int(total_acc["tokens"]),
            },
            "values": values,
        })

    return {
        "dimension": dimension,
        "granularity": "hour" if hourly else "day",
        "series": series,
        "buckets": buckets,
    }


def _filters_meta(
    db: Database,
    base: List[Dict[str, Any]],
    base_map: Dict[int, Dict[str, Any]],
) -> Dict[str, Any]:
    employees = [
        {
            "id": int(u["id"]),
            "username": u.get("username") or "",
            "display_name": _display_name(u),
            "deleted": bool(u.get("_deleted") or u.get("deleted")),
        }
        for u in base
    ]
    tokens: List[Dict[str, Any]] = []
    base_ids = [int(u["id"]) for u in base]
    if base_ids:
        rows = db.query(
            "SELECT t.*, u.username AS employee_username FROM tokens t "
            "JOIN users u ON u.id = t.user_id WHERE t.user_id IN (%s) "
            "ORDER BY u.id, t.id" % _uid_list_placeholders(base_ids),
            base_ids,
        )
        for t in rows:
            emp = base_map.get(int(t["user_id"]), {})
            tokens.append({
                "id": int(t["id"]),
                "user_id": int(t["user_id"]),
                "name": t.get("name") or "",
                "masked_key": mask_key(t.get("key") or ""),
                "employee_name": _display_name(emp),
                "employee_username": t.get("employee_username") or emp.get("username") or "",
                "deleted": False,
            })
    # Deleted API keys keep their usage history filterable; the tombstone
    # supplies the original name + masked key.
    token_tomb = _deleted_entity_map(db, tombstones.TOKEN)
    if token_tomb:
        employee_tomb = _deleted_entity_map(db, tombstones.EMPLOYEE)
        live_users = {
            int(u["id"]): u
            for u in db.query("SELECT id, username, display_name FROM users")
        }
        for tid, tomb in sorted(token_tomb.items()):
            owner = int(tomb.get("parent_id") or 0)
            if owner not in base_map or not _has_logs_for(db, "token_id", tid):
                continue
            emp = (
                base_map.get(owner)
                or live_users.get(owner)
                or (_ghost_user(owner, employee_tomb.get(owner)) if owner in employee_tomb else None)
            )
            raw_name = str(tomb.get("name") or "").strip() or ("API Key #%d" % tid)
            tokens.append({
                "id": tid,
                "user_id": owner,
                "name": raw_name + tombstones.DELETED_MARK,
                "masked_key": tomb.get("extra") or "",
                "employee_name": _display_name(emp) if emp else ("成员 #%d%s" % (owner, tombstones.DELETED_MARK)),
                "employee_username": (emp or {}).get("username") or "",
                "deleted": True,
            })
    channels = [
        {"id": int(c["id"]), "name": c["name"], "provider": c.get("provider") or ""}
        for c in db.query("SELECT id, name, provider FROM channels ORDER BY id")
    ]
    for cid, tomb in sorted(_deleted_entity_map(db, tombstones.CHANNEL).items()):
        if not _has_logs_for(db, "channel_id", cid):
            continue
        raw_name = str(tomb.get("name") or "").strip() or ("渠道 #%d" % cid)
        channels.append({
            "id": cid,
            "name": raw_name + tombstones.DELETED_MARK,
            "provider": tomb.get("extra") or "",
            "deleted": True,
        })
    model_names: Set[str] = set()
    for row in db.query("SELECT model_name FROM models ORDER BY id"):
        if row.get("model_name"):
            model_names.add(str(row["model_name"]))
    for name in _log_model_names(db):
        model_names.add(name)
    deleted_models = _deleted_model_names(db)
    models_list = [
        {"name": name, "deleted": name in deleted_models}
        for name in sorted(model_names)
    ]
    return {
        "employees": employees,
        "tokens": tokens,
        "channels": channels,
        "models": models_list,
    }


# ---------------------------------------------------------------------------
# Employee detail
# ---------------------------------------------------------------------------

def get_employee_usage(
    db: Database, employee_id: int, params: Dict[str, Any], now: Optional[int] = None
) -> Dict[str, Any]:
    # Deleted employees with history are still drillable from the dashboard;
    # their usage is read-only and marked as deleted.
    user = _user_for_analytics(db, int(employee_id))
    if user is None:
        raise NotFoundError("成员不存在")
    rng = resolve_range(db, params, now=now, default_days=30, max_days=MAX_DASHBOARD_DAYS)
    tz_offset = rng["tz_offset"]
    qpu = get_quota_per_unit(db)
    current = int(now) if now else now_ts()
    granularity = rng["granularity"]
    hourly = granularity == "hour"
    today = rng["today"]
    today_start = date_to_start_ts(today, tz_offset)
    today_end = date_to_start_ts(add_days(today, 1), tz_offset)
    uid = int(user["id"])

    budget = get_budget_state(db, uid, now=current, tz_offset=tz_offset)
    limit_q = int(budget.get("limit") or 0)
    live_boundary = _today_window_start(today_start, budget)
    today_row = db.query_one(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(quota), 0) AS spend_q, "
        "COALESCE(SUM(prompt_tokens + completion_tokens + cache_read_tokens), 0) AS tokens "
        "FROM logs WHERE user_id=? AND created_at>=? AND created_at<?",
        (uid, live_boundary, today_end),
    ) or {"calls": 0, "spend_q": 0, "tokens": 0}
    today_q = int(today_row.get("spend_q") or 0)
    pct = round(float(today_q) / float(limit_q) * 100.0, 2) if limit_q > 0 else 0.0
    if int(user.get("status") or 0) != 1:
        budget_status = "disabled"
    elif not budget.get("has_subscription") or limit_q <= 0:
        budget_status = "no_budget"
    elif today_q >= limit_q:
        budget_status = "over"
    elif today_q * 100 >= limit_q * 80:
        budget_status = "warning"
    else:
        budget_status = "normal"

    employee = {
        "id": uid,
        "username": user.get("username") or "",
        "display_name": _display_name(user),
        "status": int(user.get("status") or 0),
        "role": int(user.get("role") or 0),
        "is_admin": int(user.get("role") or 0) >= 100,
        "email": user.get("email") or "",
        "note": user.get("note") or "",
        "created_at": int(user.get("created_at") or 0),
        "last_login_at": user.get("last_login_at"),
        "daily_limit": _yuan(limit_q, qpu),
        "today_spend": _yuan(today_q, qpu),
        "today_quota": today_q,
        "today_calls": int(today_row.get("calls") or 0),
        "today_tokens": int(today_row.get("tokens") or 0),
        "remaining_today": _yuan(max(0, limit_q - today_q), qpu),
        "budget_pct": pct,
        "budget_status": budget_status,
        "deleted": bool(user.get("_deleted") or user.get("deleted")),
    }

    start_ts, end_ts = rng["start_ts"], rng["end_ts"]
    agg = db.query_one(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(CASE WHEN status=1 THEN 1 ELSE 0 END),0) AS success_calls, "
        "COALESCE(SUM(quota),0) AS spend_q, COALESCE(SUM(prompt_tokens),0) AS prompt_tokens, "
        "COALESCE(SUM(completion_tokens),0) AS completion_tokens, "
        "COALESCE(SUM(cache_read_tokens),0) AS cache_read_tokens, "
        "COALESCE(SUM(use_time),0) AS use_time_sum, "
        "COALESCE(SUM(CASE WHEN first_token_ms > 0 THEN first_token_ms ELSE 0 END),0) AS ftm_sum, "
        "COALESCE(SUM(CASE WHEN first_token_ms > 0 THEN 1 ELSE 0 END),0) AS ftm_cnt "
        "FROM logs WHERE user_id=? AND created_at>=? AND created_at<?",
        (uid, start_ts, end_ts),
    ) or {}
    calls = int(agg.get("calls") or 0)
    success_calls = int(agg.get("success_calls") or 0)
    prompt_tokens = int(agg.get("prompt_tokens") or 0)
    completion_tokens = int(agg.get("completion_tokens") or 0)
    cache_read_tokens = int(agg.get("cache_read_tokens") or 0)
    total_tokens = prompt_tokens + completion_tokens + cache_read_tokens

    time_expr = (
        "strftime('%H', created_at, 'unixepoch', ?)"
        if hourly
        else "date(created_at, 'unixepoch', ?)"
    )
    daily = db.query(
        "SELECT " + time_expr + " AS d, COUNT(*) AS calls, "
        "COALESCE(SUM(CASE WHEN status=1 THEN 1 ELSE 0 END),0) AS success_calls, "
        "COALESCE(SUM(quota),0) AS spend_q, "
        "COALESCE(SUM(prompt_tokens + completion_tokens + cache_read_tokens),0) AS tokens "
        "FROM logs WHERE user_id=? AND created_at>=? AND created_at<? GROUP BY d",
        (_tz_modifier(tz_offset), uid, start_ts, end_ts),
    )
    daily_map = {str(r["d"]): r for r in daily}
    day_list = list(iter_days(rng["start"], rng["end"]))
    if hourly:
        bucket_meta: List[Tuple[str, str, str]] = [
            ("%02d" % h, "%s %02d:00" % (rng["start_str"], h), "%02d:00" % h)
            for h in range(24)
        ]
    else:
        bucket_meta = [
            (format_date(d), format_date(d), "%02d/%02d" % (d.month, d.day))
            for d in day_list
        ]
    buckets = []
    total_bucket_spend_q = 0
    for bucket_key, date_str, bucket_label in bucket_meta:
        r = daily_map.get(bucket_key, {})
        spend_q = int(r.get("spend_q") or 0)
        total_bucket_spend_q += spend_q
        buckets.append({
            "date": date_str,
            "label": bucket_label,
            "spend": _yuan(spend_q, qpu),
            "calls": int(r.get("calls") or 0),
            "tokens": int(r.get("tokens") or 0),
            "success_calls": int(r.get("success_calls") or 0),
        })
    active_buckets = sum(1 for b in buckets if b["calls"] > 0)
    # Keep `active_days` as a day count for compatibility (0/1 on a single
    # day); `active_buckets` is the hourly count when granularity == "hour".
    active_days = (1 if active_buckets > 0 else 0) if hourly else active_buckets

    channel_tomb = _deleted_entity_map(db, tombstones.CHANNEL)
    token_tomb = _deleted_entity_map(db, tombstones.TOKEN)
    deleted_models = _deleted_model_names(db)

    def breakdown_rows(
        rows: List[Dict[str, Any]], label_key: str, kind: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        total_q = sum(int(r.get("spend_q") or 0) for r in rows)
        total_calls = sum(int(r.get("calls") or 0) for r in rows)
        out: List[Dict[str, Any]] = []
        for r in rows:
            key = str(r.get("k") if r.get("k") is not None else "")
            label = str(r.get(label_key) or "").strip()
            if kind == "channel":
                if key in ("", "0"):
                    label = "未记录渠道"
                elif not label:
                    tomb = channel_tomb.get(int(key)) if key.lstrip("-").isdigit() else None
                    label = (str((tomb or {}).get("name") or "").strip() or ("渠道 #%s" % key)) + tombstones.DELETED_MARK
            elif kind == "token":
                if key in ("", "0"):
                    label = "未记录 API Key"
                elif not label:
                    tomb = token_tomb.get(int(key)) if key.lstrip("-").isdigit() else None
                    label = (str((tomb or {}).get("name") or "").strip() or ("API Key #%s" % key)) + tombstones.DELETED_MARK
            elif kind == "model":
                if label in deleted_models:
                    label = label + tombstones.DELETED_MARK
            if not label:
                label = "未知"
            spend_q = int(r.get("spend_q") or 0)
            calls_r = int(r.get("calls") or 0)
            share = round(spend_q / total_q * 100.0, 1) if total_q > 0 else (
                round(calls_r / total_calls * 100.0, 1) if total_calls > 0 else 0.0
            )
            out.append({
                "key": key,
                "label": label,
                "spend": _yuan(spend_q, qpu),
                "calls": calls_r,
                "tokens": int(r.get("tokens") or 0),
                "share": share,
            })
        out.sort(key=lambda r: (-r["spend"], -r["calls"], r["label"]))
        return out

    model_rows = db.query(
        "SELECT model_name AS k, model_name AS label, COUNT(*) AS calls, "
        "COALESCE(SUM(quota),0) AS spend_q, "
        "COALESCE(SUM(prompt_tokens + completion_tokens + cache_read_tokens),0) AS tokens "
        "FROM logs WHERE user_id=? AND created_at>=? AND created_at<? GROUP BY model_name",
        (uid, start_ts, end_ts),
    )
    channel_rows = db.query(
        "SELECT COALESCE(l.channel_id, 0) AS k, COALESCE(c.name, '') AS label, "
        "COUNT(*) AS calls, COALESCE(SUM(l.quota),0) AS spend_q, "
        "COALESCE(SUM(l.prompt_tokens + l.completion_tokens + l.cache_read_tokens),0) AS tokens "
        "FROM logs l LEFT JOIN channels c ON c.id = l.channel_id "
        "WHERE l.user_id=? AND l.created_at>=? AND l.created_at<? GROUP BY k",
        (uid, start_ts, end_ts),
    )
    token_rows = db.query(
        "SELECT COALESCE(l.token_id, 0) AS k, COALESCE(t.name, '') AS label, "
        "COUNT(*) AS calls, COALESCE(SUM(l.quota),0) AS spend_q, "
        "COALESCE(SUM(l.prompt_tokens + l.completion_tokens + l.cache_read_tokens),0) AS tokens "
        "FROM logs l LEFT JOIN tokens t ON t.id = l.token_id "
        "WHERE l.user_id=? AND l.created_at>=? AND l.created_at<? GROUP BY k",
        (uid, start_ts, end_ts),
    )

    recent_where = "l.user_id = ? AND l.created_at >= ? AND l.created_at < ?"
    recent = _query_log_items(db, recent_where, [uid, start_ts, end_ts], limit=10, offset=0)

    summary = {
        "spend": _yuan(agg.get("spend_q") or 0, qpu),
        "calls": calls,
        "success_calls": success_calls,
        "failed_calls": calls - success_calls,
        "success_rate": _rate(success_calls, calls),
        "tokens": total_tokens,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cache_read_tokens": cache_read_tokens,
        "avg_latency_ms": round(float(agg.get("use_time_sum") or 0) / calls * 1000.0) if calls else None,
        "avg_first_token_ms": round(int(agg.get("ftm_sum") or 0) / int(agg.get("ftm_cnt") or 1))
        if int(agg.get("ftm_cnt") or 0)
        else None,
        "active_days": active_days,
        "active_buckets": active_buckets,
    }

    return {
        "employee": employee,
        "range": _public_range(rng),
        "summary": summary,
        "trend": {
            "granularity": granularity,
            "buckets": buckets,
            "totals": {
                "spend": _yuan(total_bucket_spend_q, qpu),
                "calls": calls,
                "tokens": total_tokens,
            },
        },
        "breakdowns": {
            "models": breakdown_rows(model_rows, "label", kind="model"),
            "channels": breakdown_rows(channel_rows, "label", kind="channel"),
            "tokens": breakdown_rows(token_rows, "label", kind="token"),
        },
        "recent_logs": recent,
    }


# ---------------------------------------------------------------------------
# Employee management list
# ---------------------------------------------------------------------------

def get_employees(db: Database, params: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    tz_offset = get_timezone_offset(db)
    current = int(now) if now else now_ts()
    today = ts_to_date(current, tz_offset)
    today_start = date_to_start_ts(today, tz_offset)
    today_end = date_to_start_ts(add_days(today, 1), tz_offset)
    month_start = date_to_start_ts(date(today.year, today.month, 1), tz_offset)

    q = (params.get("q") or "").strip()
    status_raw = str(params.get("status") or "all").strip().lower()
    conds = ["role < 100"]
    query_params: List[Any] = []
    if q:
        conds.append(
            "(username LIKE ? ESCAPE '\\' OR display_name LIKE ? ESCAPE '\\' OR email LIKE ? ESCAPE '\\')"
        )
        pat = _like_pattern(q)
        query_params.extend([pat, pat, pat])
    if status_raw in ("1", "2"):
        conds.append("status = ?")
        query_params.append(int(status_raw))
    users = db.query("SELECT * FROM users WHERE " + " AND ".join(conds) + " ORDER BY id", query_params)
    user_ids = [int(u["id"]) for u in users]

    budgets: Dict[int, Dict[str, Any]] = {}
    if user_ids:
        try:
            budgets = _batch_budget_states(db, user_ids, now=current, tz_offset=tz_offset)
        except Exception:
            logger.exception("employees bulk budget lookup failed; falling back to per-user")
            budgets = {}
        for user in users:
            uid = int(user["id"])
            if uid in budgets:
                continue
            try:
                budgets[uid] = get_budget_state(db, uid, now=current, tz_offset=tz_offset)
            except Exception:
                budgets[uid] = {"has_subscription": False, "limit": 0, "used": 0, "last_reset_at": 0}

    today_map: Dict[int, Dict[str, Any]] = {}
    month_map: Dict[int, Dict[str, Any]] = {}
    last_active: Dict[int, int] = {}
    token_counts: Dict[int, Tuple[int, int]] = {}
    usage_counts: Dict[int, int] = {}
    if user_ids:
        ph = _uid_list_placeholders(user_ids)
        try:
            for row in _batch_today_rows(
                db, user_ids, budgets, today_start, today_end
            ):
                today_map[int(row["uid"])] = row
        except Exception:
            logger.exception("employees bulk today lookup failed; falling back to per-user")
            today_map = {}
            for user in users:
                uid = int(user["id"])
                boundary = _today_window_start(today_start, budgets.get(uid, {}))
                row = db.query_one(
                    "SELECT COUNT(*) AS calls, COALESCE(SUM(quota),0) AS spend_q, "
                    "COALESCE(SUM(prompt_tokens + completion_tokens + cache_read_tokens),0) AS tokens "
                    "FROM logs WHERE user_id=? AND created_at>=? AND created_at<?",
                    (uid, boundary, today_end),
                )
                if row and int(row.get("calls") or 0) > 0:
                    today_map[uid] = row
        for row in db.query(
            "SELECT user_id AS uid, COUNT(*) AS calls, COALESCE(SUM(quota),0) AS spend_q "
            "FROM logs WHERE user_id IN (%s) AND created_at>=? AND created_at<? GROUP BY user_id" % ph,
            user_ids + [month_start, today_end],
        ):
            month_map[int(row["uid"])] = row
        last_active = _last_active_by_user(db, user_ids)
        for row in db.query(
            "SELECT u.id AS uid, EXISTS(SELECT 1 FROM logs l WHERE l.user_id = u.id) AS has_usage "
            "FROM users u WHERE u.id IN (%s)" % ph,
            user_ids,
        ):
            usage_counts[int(row["uid"])] = 1 if row["has_usage"] else 0
        for row in db.query(
            "SELECT user_id AS uid, COUNT(*) AS cnt, COALESCE(SUM(CASE WHEN status=1 THEN 1 ELSE 0 END),0) AS active_cnt "
            "FROM tokens WHERE user_id IN (%s) GROUP BY user_id" % ph,
            user_ids,
        ):
            token_counts[int(row["uid"])] = (int(row["cnt"]), int(row["active_cnt"]))
    items: List[Dict[str, Any]] = []
    for user in users:
        uid = int(user["id"])
        b = budgets.get(uid, {})
        limit_q = int(b.get("limit") or 0)
        used_q = int((today_map.get(uid) or {}).get("spend_q") or 0)
        pct = round(float(used_q) / float(limit_q) * 100.0, 2) if limit_q > 0 else 0.0
        if int(user.get("status") or 0) != 1:
            bstatus = "disabled"
        elif not b.get("has_subscription") or limit_q <= 0:
            bstatus = "no_budget"
        elif used_q >= limit_q:
            bstatus = "over"
        elif used_q * 100 >= limit_q * 80:
            bstatus = "warning"
        else:
            bstatus = "normal"
        tc, atc = token_counts.get(uid, (0, 0))
        items.append({
            "id": uid,
            "username": user.get("username") or "",
            "display_name": _display_name(user),
            "email": user.get("email") or "",
            "note": user.get("note") or "",
            "role": int(user.get("role") or 0),
            "status": int(user.get("status") or 0),
            "daily_limit": _yuan(limit_q, get_quota_per_unit(db)),
            "today_spend": _yuan(used_q, get_quota_per_unit(db)),
            "budget_pct": pct,
            "budget_status": bstatus,
            "today_calls": int((today_map.get(uid) or {}).get("calls") or 0),
            "month_spend": _yuan((month_map.get(uid) or {}).get("spend_q") or 0, get_quota_per_unit(db)),
            "month_calls": int((month_map.get(uid) or {}).get("calls") or 0),
            "token_count": tc,
            "active_token_count": atc,
            "has_usage": usage_counts.get(uid, 0) > 0,
            "last_active_at": last_active.get(uid),
            "created_at": int(user.get("created_at") or 0),
            "last_login_at": user.get("last_login_at"),
        })
    return {"items": items, "total": len(items)}


# ---------------------------------------------------------------------------
# Logs
# ---------------------------------------------------------------------------

def _parse_log_params(db: Database, params: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    rng = resolve_range(db, params, now=now, default_days=30, max_days=MAX_LOG_DAYS)
    status_raw = str(params.get("status") or "all").strip().lower()
    status: Optional[int] = None
    if status_raw in ("success", "ok", "1"):
        status = 1
    elif status_raw in ("error", "failed", "fail", "0"):
        status = 0
    q = str(params.get("q") or "").strip()
    try:
        page = max(1, int(params.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(params.get("page_size") or 20)
    except (TypeError, ValueError):
        page_size = 20
    page_size = max(10, min(100, page_size))
    return {
        "rng": rng,
        "status": status,
        "q": q,
        "page": page,
        "page_size": page_size,
        "employee_id": _int_or_none(params.get("employee_id")),
        "token_id": _int_or_none(params.get("token_id")),
        "channel_id": _int_or_none(params.get("channel_id")),
        "model": (params.get("model") or "").strip() or None,
    }


def _log_filters_where(parsed: Dict[str, Any], include_range: bool = True) -> Tuple[str, List[Any]]:
    rng = parsed["rng"]
    conds: List[str] = []
    args: List[Any] = []
    if include_range:
        conds.append("l.created_at >= ?")
        conds.append("l.created_at < ?")
        args.extend([rng["start_ts"], rng["end_ts"]])
    if parsed["employee_id"] is not None:
        conds.append("l.user_id = ?")
        args.append(parsed["employee_id"])
    if parsed["token_id"] is not None:
        conds.append("l.token_id = ?")
        args.append(parsed["token_id"])
    if parsed["channel_id"] is not None:
        conds.append("l.channel_id = ?")
        args.append(parsed["channel_id"])
    if parsed["model"]:
        conds.append("l.model_name = ?")
        args.append(parsed["model"])
    if parsed["status"] is not None:
        conds.append("l.status = ?")
        args.append(parsed["status"])
    if parsed["q"]:
        pat = _like_pattern(parsed["q"])
        # Live names come from the joins; deleted employees / API keys /
        # channels are found through their tombstones so old records stay
        # searchable after the entity was removed.
        conds.append(
            "(u.username LIKE ? ESCAPE '\\' OR u.display_name LIKE ? ESCAPE '\\' "
            "OR t.name LIKE ? ESCAPE '\\' OR c.name LIKE ? ESCAPE '\\' "
            "OR l.model_name LIKE ? ESCAPE '\\' OR l.upstream_model LIKE ? ESCAPE '\\' "
            "OR l.request_id LIKE ? ESCAPE '\\' OR l.error_message LIKE ? ESCAPE '\\' "
            "OR EXISTS (SELECT 1 FROM deleted_entities de WHERE de.entity_type='employee' "
            "AND de.entity_id=l.user_id AND (de.name LIKE ? ESCAPE '\\' OR de.extra LIKE ? ESCAPE '\\')) "
            "OR EXISTS (SELECT 1 FROM deleted_entities de WHERE de.entity_type='token' "
            "AND de.entity_id=l.token_id AND (de.name LIKE ? ESCAPE '\\' OR de.extra LIKE ? ESCAPE '\\')) "
            "OR EXISTS (SELECT 1 FROM deleted_entities de WHERE de.entity_type='channel' "
            "AND de.entity_id=l.channel_id AND de.name LIKE ? ESCAPE '\\'))"
        )
        args.extend([pat] * 13)
    return (" AND ".join(conds) if conds else "1=1"), args


def _log_labels(row: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve employee / token / channel labels for a log row.

    Live rows use the joined names.  A hard-deleted entity gives NULL joins;
    the tombstone snapshot then supplies the original name and the label gets
    a “（已删除）” suffix (unknown history falls back to "成员 #12（已删除）").
    """
    uid = row.get("user_id")
    tid = row.get("token_id")
    cid = row.get("channel_id")

    if row.get("employee_username") is not None:
        employee_name = str(row.get("employee_name") or row.get("employee_username") or "未知成员")
        employee_username = str(row.get("employee_username") or "")
        employee_deleted = False
    elif uid is not None:
        base = str(row.get("deleted_employee_name") or "").strip() or ("成员 #%s" % uid)
        employee_name = base + tombstones.DELETED_MARK
        employee_username = str(row.get("deleted_employee_username") or "")
        employee_deleted = True
    else:
        employee_name, employee_username, employee_deleted = "未知成员", "", False

    if tid is None:
        token_name, token_masked_key, token_deleted = "", "", False
    elif row.get("token_name") is not None:
        token_name = str(row.get("token_name") or "")
        raw_key = str(row.get("token_key") or "")
        token_masked_key = mask_key(raw_key) if raw_key else ""
        token_deleted = False
    else:
        base = str(row.get("deleted_token_name") or "").strip() or ("API Key #%s" % tid)
        token_name = base + tombstones.DELETED_MARK
        token_masked_key = str(row.get("deleted_token_key") or "")
        token_deleted = True

    if cid is None:
        channel_name, channel_deleted = "", False
    elif row.get("channel_name") is not None:
        channel_name, channel_deleted = str(row.get("channel_name") or ""), False
    else:
        base = str(row.get("deleted_channel_name") or "").strip() or ("渠道 #%s" % cid)
        channel_name, channel_deleted = base + tombstones.DELETED_MARK, True

    return {
        "employee_name": employee_name,
        "employee_username": employee_username,
        "employee_deleted": employee_deleted,
        "token_name": token_name,
        "token_masked_key": token_masked_key,
        "token_deleted": token_deleted,
        "channel_name": channel_name,
        "channel_deleted": channel_deleted,
    }


def _serialize_log_row(
    row: Dict[str, Any], quota_per_unit: int, deleted_models: Optional[Set[str]] = None
) -> Dict[str, Any]:
    use_time = float(row.get("use_time") or 0)
    quota = int(row.get("quota") or 0)
    prompt_tokens = int(row.get("prompt_tokens") or 0)
    completion_tokens = int(row.get("completion_tokens") or 0)
    cache_read = int(row.get("cache_read_tokens") or 0)
    first_token_ms = row.get("first_token_ms")
    labels = _log_labels(row)
    model_name = row.get("model_name") or ""
    model_deleted = bool(model_name and deleted_models and model_name in deleted_models)
    return {
        "id": int(row["id"]),
        "created_at": int(row["created_at"]),
        "employee_id": int(row["user_id"]) if row.get("user_id") is not None else None,
        "employee_username": labels["employee_username"],
        "employee_name": labels["employee_name"],
        "employee_deleted": labels["employee_deleted"],
        "token_id": row.get("token_id"),
        "token_name": labels["token_name"],
        "token_masked_key": labels["token_masked_key"],
        "token_deleted": labels["token_deleted"],
        "channel_id": row.get("channel_id"),
        "channel_name": labels["channel_name"],
        "channel_deleted": labels["channel_deleted"],
        "model_name": model_name,
        "model_deleted": model_deleted,
        "upstream_model": row.get("upstream_model") or "",
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": int(row.get("cache_creation_tokens") or 0),
        "quota": quota,
        "spend": round(float(quota) / float(quota_per_unit), 6),
        "use_time": round(use_time, 3),
        "latency_ms": round(use_time * 1000.0) if use_time else 0,
        "first_token_ms": int(first_token_ms) if first_token_ms is not None else None,
        "status": int(row.get("status") or 0),
        "error_code": row.get("error_code") or "",
        "error_message": row.get("error_message") or "",
        "endpoint": row.get("endpoint") or "",
        "stream": int(row.get("stream") or 0),
        "tier": row.get("tier") or "",
        "request_id": row.get("request_id") or "",
        "tokens": prompt_tokens + completion_tokens + cache_read,
    }


def _log_select() -> str:
    return (
        "SELECT l.*, u.username AS employee_username, "
        "COALESCE(NULLIF(u.display_name, ''), u.username) AS employee_name, "
        "t.name AS token_name, t.key AS token_key, c.name AS channel_name, "
        "de_u.name AS deleted_employee_name, de_u.extra AS deleted_employee_username, "
        "de_t.name AS deleted_token_name, de_t.extra AS deleted_token_key, "
        "de_c.name AS deleted_channel_name "
        "FROM logs l LEFT JOIN users u ON u.id = l.user_id "
        "LEFT JOIN tokens t ON t.id = l.token_id "
        "LEFT JOIN channels c ON c.id = l.channel_id "
        "LEFT JOIN deleted_entities de_u ON de_u.entity_type='employee' AND de_u.entity_id = l.user_id "
        "LEFT JOIN deleted_entities de_t ON de_t.entity_type='token' AND de_t.entity_id = l.token_id "
        "LEFT JOIN deleted_entities de_c ON de_c.entity_type='channel' AND de_c.entity_id = l.channel_id "
    )


def _query_log_items(
    db: Database, where: str, args: Sequence[Any], limit: int, offset: int
) -> List[Dict[str, Any]]:
    qpu = get_quota_per_unit(db)
    deleted_models = _deleted_model_names(db)
    rows = db.query(
        _log_select() + "WHERE " + where + " ORDER BY l.created_at DESC, l.id DESC LIMIT ? OFFSET ?",
        list(args) + [int(limit), int(offset)],
    )
    return [_serialize_log_row(r, qpu, deleted_models) for r in rows]


def _logs_filter_meta(db: Database) -> Dict[str, Any]:
    employees = [
        {"id": int(u["id"]), "username": u.get("username") or "", "display_name": _display_name(u),
         "deleted": False}
        for u in db.query("SELECT * FROM users WHERE role < 100 ORDER BY id")
    ]
    known_ids = {int(e["id"]) for e in employees}
    employee_tomb = _deleted_entity_map(db, tombstones.EMPLOYEE)
    for eid, tomb in sorted(employee_tomb.items()):
        if eid in known_ids or not _has_logs_for(db, "user_id", eid):
            continue
        ghost = _ghost_user(eid, tomb)
        employees.append({
            "id": eid,
            "username": ghost["username"],
            "display_name": ghost["display_name"],
            "deleted": True,
        })
    all_users = {
        int(u["id"]): u
        for u in db.query("SELECT id, username, display_name FROM users")
    }
    tokens = []
    for row in db.query(
        "SELECT t.id, t.name, t.user_id, t.key, u.username AS employee_username, u.display_name, u.role "
        "FROM tokens t LEFT JOIN users u ON u.id = t.user_id ORDER BY t.user_id, t.id"
    ):
        tokens.append({
            "id": int(row["id"]),
            "label": "%s · %s" % (_display_name(row), mask_key(row.get("key") or "")),
            "deleted": False,
        })
    for tid, tomb in sorted(_deleted_entity_map(db, tombstones.TOKEN).items()):
        if not _has_logs_for(db, "token_id", tid):
            continue
        owner = int(tomb.get("parent_id") or 0)
        emp = all_users.get(owner) or (
            _ghost_user(owner, employee_tomb[owner]) if owner in employee_tomb else None
        )
        emp_name = _display_name(emp) if emp is not None else ("成员 #%d%s" % (owner, tombstones.DELETED_MARK))
        raw_name = str(tomb.get("name") or "").strip() or ("API Key #%d" % tid)
        label = "%s · %s%s" % (emp_name, raw_name, tombstones.DELETED_MARK)
        masked = str(tomb.get("extra") or "")
        if masked:
            label += " · " + masked
        tokens.append({"id": tid, "label": label, "deleted": True})
    channels = [
        {"id": int(c["id"]), "name": c["name"], "deleted": False}
        for c in db.query("SELECT id, name FROM channels ORDER BY id")
    ]
    for cid, tomb in sorted(_deleted_entity_map(db, tombstones.CHANNEL).items()):
        if not _has_logs_for(db, "channel_id", cid):
            continue
        raw_name = str(tomb.get("name") or "").strip() or ("渠道 #%d" % cid)
        channels.append({"id": cid, "name": raw_name + tombstones.DELETED_MARK, "deleted": True})
    model_names: Set[str] = set()
    for name in _log_model_names(db):
        model_names.add(name)
    deleted_models = _deleted_model_names(db)
    return {
        "employees": employees,
        "tokens": tokens,
        "channels": channels,
        "models": [{"name": m, "deleted": m in deleted_models} for m in sorted(model_names)],
    }


def get_logs(db: Database, params: Dict[str, Any], now: Optional[int] = None) -> Dict[str, Any]:
    parsed = _parse_log_params(db, params, now=now)
    qpu = get_quota_per_unit(db)
    where, args = _log_filters_where(parsed)

    total = int(
        db.scalar(
            "SELECT COUNT(*) FROM logs l LEFT JOIN users u ON u.id = l.user_id "
            "LEFT JOIN tokens t ON t.id = l.token_id LEFT JOIN channels c ON c.id = l.channel_id WHERE " + where,
            args,
            default=0,
        )
        or 0
    )
    pages = int(math.ceil(total / float(parsed["page_size"]))) if total else 0
    page = parsed["page"]
    if pages > 0 and page > pages:
        page = pages
    offset = (page - 1) * parsed["page_size"]
    items = _query_log_items(db, where, args, parsed["page_size"], offset) if total else []

    agg = db.query_one(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(CASE WHEN l.status=1 THEN 1 ELSE 0 END),0) AS success_calls, "
        "COALESCE(SUM(l.quota),0) AS spend_q, "
        "COALESCE(SUM(l.prompt_tokens + l.completion_tokens + l.cache_read_tokens),0) AS tokens "
        "FROM logs l LEFT JOIN users u ON u.id = l.user_id "
        "LEFT JOIN tokens t ON t.id = l.token_id LEFT JOIN channels c ON c.id = l.channel_id WHERE " + where,
        args,
    ) or {}
    calls = int(agg.get("calls") or 0)
    success = int(agg.get("success_calls") or 0)
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": parsed["page_size"],
        "pages": pages,
        "summary": {
            "spend": _yuan(agg.get("spend_q") or 0, qpu),
            "calls": calls,
            "tokens": int(agg.get("tokens") or 0),
            "success_rate": _rate(success, calls),
            "failed_calls": calls - success,
        },
        "filters": _logs_filter_meta(db),
    }


# ---------------------------------------------------------------------------
# CSV exports
# ---------------------------------------------------------------------------

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe_cell(value: Any) -> Any:
    """Neutralise spreadsheet formula injection for string cells only.

    Cells starting with = + - @ TAB CR, or with leading whitespace followed by
    one of those characters, get a leading apostrophe so Excel/Calc/WPS treat
    them as text. Numbers and None are passed through unchanged; other strings
    (including ones already starting with an apostrophe) are untouched.
    """
    if not isinstance(value, str) or not value:
        return value
    if value[0] in _CSV_FORMULA_PREFIXES:
        return "'" + value
    stripped = value.lstrip()
    if stripped and stripped[0] in _CSV_FORMULA_PREFIXES:
        return "'" + value
    return value


def _csv_bytes(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> bytes:
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow([_csv_safe_cell(cell) for cell in header])
    for row in rows:
        writer.writerow([_csv_safe_cell(cell) for cell in row])
    return buf.getvalue().encode("utf-8")


def export_dashboard_csv(
    db: Database, params: Dict[str, Any], now: Optional[int] = None
) -> Tuple[bytes, str]:
    ctx = _prepare_dashboard(db, params, now=now)
    rng = ctx["rng"]
    filters = ctx["filters"]
    scope = ctx["scope"]
    tz_offset = ctx["tz_offset"]
    qpu = ctx["qpu"]
    user_map = _user_map(scope)
    scope_ids = [int(u["id"]) for u in scope]
    where, where_params = _log_where(
        scope_ids, rng["start_ts"], rng["end_ts"],
        token_id=filters["token_id"], channel_id=filters["channel_id"], model=filters["model"],
    )
    daily: List[Dict[str, Any]] = []
    if where is not None:
        daily = db.query(
            "SELECT l.user_id AS uid, date(l.created_at, 'unixepoch', ?) AS d, COUNT(*) AS calls, "
            "COALESCE(SUM(CASE WHEN l.status=1 THEN 1 ELSE 0 END),0) AS success_calls, "
            "COALESCE(SUM(l.quota),0) AS spend_q, COALESCE(SUM(l.prompt_tokens),0) AS prompt_tokens, "
            "COALESCE(SUM(l.completion_tokens),0) AS completion_tokens, "
            "COALESCE(SUM(l.cache_read_tokens),0) AS cache_read_tokens "
            "FROM logs l WHERE " + where + " GROUP BY l.user_id, d",
            [_tz_modifier(tz_offset)] + where_params,
        )
    index: Dict[Tuple[str, int], Dict[str, Any]] = {}
    for row in daily:
        index[(str(row["d"]), int(row["uid"]))] = row

    sorted_users = sorted(scope, key=lambda u: (_display_name(u), int(u["id"])))
    header = [
        "日期", "成员", "用户名", "消费(CNY)", "调用次数", "成功次数",
        "输入Tokens", "输出Tokens", "缓存命中Tokens", "Tokens合计",
    ]
    rows: List[List[Any]] = []
    for d in iter_days(rng["start"], rng["end"]):
        ds = format_date(d)
        for user in sorted_users:
            uid = int(user["id"])
            r = index.get((ds, uid), {})
            prompt = int(r.get("prompt_tokens") or 0)
            completion = int(r.get("completion_tokens") or 0)
            cache = int(r.get("cache_read_tokens") or 0)
            rows.append([
                ds,
                _display_name(user),
                user.get("username") or "",
                "%.4f" % _yuan(r.get("spend_q") or 0, qpu),
                int(r.get("calls") or 0),
                int(r.get("success_calls") or 0),
                prompt,
                completion,
                cache,
                prompt + completion + cache,
            ])
    filename = "myapi-usage-%s_%s.csv" % (rng["start_str"], rng["end_str"])
    return _csv_bytes(header, rows), filename


def export_logs_csv(
    db: Database, params: Dict[str, Any], now: Optional[int] = None
) -> Tuple[bytes, str]:
    parsed = _parse_log_params(db, params, now=now)
    qpu = get_quota_per_unit(db)
    tz_offset = parsed["rng"]["tz_offset"]
    where, args = _log_filters_where(parsed)
    rows = db.query(
        _log_select() + "WHERE " + where + " ORDER BY l.created_at DESC, l.id DESC LIMIT ?",
        list(args) + [MAX_EXPORT_ROWS],
    )
    header = [
        "时间", "成员", "用户名", "API Key", "模型", "上游模型", "渠道", "状态",
        "输入Tokens", "输出Tokens", "缓存命中Tokens", "消费(CNY)", "耗时(秒)",
        "首字(ms)", "计费时段", "错误信息", "请求ID",
    ]
    deleted_models = _deleted_model_names(db)
    out_rows: List[List[Any]] = []
    for r in rows:
        labels = _log_labels(r)
        model_name = r.get("model_name") or ""
        out_rows.append([
            format_local(int(r["created_at"]), tz_offset, "%Y-%m-%d %H:%M:%S"),
            labels["employee_name"] or labels["employee_username"] or "",
            labels["employee_username"] or "",
            labels["token_masked_key"],
            model_name + (tombstones.DELETED_MARK if model_name in deleted_models else ""),
            r.get("upstream_model") or "",
            labels["channel_name"] or "",
            "成功" if int(r.get("status") or 0) == 1 else "失败",
            int(r.get("prompt_tokens") or 0),
            int(r.get("completion_tokens") or 0),
            int(r.get("cache_read_tokens") or 0),
            "%.4f" % _yuan(r.get("quota") or 0, qpu),
            "%.3f" % float(r.get("use_time") or 0),
            int(r.get("first_token_ms") or 0) if r.get("first_token_ms") is not None else "",
            r.get("tier") or "",
            r.get("error_message") or "",
            r.get("request_id") or "",
        ])
    stamp = time.strftime("%Y%m%d-%H%M", time.localtime())
    filename = "myapi-logs-%s.csv" % stamp
    return _csv_bytes(header, out_rows), filename


# ---------------------------------------------------------------------------
# Member usage export (.xlsx, standard library only)
# ---------------------------------------------------------------------------

_XLSX_XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'


def build_member_usage_summary(
    db: Database, params: Dict[str, Any], now: Optional[int] = None
) -> Dict[str, Any]:
    """Per-member usage for the selected range, sorted by spend descending.

    Only members with at least one matching log call (``calls > 0``) appear.
    All ``share`` and ``success_rate`` values (both per row and in ``summary``)
    are 0..1 ratios (for ``0.0%`` spreadsheet formatting or ``* 100`` display).
    """
    ctx = _prepare_dashboard(db, params, now=now)
    rng = ctx["rng"]
    filters = ctx["filters"]
    scope = ctx["scope"]
    tz_offset = ctx["tz_offset"]
    qpu = ctx["qpu"]
    user_map = _user_map(scope)
    scope_ids = [int(u["id"]) for u in scope]
    where, where_params = _log_where(
        scope_ids, rng["start_ts"], rng["end_ts"],
        token_id=filters["token_id"], channel_id=filters["channel_id"], model=filters["model"],
    )
    agg_rows: List[Dict[str, Any]] = []
    if where is not None:
        agg_rows = db.query(
            "SELECT l.user_id AS uid, COUNT(*) AS calls, "
            "COALESCE(SUM(CASE WHEN l.status=1 THEN 1 ELSE 0 END),0) AS success_calls, "
            "COALESCE(SUM(l.quota),0) AS spend_q, COALESCE(SUM(l.prompt_tokens),0) AS prompt_tokens, "
            "COALESCE(SUM(l.completion_tokens),0) AS completion_tokens, "
            "COALESCE(SUM(l.cache_read_tokens),0) AS cache_read_tokens, "
            "MAX(l.created_at) AS last_active_at FROM logs l WHERE " + where + " GROUP BY l.user_id",
            where_params,
        )

    normalized: List[Tuple[int, int, int, int, int, Optional[int]]] = []
    for r in agg_rows:
        calls = int(r.get("calls") or 0)
        if calls <= 0:
            continue
        uid = int(r["uid"])
        spend_q = int(r.get("spend_q") or 0)
        success_calls = int(r.get("success_calls") or 0)
        tokens = (
            int(r.get("prompt_tokens") or 0)
            + int(r.get("completion_tokens") or 0)
            + int(r.get("cache_read_tokens") or 0)
        )
        raw_last = r.get("last_active_at")
        last_ts = int(raw_last) if raw_last is not None else None
        normalized.append((spend_q, calls, success_calls, tokens, uid, last_ts))

    normalized.sort(key=lambda item: (-item[0], -item[1], item[4]))

    total_spend_q = sum(item[0] for item in normalized)
    total_calls = sum(item[1] for item in normalized)
    total_success = sum(item[2] for item in normalized)
    total_tokens = sum(item[3] for item in normalized)

    rows: List[Dict[str, Any]] = []
    for rank, (spend_q, calls, success_calls, tokens, uid, last_ts) in enumerate(normalized, start=1):
        user = user_map.get(uid) or {"id": uid, "username": "", "display_name": ""}
        rows.append({
            "rank": rank,
            "id": uid,
            "display_name": _display_name(user),
            "username": user.get("username") or "",
            "spend": _yuan(spend_q, qpu),
            "share": (spend_q / float(total_spend_q) if total_spend_q > 0 else 0.0),
            "calls": calls,
            "success_calls": success_calls,
            "tokens": tokens,
            "success_rate": (round(success_calls / float(calls), 6) if calls else 0.0),
            "last_active_at": last_ts,
            "last_active_text": (
                format_local(last_ts, tz_offset, "%Y-%m-%d %H:%M:%S") if last_ts else ""
            ),
        })

    return {
        "range": _public_range(rng),
        "timezone_offset": tz_offset,
        "currency": "CNY",
        "count": len(rows),
        "summary": {
            "spend": _yuan(total_spend_q, qpu),
            "share": (1.0 if total_spend_q > 0 else 0.0),
            "calls": total_calls,
            "tokens": total_tokens,
            "success_rate": (round(total_success / float(total_calls), 6) if total_calls else 0.0),
        },
        "rows": rows,
    }


def _xlsx_xml_text(value: Any) -> str:
    """Strip XML 1.0-illegal code points, then escape & < > "."""
    raw = "" if value is None else str(value)
    kept: List[str] = []
    for ch in raw:
        code = ord(ch)
        if (
            code in (0x9, 0xA, 0xD)
            or 0x20 <= code <= 0xD7FF
            or 0xE000 <= code <= 0xFFFD
            or 0x10000 <= code <= 0x10FFFF
        ):
            kept.append(ch)
    return escape("".join(kept), {'"': "&quot;"})


def _xlsx_col_letter(index: int) -> str:
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _xlsx_inline_cell(ref: str, style: int, value: Any) -> str:
    return (
        '<c r="%s" s="%d" t="inlineStr"><is><t xml:space="preserve">%s</t></is></c>'
        % (ref, int(style), _xlsx_xml_text(value))
    )


def _xlsx_number_cell(ref: str, style: int, value: Any) -> str:
    if isinstance(value, int):
        text = str(value)
    else:
        num = float(value or 0)
        if not math.isfinite(num):
            num = 0.0
        text = repr(num)
    return '<c r="%s" s="%d"><v>%s</v></c>' % (ref, int(style), text)


def _xlsx_styles_xml() -> str:
    num_fmts = [
        '<numFmt numFmtId="164" formatCode="#,##0.00"/>',
        '<numFmt numFmtId="165" formatCode="0.0%"/>',
    ]
    font_base = '<color rgb="FF1F2937"/><name val="Calibri"/><family val="2"/>'
    fonts = [
        "<font><sz val=\"11\"/>%s</font>" % font_base,
        '<font><b/><sz val="16"/><color rgb="FF111827"/><name val="Calibri"/><family val="2"/></font>',
        '<font><sz val="10.5"/><color rgb="FF6B7280"/><name val="Calibri"/><family val="2"/></font>',
        '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/><family val="2"/></font>',
        '<font><b/><sz val="11"/><color rgb="FF111827"/><name val="Calibri"/><family val="2"/></font>',
    ]
    fills = [
        '<fill><patternFill patternType="none"/></fill>',
        '<fill><patternFill patternType="gray125"/></fill>',
        '<fill><patternFill patternType="solid"><fgColor rgb="FF2F5BFF"/><bgColor indexed="64"/></patternFill></fill>',
        '<fill><patternFill patternType="solid"><fgColor rgb="FFF8FAFC"/><bgColor indexed="64"/></patternFill></fill>',
        '<fill><patternFill patternType="solid"><fgColor rgb="FFEFF6FF"/><bgColor indexed="64"/></patternFill></fill>',
    ]
    borders = [
        "<border><left/><right/><top/><bottom/><diagonal/></border>",
        '<border><left/><right/><top style="thin"><color rgb="FF94A3B8"/></top><bottom/><diagonal/></border>',
    ]
    cell_style_xfs = [
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>',
    ]

    def xf(
        num_fmt: int = 0,
        font: int = 0,
        fill: int = 0,
        border: int = 0,
        align: str = "",
    ) -> str:
        attrs = 'numFmtId="%d" fontId="%d" fillId="%d" borderId="%d" xfId="0"' % (
            num_fmt, font, fill, border,
        )
        flags = []
        if num_fmt:
            flags.append('applyNumberFormat="1"')
        if font:
            flags.append('applyFont="1"')
        if fill:
            flags.append('applyFill="1"')
        if border:
            flags.append('applyBorder="1"')
        body = ""
        if align:
            flags.append('applyAlignment="1"')
            body = '<alignment horizontal="%s" vertical="center"/>' % align
        return "<xf %s %s>%s</xf>" % (attrs, " ".join(flags), body) if body else "<xf %s %s/>" % (
            attrs, " ".join(flags)
        )

    # Fixed indices (referenced by _xlsx_sheet_xml):
    # 0 default, 1 title, 2 subtitle, 3 header-left, 4 header-right,
    # 5/6 int even/odd, 7/8 text even/odd, 9/10 yuan even/odd, 11/12 pct even/odd,
    # 13 total-text, 14 total-yuan, 15 total-pct, 16 total-int.
    xfs = [
        xf(),                                                   # 0
        xf(font=1, align="left"),                               # 1
        xf(font=2, align="left"),                               # 2
        xf(font=3, fill=2, align="left"),                       # 3
        xf(font=3, fill=2, align="right"),                      # 4
        xf(num_fmt=3, align="right"),                           # 5
        xf(num_fmt=3, fill=3, align="right"),                   # 6
        xf(align="left"),                                       # 7
        xf(fill=3, align="left"),                               # 8
        xf(num_fmt=164, align="right"),                         # 9
        xf(num_fmt=164, fill=3, align="right"),                 # 10
        xf(num_fmt=165, align="right"),                         # 11
        xf(num_fmt=165, fill=3, align="right"),                 # 12
        xf(font=4, fill=4, border=1, align="left"),             # 13
        xf(num_fmt=164, font=4, fill=4, border=1, align="right"),  # 14
        xf(num_fmt=165, font=4, fill=4, border=1, align="right"),  # 15
        xf(num_fmt=3, font=4, fill=4, border=1, align="right"),    # 16
    ]

    return (
        _XLSX_XML_DECL
        + '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        + '<numFmts count="%d">%s</numFmts>' % (len(num_fmts), "".join(num_fmts))
        + '<fonts count="%d">%s</fonts>' % (len(fonts), "".join(fonts))
        + '<fills count="%d">%s</fills>' % (len(fills), "".join(fills))
        + '<borders count="%d">%s</borders>' % (len(borders), "".join(borders))
        + '<cellStyleXfs count="%d">%s</cellStyleXfs>' % (len(cell_style_xfs), "".join(cell_style_xfs))
        + '<cellXfs count="%d">%s</cellXfs>' % (len(xfs), "".join(xfs))
        + '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        + '<dxfs count="0"/>'
        + '<tableStyles count="0" defaultTableStyle="TableStyleMedium2" defaultPivotStyle="PivotStyleLight16"/>'
        + "</styleSheet>"
    )


def _xlsx_sheet_xml(summary_data: Dict[str, Any]) -> str:
    rng = summary_data["range"]
    data_rows = summary_data["rows"]
    count = len(data_rows)
    last_row = count + 5
    filter_end = max(4, 4 + count)

    widths = [8, 24, 18, 16, 12, 14, 18, 12, 22]
    cols_xml = "<cols>" + "".join(
        '<col min="%d" max="%d" width="%d" customWidth="1"/>' % (i, i, w)
        for i, w in enumerate(widths, start=1)
    ) + "</cols>"

    headers = [
        "排名", "成员", "用户名", "消费金额(元)", "消费占比",
        "调用次数", "Tokens 合计", "成功率", "范围内最后调用",
    ]
    header_cells = []
    for idx, title in enumerate(headers, start=1):
        style = 4 if idx in (1, 4, 5, 6, 7, 8) else 3
        header_cells.append(_xlsx_inline_cell("%s4" % _xlsx_col_letter(idx), style, title))

    xml_rows: List[str] = [
        '<row r="1" ht="28" customHeight="1">%s</row>' % _xlsx_inline_cell("A1", 1, "成员用量排行"),
        '<row r="2" ht="20" customHeight="1">%s</row>' % _xlsx_inline_cell(
            "A2", 2,
            "时间范围：%s 至 %s · 仅含有调用记录成员 · 按消费从高到低排序"
            % (rng["start"], rng["end"]),
        ),
        '<row r="3" ht="8" customHeight="1"/>',
        '<row r="4" ht="24" customHeight="1">%s</row>' % "".join(header_cells),
    ]

    for offset, item in enumerate(data_rows):
        row_num = 5 + offset
        odd = offset % 2 == 1
        int_s = 6 if odd else 5
        txt_s = 8 if odd else 7
        yuan_s = 10 if odd else 9
        pct_s = 12 if odd else 11
        cells = [
            _xlsx_number_cell("A%d" % row_num, int_s, int(item["rank"])),
            _xlsx_inline_cell("B%d" % row_num, txt_s, item["display_name"]),
            _xlsx_inline_cell("C%d" % row_num, txt_s, item["username"]),
            _xlsx_number_cell("D%d" % row_num, yuan_s, item["spend"]),
            _xlsx_number_cell("E%d" % row_num, pct_s, item["share"]),
            _xlsx_number_cell("F%d" % row_num, int_s, int(item["calls"])),
            _xlsx_number_cell("G%d" % row_num, int_s, int(item["tokens"])),
            _xlsx_number_cell("H%d" % row_num, pct_s, item["success_rate"]),
            _xlsx_inline_cell("I%d" % row_num, txt_s, item["last_active_text"]),
        ]
        xml_rows.append(
            '<row r="%d" ht="20" customHeight="1">%s</row>' % (row_num, "".join(cells))
        )

    summary = summary_data["summary"]
    total_calls = int(summary["calls"] or 0)
    total_ratio = float(summary.get("success_rate") or 0.0)
    share_total = float(summary.get("share") or 0.0)
    total_cells = [
        '<c r="A%d" s="13"/>' % last_row,
        _xlsx_inline_cell("B%d" % last_row, 13, "合计（%d 人）" % int(summary_data["count"])),
        '<c r="C%d" s="13"/>' % last_row,
        _xlsx_number_cell("D%d" % last_row, 14, summary["spend"]),
        _xlsx_number_cell("E%d" % last_row, 15, share_total),
        _xlsx_number_cell("F%d" % last_row, 16, total_calls),
        _xlsx_number_cell("G%d" % last_row, 16, int(summary["tokens"] or 0)),
        _xlsx_number_cell("H%d" % last_row, 15, total_ratio),
        '<c r="I%d" s="13"/>' % last_row,
    ]
    xml_rows.append(
        '<row r="%d" ht="20" customHeight="1">%s</row>' % (last_row, "".join(total_cells))
    )

    return (
        _XLSX_XML_DECL
        + '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        + '<dimension ref="A1:I%d"/>' % last_row
        + '<sheetViews><sheetView workbookViewId="0">'
        '<pane ySplit="4" topLeftCell="A5" activePane="bottomLeft" state="frozen"/>'
        "</sheetView></sheetViews>"
        + '<sheetFormatPr defaultRowHeight="18"/>'
        + cols_xml
        + "<sheetData>%s</sheetData>" % "".join(xml_rows)
        + '<autoFilter ref="A4:I%d"/>' % filter_end
        + '<mergeCells count="2"><mergeCell ref="A1:I1"/><mergeCell ref="A2:I2"/></mergeCells>'
        + '<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3" footer="0.3"/>'
        + "</worksheet>"
    )


def _xlsx_package_files(sheet_xml: str, styles_xml: str) -> List[Tuple[str, bytes]]:
    content_types = (
        _XLSX_XML_DECL
        + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        "</Types>"
    )
    root_rels = (
        _XLSX_XML_DECL
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook = (
        _XLSX_XML_DECL
        + '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="%s" sheetId="1" r:id="rId1"/></sheets></workbook>' % _xlsx_xml_text("成员用量")
    )
    workbook_rels = (
        _XLSX_XML_DECL
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        "</Relationships>"
    )
    return [
        ("[Content_Types].xml", content_types.encode("utf-8")),
        ("_rels/.rels", root_rels.encode("utf-8")),
        ("xl/workbook.xml", workbook.encode("utf-8")),
        ("xl/_rels/workbook.xml.rels", workbook_rels.encode("utf-8")),
        ("xl/styles.xml", styles_xml.encode("utf-8")),
        ("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8")),
    ]


def export_member_usage_xlsx(
    db: Database, params: Dict[str, Any], now: Optional[int] = None
) -> Tuple[bytes, str]:
    summary_data = build_member_usage_summary(db, params, now=now)
    entries = _xlsx_package_files(
        _xlsx_sheet_xml(summary_data), _xlsx_styles_xml()
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in entries:
            info = zipfile.ZipInfo(filename=name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o600 << 16
            zf.writestr(info, payload)
    rng = summary_data["range"]
    filename = "myapi-member-usage-%s_%s.xlsx" % (rng["start"], rng["end"])
    return buf.getvalue(), filename
