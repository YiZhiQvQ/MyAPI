"""Flexible usage budgets (v1.4.5).

Two scopes of budget rules, each supporting the same three periods:

* ``member`` — a per-user cap (``scope='member'``, ``user_id=<member id>``).
* ``global`` — a site-wide total cap (``scope='global'``, ``user_id=0``).

Periods / windows:

* ``5h`` — rolling window: the last 5 hours ``[now-5h, now]``.
* ``1d`` — local natural day ``[00:00, next 00:00)`` (timezone offset from options).
* ``1m`` — local natural month ``[1st 00:00, next month 1st 00:00)``.

A rule may carry a ``reset_at`` marker set by the admin "reset usage" action:
the effective spend window then starts at ``max(natural_start, reset_at)`` until
the natural window rolls past the marker; the budget limit itself is unchanged.

Spend is computed from immutable ``logs.quota`` rows in the window plus active
in-flight holds from ``quota_reservations`` (same quota units as billing).
Failed calls are included only when they actually charged quota (``quota`` is
what was recorded); the rule is "usage consumed", not "successful calls".

The legacy ``user_subscriptions`` daily-budget system is preserved as a
fallback for databases/members without any flexible rules:

* ``sync_legacy_subscription_rules`` maps existing active daily/monthly
  subscriptions to ``1d``/``1m`` member rules for members that have no rules yet
  (one-time upgrade path; safe to call at every startup / budgets GET).
* Updating a member's rules keeps the legacy daily/monthly subscription amounts
  in sync (``1d``/``1m``); removing the ``1d`` rule zeroes the legacy daily
  subscription so the old daily-cap mod cannot keep enforcing a stale budget.
* ``evaluate_request_budget_conn`` reports ``active=False`` when no applicable
  rules exist at all; the relay then falls back to the legacy subscription gate.

The module is framework-agnostic (no FastAPI imports) so the relay, startup and
admin routes can share it without import cycles.
"""

from __future__ import annotations

import logging
import time
from datetime import date
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .db import Database, get_quota_per_unit, get_timezone_offset
from .timeutil import (
    add_days,
    date_to_start_ts,
    format_local,
    next_period_start_ts,
    now_ts,
    period_start_ts,
    ts_to_date,
)

logger = logging.getLogger("myapi.budgets")

PERIODS: Tuple[str, ...] = ("5h", "1d", "1m")
PERIOD_LABELS: Dict[str, str] = {"5h": "5 小时", "1d": "1 天", "1m": "1 个月"}
ROLLING_SECONDS: Dict[str, int] = {"5h": 5 * 3600}
SCOPE_MEMBER = "member"
SCOPE_GLOBAL = "global"
ADMIN_ROLE_MIN = 100

ERROR_MEMBER_EXHAUSTED = "member_budget_exhausted"
ERROR_GLOBAL_EXHAUSTED = "global_budget_exhausted"


class BudgetError(Exception):
    """Validation / lookup error raised by budget mutators (mapped to 400/404)."""

    def __init__(self, message: str, code: str = "invalid_budget", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = int(status)


# ---------------------------------------------------------------------------
# Time windows
# ---------------------------------------------------------------------------

def period_window(period: str, now: int, tz_offset: int = 8) -> Tuple[int, int]:
    """Return ``(start, end_exclusive)`` for one budget period at ``now``.

    ``5h`` is a rolling window (end is ``now+1`` so logs written at ``now``
    count); ``1d``/``1m`` use local natural boundaries.  Raises ``ValueError``
    for an unsupported period.
    """
    p = str(period or "").strip().lower()
    current = int(now)
    offset = int(tz_offset) if tz_offset is not None else 8
    if p == "5h":
        return current - ROLLING_SECONDS["5h"], current + 1
    if p == "1d":
        start = int(period_start_ts(current, "day", offset))
        return start, start + 86400
    if p == "1m":
        start = int(period_start_ts(current, "month", offset))
        return start, int(next_period_start_ts(current, "month", offset))
    raise ValueError("unsupported budget period: %r" % (period,))


def _effective_window(
    row: Dict[str, Any], now: int, tz_offset: int
) -> Tuple[int, int, int, int]:
    """Return ``(effective_start, end, natural_start, reset_at)``."""
    period = str(row.get("period") or "")
    natural_start, end = period_window(period, now, tz_offset)
    try:
        reset_at = int(row.get("reset_at") or 0)
    except (TypeError, ValueError):
        reset_at = 0
    start = max(natural_start, reset_at) if reset_at > 0 else natural_start
    return start, end, natural_start, reset_at


def _window_note(
    period: str,
    window_start: int,
    window_end: int,
    reset_at: int,
    tz_offset: int,
) -> str:
    if period == "5h":
        base = "滚动近 5 小时"
        if reset_at > 0:
            base += " · 最近重置 %s" % format_local(reset_at, tz_offset, "%m-%d %H:%M")
        return base
    if period == "1d":
        base = "自然日 · 次日 00:00 重置"
    else:
        base = "自然月 · 次月 1 日 00:00 重置"
    if reset_at > 0:
        base += " · 最近重置 %s" % format_local(reset_at, tz_offset, "%m-%d %H:%M")
    return base


# ---------------------------------------------------------------------------
# Low-level reads / aggregation
# ---------------------------------------------------------------------------

def _user_rules(conn: Any, user_id: int) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM budget_rules WHERE scope='member' AND user_id=? ORDER BY id", (int(user_id),)
    ).fetchall()
    return [dict(r) for r in rows]


def _global_rules(conn: Any) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM budget_rules WHERE scope='global' ORDER BY id"
    ).fetchall()
    return [dict(r) for r in rows]


def _get_rules(conn: Any, scope: str, user_id: int) -> List[Dict[str, Any]]:
    if scope == SCOPE_GLOBAL:
        return _global_rules(conn)
    return _user_rules(conn, int(user_id))


def _spend_for(
    conn: Any, scope: str, user_id: int, start: int, end: int
) -> int:
    if start >= end:
        return 0
    try:
        if scope == SCOPE_GLOBAL:
            row = conn.execute(
                "SELECT COALESCE(SUM(quota), 0) FROM logs WHERE created_at>=? AND created_at<?",
                (int(start), int(end)),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COALESCE(SUM(quota), 0) FROM logs WHERE user_id=? AND created_at>=? AND created_at<?",
                (int(user_id), int(start), int(end)),
            ).fetchone()
    except Exception:
        logger.exception("budget spend query failed (scope=%s user=%s)", scope, user_id)
        raise
    try:
        return int(row[0] or 0) if row is not None else 0
    except (TypeError, ValueError, IndexError):
        return 0


def _held_for(conn: Any, scope: str, user_id: int, now: int) -> int:
    """Sum of active in-flight quota holds (0 when the table is not ready yet)."""
    try:
        if scope == SCOPE_GLOBAL:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM quota_reservations WHERE expires_at>?",
                (int(now),),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM quota_reservations WHERE user_id=? AND expires_at>?",
                (int(user_id), int(now)),
            ).fetchone()
    except Exception:
        return 0
    try:
        return int(row[0] or 0) if row is not None else 0
    except (TypeError, ValueError, IndexError):
        return 0


def _yuan(quota: Any, qpu: Any) -> float:
    try:
        return round(float(quota or 0) / float(qpu or 1_000_000), 4)
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def _view_rules(
    conn: Any,
    rows: Sequence[Dict[str, Any]],
    *,
    scope: str,
    user_id: int,
    now: int,
    tz_offset: int,
    qpu: int,
) -> List[Dict[str, Any]]:
    """Evaluate ``rows`` for one (scope,user) on a single connection."""
    held = _held_for(conn, scope, user_id, now)
    out: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        limit = max(0, int(item.get("amount_quota") or 0))
        start, end, natural_start, reset_at = _effective_window(item, now, tz_offset)
        spend = _spend_for(conn, scope, user_id, start, end)
        used = spend + held
        remaining = max(0, limit - used)
        pct = round(float(used) * 100.0 / float(limit), 2) if limit > 0 else 100.0
        if used >= limit:
            status = "exhausted"
        elif limit > 0 and used * 100 >= limit * 80:
            status = "warning"
        else:
            status = "ok"
        period = str(item.get("period") or "")
        out.append(
            {
                "id": int(item.get("id") or 0),
                "scope": scope,
                "user_id": int(user_id),
                "period": period,
                "label": PERIOD_LABELS.get(period, period),
                "amount_quota": limit,
                "amount_yuan": _yuan(limit, qpu),
                "used_quota": int(used),
                "used_yuan": _yuan(used, qpu),
                "spend_quota": int(spend),
                "held_quota": int(held),
                "remaining_quota": int(remaining),
                "remaining_yuan": _yuan(remaining, qpu),
                "used_percent": pct,
                "status": status,
                "reset_at": int(reset_at),
                "window_start": int(start),
                "window_end": int(end),
                "next_reset_at": 0 if period == "5h" else int(end),
                "window_note": _window_note(period, start, end, reset_at, tz_offset),
            }
        )
    return out


def _legacy_fallback_info(
    conn: Any, user_id: int, now: int, qpu: int
) -> Optional[Dict[str, Any]]:
    """Describe the legacy active subscription a member without rules falls back to."""
    try:
        row = conn.execute(
            "SELECT amount_total, quota_reset_period, last_reset_at, next_reset_at, "
            "amount_used FROM user_subscriptions WHERE user_id=? AND status=1 "
            "AND start_time<=? AND (end_time=0 OR end_time>?) ORDER BY id DESC LIMIT 1",
            (int(user_id), int(now), int(now)),
        ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    limit = int(row["amount_total"] or 0)
    if limit <= 0:
        return None
    return {
        "period": str(row["quota_reset_period"] or "day"),
        "amount_quota": limit,
        "amount_yuan": _yuan(limit, qpu),
    }


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------

def get_overview(
    db: Database,
    *,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
    qpu: Optional[int] = None,
) -> Dict[str, Any]:
    """Read-only overview for the budget management page (calls no upstream)."""
    current = int(now) if now is not None else now_ts()
    tz = int(tz_offset) if tz_offset is not None else get_timezone_offset(db)
    unit = int(qpu) if qpu is not None else get_quota_per_unit(db)
    with db.read() as conn:
        # Members (administrators are exempt from member budgets and excluded).
        users = [
            dict(r)
            for r in conn.execute(
                "SELECT id, username, display_name, status, role FROM users "
                "WHERE role < ? ORDER BY id",
                (ADMIN_ROLE_MIN,),
            ).fetchall()
        ]
        global_rows = _global_rules(conn)
        global_view = _view_rules(
            conn, global_rows, scope=SCOPE_GLOBAL, user_id=0,
            now=current, tz_offset=tz, qpu=unit,
        )
        members: List[Dict[str, Any]] = []
        warning_rules = 0
        exhausted_rules = 0
        for r in global_view:
            if r["status"] == "warning":
                warning_rules += 1
            elif r["status"] == "exhausted":
                exhausted_rules += 1
        member_rule_count = 0
        with_rules = 0
        for u in users:
            uid = int(u["id"])
            rows = _user_rules(conn, uid)
            views = _view_rules(
                conn, rows, scope=SCOPE_MEMBER, user_id=uid,
                now=current, tz_offset=tz, qpu=unit,
            )
            by_period: Dict[str, Any] = {p: None for p in PERIODS}
            for v in views:
                if v["period"] in by_period:
                    by_period[v["period"]] = v
                if v["status"] == "warning":
                    warning_rules += 1
                elif v["status"] == "exhausted":
                    exhausted_rules += 1
            has_budget = bool(views)
            if has_budget:
                with_rules += 1
                member_rule_count += len(views)
            statuses = [v["status"] for v in views]
            worst = (
                "exhausted" if "exhausted" in statuses
                else ("warning" if "warning" in statuses else ("ok" if statuses else "none"))
            )
            legacy = None if has_budget else _legacy_fallback_info(conn, uid, current, unit)
            members.append(
                {
                    "id": uid,
                    "username": str(u.get("username") or ""),
                    "display_name": str(u.get("display_name") or u.get("username") or ""),
                    "status": int(u.get("status") or 0),
                    "rules": by_period,
                    "has_budget": has_budget,
                    "worst_status": worst,
                    "legacy_fallback": legacy,
                }
            )
        # Default budget hint (for the "new member default" note).
        try:
            row = conn.execute(
                "SELECT value FROM options WHERE key='default.daily_budget_yuan'"
            ).fetchone()
            default_yuan = float(row[0]) if row and row[0] is not None else 50.0
        except Exception:
            default_yuan = 50.0
    return {
        "ok": True,
        "now": current,
        "timezone_offset": tz,
        "quota_per_unit": unit,
        "periods": [
            {
                "key": "5h",
                "label": PERIOD_LABELS["5h"],
                "short": "5h",
                "kind": "rolling",
                "description": "滚动最近 5 小时",
            },
            {
                "key": "1d",
                "label": PERIOD_LABELS["1d"],
                "short": "1d",
                "kind": "day",
                "description": "本地自然日，每日 00:00 重置",
            },
            {
                "key": "1m",
                "label": PERIOD_LABELS["1m"],
                "short": "1m",
                "kind": "month",
                "description": "本地自然月，每月 1 日 00:00 重置",
            },
        ],
        "global": {
            "has_rules": bool(global_view),
            "rules": global_view,
            "rule_count": len(global_view),
        },
        "members": members,
        "summary": {
            "members": len(members),
            "members_with_budget": with_rules,
            "members_without_budget": len(members) - with_rules,
            "global_rules": len(global_view),
            "member_rules": member_rule_count,
            "total_rules": member_rule_count + len(global_view),
            "warning_rules": warning_rules,
            "exhausted_rules": exhausted_rules,
        },
        "default_budget_yuan": default_yuan,
    }


# ---------------------------------------------------------------------------
# Enforcement (relay)
# ---------------------------------------------------------------------------

def _pick_blocking_rule(views: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    exhausted = [v for v in views if v["status"] == "exhausted"]
    if not exhausted:
        return None
    # Most-consumed rule explains the block best; deterministic by period order.
    order = {p: i for i, p in enumerate(PERIODS)}
    exhausted.sort(key=lambda v: (-float(v["used_percent"]), order.get(v["period"], 99)))
    return exhausted[0]


def evaluate_request_budget_conn(
    conn: Any,
    user_id: int,
    *,
    is_admin: bool = False,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
    qpu: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluate all flexible rules relevant to one request.

    Returns ``{active, allowed, code, rule, available, member_available,
    global_available}``.

    * ``active=False`` means no applicable flexible rules exist; the caller must
      fall back to the legacy subscription gate.
    * Global rules apply to every request (including administrators) and count
      all consumption on the site.  Member rules apply to non-admin members only
      and count that member's consumption.
    * ``available`` is the minimum remaining quota across applicable rules; the
      relay bounds its in-flight hold by it.
    """
    uid = int(user_id)
    current = int(now) if now is not None else now_ts()
    tz = int(tz_offset) if tz_offset is not None else 8
    unit = int(qpu) if qpu is not None else 1_000_000
    with_conn = True
    try:
        global_rows = _global_rules(conn)
        member_rows = [] if is_admin else _user_rules(conn, uid)
    except Exception:
        logger.exception("budget rule lookup failed (user=%s)", uid)
        raise
    if not global_rows and not member_rows:
        return {
            "active": False, "allowed": True, "code": None, "rule": None,
            "available": None, "member_available": None, "global_available": None,
            "has_member_rules": False, "has_global_rules": False,
        }
    has_member_rules = bool(member_rows)
    has_global_rules = bool(global_rows)
    global_views = (
        _view_rules(conn, global_rows, scope=SCOPE_GLOBAL, user_id=0,
                    now=current, tz_offset=tz, qpu=unit)
        if global_rows else []
    )
    member_views = (
        _view_rules(conn, member_rows, scope=SCOPE_MEMBER, user_id=uid,
                    now=current, tz_offset=tz, qpu=unit)
        if member_rows else []
    )
    global_avail = (
        min(max(0, int(v["remaining_quota"])) for v in global_views)
        if global_views else None
    )
    member_avail = (
        min(max(0, int(v["remaining_quota"])) for v in member_views)
        if member_views else None
    )
    available = min(
        [x for x in (global_avail, member_avail) if x is not None] or [0]
    )
    global_block = _pick_blocking_rule(global_views)
    member_block = _pick_blocking_rule(member_views)
    if global_block is not None:
        return {
            "active": True, "allowed": False, "code": ERROR_GLOBAL_EXHAUSTED,
            "rule": global_block, "available": 0,
            "member_available": member_avail, "global_available": global_avail,
            "has_member_rules": has_member_rules, "has_global_rules": has_global_rules,
        }
    if member_block is not None:
        return {
            "active": True, "allowed": False, "code": ERROR_MEMBER_EXHAUSTED,
            "rule": member_block, "available": 0,
            "member_available": member_avail, "global_available": global_avail,
            "has_member_rules": has_member_rules, "has_global_rules": has_global_rules,
        }
    return {
        "active": True, "allowed": True, "code": None, "rule": None,
        "available": int(available),
        "member_available": member_avail, "global_available": global_avail,
        "has_member_rules": has_member_rules, "has_global_rules": has_global_rules,
    }


def evaluate_request_budget(
    db: Database,
    user_id: int,
    *,
    is_admin: bool = False,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
    qpu: Optional[int] = None,
) -> Dict[str, Any]:
    """Database-level wrapper around :func:`evaluate_request_budget_conn`."""
    current = int(now) if now is not None else now_ts()
    tz = int(tz_offset) if tz_offset is not None else get_timezone_offset(db)
    unit = int(qpu) if qpu is not None else get_quota_per_unit(db)
    with db.read() as conn:
        return evaluate_request_budget_conn(
            conn, user_id, is_admin=is_admin, now=current, tz_offset=tz, qpu=unit
        )


def exhausted_message(code: str, rule: Optional[Dict[str, Any]]) -> str:
    label = str((rule or {}).get("label") or "预算")
    if code == ERROR_GLOBAL_EXHAUSTED:
        return "全站总预算已用尽（%s），请等待周期重置或联系管理员调整预算" % label
    if code == ERROR_MEMBER_EXHAUSTED:
        return "个人预算已用尽（%s），请等待周期重置或联系管理员调整预算" % label
    return "预算已用尽，请等待周期重置或联系管理员调整预算"


# ---------------------------------------------------------------------------
# Legacy subscription <-> rule synchronisation / upgrade path
# ---------------------------------------------------------------------------

def _month_start(ts: int, tz: int) -> int:
    return int(period_start_ts(int(ts), "month", tz))


def _next_month_start(ts: int, tz: int) -> int:
    return int(next_period_start_ts(int(ts), "month", tz))


def _create_legacy_daily_subscription(
    conn: Any, user_id: int, amount: int, now: int, tz: int, qpu: int
) -> int:
    """Create a minimal active daily subscription (legacy fallback + daily_cap mod)."""
    day_start = int(period_start_ts(now, "day", tz))
    next_day = int(next_period_start_ts(now, "day", tz))
    plan = conn.execute(
        "SELECT id FROM subscription_plans WHERE reset_period='day' ORDER BY "
        "CASE WHEN enabled=1 THEN 0 ELSE 1 END, id LIMIT 1"
    ).fetchone()
    plan_id = int(plan["id"]) if plan is not None else None
    cur = conn.execute(
        "INSERT INTO user_subscriptions(user_id, plan_id, amount_total, amount_used, "
        "quota_reset_period, status, start_time, end_time, last_reset_at, next_reset_at, "
        "created_at, updated_at) VALUES(?, ?, ?, 0, 'day', 1, ?, 0, ?, ?, ?, ?)",
        (int(user_id), plan_id, int(amount), int(now), day_start, next_day, int(now), int(now)),
    )
    return int(cur.lastrowid or 0)


def _sync_member_legacy_subscriptions(
    conn: Any, user_id: int, rules: Sequence[Tuple[str, int]], now: int, tz: int, qpu: int
) -> None:
    """Keep the legacy day/month subscription amounts aligned with rules.

    * active ``day`` subscriptions: newest gets amount_total = 1d rule amount (0 if
      absent); any older active day rows are zeroed so a later sync can never
      resurrect a removed budget from a stale duplicate.  When a 1d rule exists
      but no active day subscription exists, one is created.
    * active ``month`` subscriptions: newest gets amount_total = 1m rule amount
      (0 if absent); older active month rows are zeroed.
    * legacy week/never subscription rows are left untouched.
    """
    amounts = {str(p): int(a) for p, a in rules}
    # Align the legacy subscription's window start with the rule's reset marker
    # (or the natural period start when the rule has no manual reset).  The
    # daily_cap mod computes its spend window from `max(day_start, last_reset_at)`;
    # keeping it identical to the new 1d rule window prevents the old mod from
    # auto-disabling (or restoring) tokens at a different boundary than the
    # request gate.
    rule_resets: Dict[str, int] = {}
    try:
        for rr in conn.execute(
            "SELECT period, reset_at FROM budget_rules WHERE scope='member' AND user_id=?",
            (int(user_id),),
        ).fetchall():
            rule_resets[str(rr["period"])] = int(rr["reset_at"] or 0)
    except Exception:
        rule_resets = {}

    def _aligned_start(period: str, natural_start: int) -> int:
        reset_at = int(rule_resets.get(period) or 0)
        return reset_at if natural_start < reset_at <= int(now) else natural_start

    day_start = int(period_start_ts(int(now), "day", tz))
    day_next = int(next_period_start_ts(int(now), "day", tz))
    month_start = int(period_start_ts(int(now), "month", tz))
    month_next = int(next_period_start_ts(int(now), "month", tz))
    day_subs = conn.execute(
        "SELECT id FROM user_subscriptions WHERE user_id=? AND status=1 "
        "AND quota_reset_period='day' AND start_time<=? AND (end_time=0 OR end_time>?) "
        "ORDER BY id DESC",
        (int(user_id), int(now), int(now)),
    ).fetchall()
    day_sub = day_subs[0] if day_subs else None
    day_amount = amounts.get("1d")
    if day_sub is not None:
        if day_amount is not None:
            conn.execute(
                "UPDATE user_subscriptions SET amount_total=?, last_reset_at=?, next_reset_at=?, updated_at=? WHERE id=?",
                (
                    int(day_amount),
                    _aligned_start("1d", day_start),
                    day_next,
                    int(now),
                    int(day_sub["id"]),
                ),
            )
        else:
            conn.execute(
                "UPDATE user_subscriptions SET amount_total=0, updated_at=? WHERE id=?",
                (int(now), int(day_sub["id"])),
            )
        # Zero any older active day subscriptions (history/import duplicates):
        # otherwise removing all rules would let a later sync re-create a budget
        # from one of them, and the legacy gate could pick a different row.
        for extra_sub in day_subs[1:]:
            conn.execute(
                "UPDATE user_subscriptions SET amount_total=0, updated_at=? WHERE id=?",
                (int(now), int(extra_sub["id"])),
            )
    elif day_amount is not None:
        sid = _create_legacy_daily_subscription(conn, user_id, int(day_amount), now, tz, qpu)
        if sid:
            conn.execute(
                "UPDATE user_subscriptions SET last_reset_at=?, next_reset_at=? WHERE id=?",
                (_aligned_start("1d", day_start), day_next, int(sid)),
            )
    month_subs = conn.execute(
        "SELECT id FROM user_subscriptions WHERE user_id=? AND status=1 "
        "AND quota_reset_period='month' AND start_time<=? AND (end_time=0 OR end_time>?) "
        "ORDER BY id DESC",
        (int(user_id), int(now), int(now)),
    ).fetchall()
    month_sub = month_subs[0] if month_subs else None
    if month_sub is not None:
        month_amount = amounts.get("1m")
        if month_amount is not None:
            conn.execute(
                "UPDATE user_subscriptions SET amount_total=?, last_reset_at=?, next_reset_at=?, updated_at=? WHERE id=?",
                (
                    int(month_amount),
                    _aligned_start("1m", month_start),
                    month_next,
                    int(now),
                    int(month_sub["id"]),
                ),
            )
        else:
            conn.execute(
                "UPDATE user_subscriptions SET amount_total=0, updated_at=? WHERE id=?",
                (int(now), int(month_sub["id"])),
            )
        for extra_sub in month_subs[1:]:
            conn.execute(
                "UPDATE user_subscriptions SET amount_total=0, updated_at=? WHERE id=?",
                (int(now), int(extra_sub["id"])),
            )


def _restore_auto_disabled_tokens(conn: Any, user_id: int, now: int) -> int:
    try:
        cur = conn.execute(
            "UPDATE tokens SET status=1, auto_disabled=0, updated_at=? "
            "WHERE user_id=? AND auto_disabled=1",
            (int(now), int(user_id)),
        )
        return int(cur.rowcount or 0)
    except Exception:
        return 0


def sync_legacy_subscription_rules(
    db: Database,
    *,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
    qpu: Optional[int] = None,
) -> Dict[str, Any]:
    """Create missing member rules from active legacy subscriptions (idempotent).

    Only non-admin members that have **no** ``budget_rules`` rows at all are
    considered, so admin-configured budgets are never overwritten and rules
    removed on purpose are not resurrected (the update path zeroes the legacy
    day/month subscription amounts when a rule is removed).  Existing active
    daily subscriptions map to ``1d`` rules; monthly subscriptions map to
    ``1m``; weekly / never subscriptions are left to the legacy gate.

    Safe to call at startup and before reading the budgets overview.
    """
    current = int(now) if now is not None else now_ts()
    tz = int(tz_offset) if tz_offset is not None else get_timezone_offset(db)
    unit = int(qpu) if qpu is not None else get_quota_per_unit(db)
    created = 0
    users_seen = 0
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT s.id, s.user_id, s.amount_total, s.quota_reset_period, s.last_reset_at, u.role AS role "
            "FROM user_subscriptions s JOIN users u ON u.id=s.user_id "
            "WHERE s.status=1 AND s.start_time<=? AND (s.end_time=0 OR s.end_time>?) "
            "ORDER BY s.user_id ASC, s.id DESC",
            (current, current),
        ).fetchall()
        by_user: Dict[int, Dict[str, Tuple[int, int]]] = {}
        for r in rows:
            uid = int(r["user_id"])
            try:
                if int(r["role"] or 0) >= ADMIN_ROLE_MIN:
                    continue
            except (TypeError, ValueError):
                pass
            period = str(r["quota_reset_period"] or "day").strip().lower()
            mapped = {"day": "1d", "month": "1m"}.get(period)
            if mapped is None:
                continue
            # Latest active subscription per period defines the legacy intent.
            # If it is zero/negative, do NOT fall back to an older positive row
            # (the legacy gate also selects the newest row).
            if uid in by_user and mapped in by_user[uid]:
                continue
            amount = int(r["amount_total"] or 0)
            if amount <= 0:
                by_user.setdefault(uid, {})[mapped] = (0, 0)
                continue
            # Preserve a manual "reset today's/month's quota" window from the
            # legacy subscription: only a reset_at later than the natural window
            # start is meaningful.  (The old reset sets last_reset_at=now; a
            # natural rollover sets it to the period start.)
            try:
                last_reset = int(r["last_reset_at"] or 0)
            except (TypeError, ValueError):
                last_reset = 0
            natural_period = "day" if mapped == "1d" else "month"
            natural_start = int(period_start_ts(current, natural_period, tz))
            reset_at = last_reset if natural_start < last_reset <= current else 0
            by_user.setdefault(uid, {})[mapped] = (amount, reset_at)
        for uid, amounts in by_user.items():
            users_seen += 1
            existing = conn.execute(
                "SELECT COUNT(*) AS n FROM budget_rules WHERE scope='member' AND user_id=?",
                (uid,),
            ).fetchone()
            if existing is not None and int(existing["n"] or 0) > 0:
                continue
            for period, (amount, reset_at) in amounts.items():
                if period not in PERIODS or amount <= 0:
                    continue
                cur = conn.execute(
                    "INSERT OR IGNORE INTO budget_rules(scope, user_id, period, amount_quota, "
                    "reset_at, created_at, updated_at) VALUES('member', ?, ?, ?, ?, ?, ?)",
                    (uid, period, int(amount), int(reset_at), current, current),
                )
                created += int(cur.rowcount or 0)
    return {"created": created, "users": users_seen}


# ---------------------------------------------------------------------------
# Mutations (validation lives in the admin routes; these assume clean input)
# ---------------------------------------------------------------------------

def _normalize_pairs(rules: Sequence[Tuple[str, int]]) -> List[Tuple[str, int]]:
    seen: Dict[str, int] = {}
    for period, amount in rules:
        p = str(period or "").strip().lower()
        if p not in PERIODS:
            raise BudgetError("不支持的预算周期：%s（仅支持 5h / 1d / 1m）" % period, "invalid_budget_period")
        if p in seen:
            raise BudgetError("预算周期重复：%s" % p, "duplicate_budget_period")
        try:
            value = int(amount)
        except (TypeError, ValueError):
            raise BudgetError("预算金额无效", "invalid_budget_amount")
        if value < 0:
            raise BudgetError("预算金额不能为负数", "invalid_budget_amount")
        seen[p] = value
    return [(p, seen[p]) for p in PERIODS if p in seen]


def _apply_rules(
    conn: Any, scope: str, user_id: int, pairs: Sequence[Tuple[str, int]], now: int
) -> Dict[str, List[Dict[str, Any]]]:
    """Upsert rules for one (scope,user) preserving ids/reset_at; delete removed periods."""
    old_rows = _get_rules(conn, scope, user_id)
    old = {str(r["period"]): r for r in old_rows}
    wanted = dict(pairs)
    for period, row in old.items():
        if period not in wanted:
            conn.execute("DELETE FROM budget_rules WHERE id=?", (int(row["id"]),))
    for period, amount in pairs:
        if period in old:
            conn.execute(
                "UPDATE budget_rules SET amount_quota=?, updated_at=? WHERE id=?",
                (int(amount), now, int(old[period]["id"])),
            )
        else:
            conn.execute(
                "INSERT INTO budget_rules(scope, user_id, period, amount_quota, reset_at, "
                "created_at, updated_at) VALUES(?, ?, ?, ?, 0, ?, ?)",
                (scope, int(user_id), period, int(amount), now, now),
            )
    after_rows = _get_rules(conn, scope, user_id)
    return {
        "before": [dict(r) for r in old_rows],
        "after": [dict(r) for r in after_rows],
    }


def _rule_amount_map(rows: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    return {str(r.get("period")): int(r.get("amount_quota") or 0) for r in rows}


def set_global_rules(
    db: Database,
    rules: Sequence[Tuple[str, int]],
    *,
    now: Optional[int] = None,
) -> Dict[str, Any]:
    """Replace the complete global rule set (subset of 5h/1d/1m)."""
    current = int(now) if now is not None else now_ts()
    pairs = _normalize_pairs(rules)
    with db.transaction() as conn:
        delta = _apply_rules(conn, SCOPE_GLOBAL, 0, pairs, current)
    return {
        "before": delta["before"],
        "after": delta["after"],
        "before_amounts": _rule_amount_map(delta["before"]),
        "after_amounts": _rule_amount_map(delta["after"]),
    }


def set_member_rules(
    db: Database,
    user_id: int,
    rules: Sequence[Tuple[str, int]],
    *,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
    qpu: Optional[int] = None,
) -> Dict[str, Any]:
    """Replace one member's rules, sync legacy subscriptions and restore auto-disabled tokens."""
    current = int(now) if now is not None else now_ts()
    tz = int(tz_offset) if tz_offset is not None else get_timezone_offset(db)
    unit = int(qpu) if qpu is not None else get_quota_per_unit(db)
    uid = int(user_id)
    pairs = _normalize_pairs(rules)
    restored = 0
    with db.transaction() as conn:
        user = conn.execute("SELECT id, role, username, display_name FROM users WHERE id=?", (uid,)).fetchone()
        if user is None:
            raise BudgetError("成员不存在", "not_found", status=404)
        if int(user["role"] or 0) >= ADMIN_ROLE_MIN:
            raise BudgetError("管理员不受成员预算限制，无需设置成员预算", "admin_exempt")
        delta = _apply_rules(conn, SCOPE_MEMBER, uid, pairs, current)
        _sync_member_legacy_subscriptions(conn, uid, pairs, current, tz, unit)
        # If the new 1d budget has room (or there is no 1d rule at all), tokens
        # auto-disabled by the legacy daily cap should become usable again.  The
        # relay still enforces 5h / 1m / global rules on every request.
        day_rule = next((a for p, a in pairs if p == "1d"), None)
        allow_restore = day_rule is None
        if day_rule is not None:
            views = _view_rules(
                conn, _user_rules(conn, uid), scope=SCOPE_MEMBER, user_id=uid,
                now=current, tz_offset=tz, qpu=unit,
            )
            day_view = next((v for v in views if v["period"] == "1d"), None)
            allow_restore = bool(day_view and int(day_view["remaining_quota"]) > 0)
        if allow_restore:
            restored = _restore_auto_disabled_tokens(conn, uid, current)
    return {
        "before": delta["before"],
        "after": delta["after"],
        "before_amounts": _rule_amount_map(delta["before"]),
        "after_amounts": _rule_amount_map(delta["after"]),
        "restored_tokens": restored,
    }


def reset_rules(
    db: Database,
    scope: str,
    period: str = "all",
    user_id: Optional[int] = None,
    *,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
) -> Dict[str, Any]:
    """Reset consumed usage for matching rules (does not change any limit).

    * ``scope='global'`` — reset matching global rules' ``reset_at`` to now.
    * ``scope='member'`` — reset matching member rules, reset the legacy
      day/month subscription usage for the same periods and restore tokens
      auto-disabled by the daily cap.
    """
    current = int(now) if now is not None else now_ts()
    tz = int(tz_offset) if tz_offset is not None else get_timezone_offset(db)
    sc = str(scope or "").strip().lower()
    target_period = str(period or "all").strip().lower()
    if sc not in (SCOPE_GLOBAL, SCOPE_MEMBER):
        raise BudgetError("预算范围无效", "invalid_budget_scope")
    if target_period != "all" and target_period not in PERIODS:
        raise BudgetError("预算周期无效（仅支持 5h / 1d / 1m / all）", "invalid_budget_period")
    uid = int(user_id or 0)
    periods = PERIODS if target_period == "all" else (target_period,)
    reset_rows: List[Dict[str, Any]] = []
    restored = 0
    legacy_reset: List[str] = []
    with db.transaction() as conn:
        if sc == SCOPE_MEMBER:
            user = conn.execute("SELECT id, role FROM users WHERE id=?", (uid,)).fetchone()
            if user is None:
                raise BudgetError("成员不存在", "not_found", status=404)
            if int(user["role"] or 0) >= ADMIN_ROLE_MIN:
                raise BudgetError("管理员不受成员预算限制", "admin_exempt")
        rows = _get_rules(conn, sc, uid if sc == SCOPE_MEMBER else 0)
        order = {p: i for i, p in enumerate(PERIODS)}
        matched = sorted(
            [r for r in rows if str(r["period"]) in periods],
            key=lambda r: order.get(str(r["period"]), 99),
        )
        if not matched:
            raise BudgetError("未找到可重置的预算规则", "budget_rule_not_found")
        for r in matched:
            conn.execute(
                "UPDATE budget_rules SET reset_at=?, updated_at=? WHERE id=?",
                (current, current, int(r["id"])),
            )
            d = dict(r)
            d["reset_at"] = current
            reset_rows.append(d)
        if sc == SCOPE_MEMBER:
            # Reset matching legacy day/month subscriptions so the fallback gate
            # and the daily-cap mod agree with the rule-level reset.
            if "1d" in periods:
                day_sub = conn.execute(
                    "SELECT id FROM user_subscriptions WHERE user_id=? AND status=1 "
                    "AND quota_reset_period='day' AND start_time<=? AND (end_time=0 OR end_time>?) "
                    "ORDER BY id DESC LIMIT 1",
                    (uid, current, current),
                ).fetchone()
                if day_sub is not None:
                    conn.execute(
                        "UPDATE user_subscriptions SET amount_used=0, last_reset_at=?, "
                        "next_reset_at=?, updated_at=? WHERE id=?",
                        (current, int(next_period_start_ts(current, "day", tz)), current, int(day_sub["id"])),
                    )
                    legacy_reset.append("day")
            if "1m" in periods:
                month_sub = conn.execute(
                    "SELECT id FROM user_subscriptions WHERE user_id=? AND status=1 "
                    "AND quota_reset_period='month' AND start_time<=? AND (end_time=0 OR end_time>?) "
                    "ORDER BY id DESC LIMIT 1",
                    (uid, current, current),
                ).fetchone()
                if month_sub is not None:
                    conn.execute(
                        "UPDATE user_subscriptions SET amount_used=0, last_reset_at=?, "
                        "next_reset_at=?, updated_at=? WHERE id=?",
                        (current, int(next_period_start_ts(current, "month", tz)), current, int(month_sub["id"])),
                    )
                    legacy_reset.append("month")
            if "1d" in periods:
                restored = _restore_auto_disabled_tokens(conn, uid, current)
    return {
        "scope": sc,
        "user_id": uid if sc == SCOPE_MEMBER else 0,
        "period": target_period,
        "reset_periods": [str(r["period"]) for r in reset_rows],
        "rules": reset_rows,
        "restored_tokens": restored,
        "legacy_reset": legacy_reset,
    }


# ---------------------------------------------------------------------------
# Legacy endpoints sync helpers
# ---------------------------------------------------------------------------

def update_member_daily_rule_if_present(
    conn: Any, user_id: int, amount_quota: int, now: int
) -> bool:
    """Keep an existing member 1d rule in sync when the legacy employee API
    changes ``daily_budget``.  Returns True when a rule was updated.

    When the member has no rules yet the legacy subscription remains the source
    of truth; ``sync_legacy_subscription_rules`` will map it on first read/start.
    """
    existing = conn.execute(
        "SELECT id FROM budget_rules WHERE scope='member' AND user_id=? AND period='1d'",
        (int(user_id),),
    ).fetchone()
    if existing is None:
        return False
    conn.execute(
        "UPDATE budget_rules SET amount_quota=?, updated_at=? WHERE id=?",
        (max(0, int(amount_quota)), int(now), int(existing["id"])),
    )
    return True


def reset_member_daily_rule_if_present(conn: Any, user_id: int, now: int) -> bool:
    """Set the member's 1d rule reset marker when legacy reset-quota is called."""
    existing = conn.execute(
        "SELECT id FROM budget_rules WHERE scope='member' AND user_id=? AND period='1d'",
        (int(user_id),),
    ).fetchone()
    if existing is None:
        return False
    conn.execute(
        "UPDATE budget_rules SET reset_at=?, updated_at=? WHERE id=?",
        (int(now), int(now), int(existing["id"])),
    )
    return True


def upsert_member_daily_rule_in_tx(
    conn: Any, user_id: int, amount_quota: int, now: int
) -> None:
    """Create/update a member's 1d rule inside an existing transaction.

    Used by the legacy employee API (create / PATCH ``daily_budget``) so a new
    member or a daily-budget edit becomes visible in 预算管理 immediately and
    never leaves a positive legacy day subscription without a matching 1d rule
    (which would make the old daily_cap mod disable tokens at a budget the
    request gate does not know about).
    """
    uid = int(user_id)
    value = max(0, int(amount_quota))
    now_i = int(now)
    row = conn.execute(
        "SELECT id FROM budget_rules WHERE scope='member' AND user_id=? AND period='1d'",
        (uid,),
    ).fetchone()
    if row is not None:
        conn.execute(
            "UPDATE budget_rules SET amount_quota=?, updated_at=? WHERE id=?",
            (value, now_i, int(row["id"])),
        )
    else:
        conn.execute(
            "INSERT INTO budget_rules(scope, user_id, period, amount_quota, reset_at, "
            "created_at, updated_at) VALUES('member', ?, '1d', ?, 0, ?, ?)",
            (uid, value, now_i, now_i),
        )


def sync_member_legacy_from_rules(
    conn: Any, user_id: int, now: int, tz_offset: Optional[int] = None,
    qpu: Optional[int] = None,
) -> None:
    """Re-align a member's legacy day/month subscriptions with all current rules."""
    tz = int(tz_offset) if tz_offset is not None else 8
    unit = int(qpu) if qpu is not None else 1_000_000
    rows = conn.execute(
        "SELECT period, amount_quota FROM budget_rules WHERE scope='member' AND user_id=?",
        (int(user_id),),
    ).fetchall()
    pairs = [(str(r["period"]), int(r["amount_quota"] or 0)) for r in rows]
    _sync_member_legacy_subscriptions(conn, int(user_id), pairs, int(now), tz, unit)


__all__ = [
    "PERIODS", "PERIOD_LABELS", "ROLLING_SECONDS", "ADMIN_ROLE_MIN",
    "ERROR_MEMBER_EXHAUSTED", "ERROR_GLOBAL_EXHAUSTED", "BudgetError",
    "period_window", "get_overview", "evaluate_request_budget_conn",
    "evaluate_request_budget", "exhausted_message",
    "sync_legacy_subscription_rules", "set_global_rules", "set_member_rules",
    "reset_rules", "update_member_daily_rule_if_present",
    "reset_member_daily_rule_if_present", "upsert_member_daily_rule_in_tx",
    "sync_member_legacy_from_rules",
]
