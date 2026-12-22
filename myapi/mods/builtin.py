"""Built-in Mods: subscription reset, employee daily-budget cap, MiniMax weekly-quota demotion.

These rules are seeded as ``kind='builtin'`` rows.  Their behaviour lives here
and is dispatched by :meth:`myapi.mods.engine.ModEngine.run_mod_now`; they do
not go through declarative ``when``/``then``.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from .. import defaults
from ..db import Database, get_float_option, get_quota_per_unit, get_timezone_offset
from ..timeutil import next_period_start_ts, now_ts, period_start_ts

logger = logging.getLogger("myapi.mods.builtin")

DAILY_CAP_MODE = "employee_daily_budget"
DEFAULT_DAILY_CAP_CONFIG: Dict[str, Any] = {"mode": DAILY_CAP_MODE}
ADMIN_ROLE_MIN = 100
# Reasons a token is not evaluated by daily_cap (names mirror relay error codes
# for missing/zero budgets so operators can correlate the two gates).
DAILY_CAP_SKIP_REASONS = (
    "admin_exempt",
    "no_active_subscription",
    "budget_unavailable",
    "non_daily_period",
)
MINIMAX_REMAINS_PATH = "/backend/account/token_plan/remains_percent"
DEFAULT_MINIMAX_CONFIG: Dict[str, Any] = {
    "channel_id": 3,
    "threshold_percent": 97,
    "normal_priority": 1,
    "demote_priority": -1,
    "quota_url": "https://api.minimax.cn/backend/account/token_plan/remains_percent",
}
MINIMAX_TIMEOUT_SECONDS = 10.0
PROBE_ERROR_PREFIX = "MiniMax 额度探测失败"

# Seed definitions.  ``ensure_builtin_mods`` inserts them with INSERT OR IGNORE
# semantics and never overwrites existing rows.
BUILTIN_MODS: List[Dict[str, Any]] = [
    {
        "name": "每日订阅重置",
        "builtin_key": "subscription_reset",
        "description": (
            "按 daily/weekly/monthly 周期把到期订阅的用量归零（last_reset_at=周期开始，"
            "next_reset_at=下一周期开始），并按成员每日预算恢复被自动停用的令牌"
            "（预算内恢复、预算用尽保持；管理员/无有效日预算的遗留令牌恢复；次日生效；"
            "管理员重置额度后从重置时刻重新累计）"
        ),
        "scope": "subscriptions",
        "priority": 10,
        "schedule_every": 60,
        "config": {},
    },
    {
        "name": "每日预算封顶（按成员预算）",
        "builtin_key": "daily_cap",
        "description": (
            "按成员当前 active 日订阅预算执行：对每个启用令牌统计所属成员有效当日消费"
            "（从 max(本地自然日 00:00, 订阅 last_reset_at) 起算），达到该成员每日预算即停用"
            "其全部启用令牌并标记 auto_disabled=1；管理员、无订阅、零预算及非日周期订阅跳过；"
            "次日由订阅重置规则恢复"
        ),
        "scope": "tokens",
        "priority": 10,
        "schedule_every": 60,
        "config": dict(DEFAULT_DAILY_CAP_CONFIG),
    },
    {
        "name": "MiniMax 周额度降级",
        "builtin_key": "minimax_priority",
        "description": (
            "定时探测 MiniMax 周额度使用率：达到 threshold_percent 时把渠道 priority 设为 "
            "demote_priority，回落到阈值以下恢复 normal_priority；探测失败不改优先级并记录错误；"
            "渠道不存在、无 key 或 demo key 时跳过且不发请求"
        ),
        "scope": "channels",
        "priority": 10,
        "schedule_every": 60,
        "config": dict(DEFAULT_MINIMAX_CONFIG),
    },
]


# ---------------------------------------------------------------------------
# Shared effective-spend helpers (used by daily cap, reset rule and engine ctx)
# ---------------------------------------------------------------------------

def active_subscription_row(conn: Any, user_id: int, now: int) -> Any:
    """Latest active subscription row for a user at ``now`` (sqlite3.Row/None)."""
    return conn.execute(
        "SELECT * FROM user_subscriptions WHERE user_id=? AND status=1 "
        "AND start_time<=? AND (end_time=0 OR end_time>?) ORDER BY id DESC LIMIT 1",
        (int(user_id), int(now), int(now)),
    ).fetchone()


def active_daily_subscription_row(conn: Any, user_id: int, now: int) -> Any:
    """Latest active **daily** subscription row for a user at ``now``.

    Daily-cap helpers must not let a newer weekly/monthly subscription hide the
    member's active daily budget (multi-subscription legacy data); the relay's
    fallback gate still uses the newest active row overall.
    """
    return conn.execute(
        "SELECT * FROM user_subscriptions WHERE user_id=? AND status=1 "
        "AND quota_reset_period='day' AND start_time<=? AND (end_time=0 OR end_time>?) "
        "ORDER BY id DESC LIMIT 1",
        (int(user_id), int(now), int(now)),
    ).fetchone()


def effective_spend_start(conn: Any, user_id: int, now: int, tz_offset: int = 8) -> int:
    """Start of the quota window for a user's "today" spend.

    ``max(local day start, active subscription last_reset_at)``: an explicit
    admin "reset today's quota" sets ``last_reset_at = now`` so consumption is
    counted from the reset moment; a natural period rollover sets
    ``last_reset_at = period start`` so the window is the local day.
    """
    start = int(period_start_ts(int(now), "day", tz_offset))
    sub = active_daily_subscription_row(conn, int(user_id), int(now))
    if sub is not None:
        try:
            last = int(sub["last_reset_at"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            last = 0
        if last > start:
            start = last
    return start


def user_spend_between(conn: Any, user_id: int, start: int, end: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(SUM(quota), 0) AS spend FROM logs WHERE user_id=? AND created_at>=? AND created_at<?",
        (int(user_id), int(start), int(end)),
    ).fetchone()
    if row is None:
        return 0
    try:
        return int(row["spend"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return 0


def effective_user_spend(conn: Any, user_id: int, now: int, tz_offset: int = 8) -> int:
    """User's spend (quota units) in the effective "today" window."""
    day_start = int(period_start_ts(int(now), "day", tz_offset))
    end = day_start + 86400
    start = effective_spend_start(conn, int(user_id), int(now), tz_offset)
    if start >= end:
        return 0
    return user_spend_between(conn, int(user_id), start, end)


def effective_user_spend_db(db: Any, user_id: int, now: int, tz_offset: int = 8) -> int:
    """Same as :func:`effective_user_spend` but accepts a ``Database``."""
    with db.read() as conn:
        return effective_user_spend(conn, int(user_id), int(now), tz_offset)


# ---------------------------------------------------------------------------
# Daily budget source of truth: the owner's latest active subscription
# ---------------------------------------------------------------------------

def _quota_to_yuan(quota: int, quota_per_unit: int) -> Any:
    """Quota -> CNY number (int when whole, else rounded to 2 decimals)."""
    qpu = quota_per_unit if quota_per_unit > 0 else 1_000_000
    yuan = float(quota) / float(qpu)
    if abs(yuan - round(yuan)) < 1e-9:
        return int(round(yuan))
    return round(yuan, 2)


def _row_int(row: Any, key: str, default: int = 0) -> int:
    try:
        return int(row[key] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return default


def _row_text(row: Any, key: str, default: str = "") -> str:
    try:
        value = row[key]
    except (KeyError, IndexError):
        return default
    return str(value or default)


def evaluate_daily_budget(
    conn: Any, user_id: int, role: Any, now: int, tz_offset: int = 8
) -> Dict[str, Any]:
    """Evaluate one employee against the only daily-budget source of truth.

    The budget is the owner's latest active ``user_subscriptions`` row when
    ``quota_reset_period == 'day'`` and ``amount_total > 0``.  Administrators
    (``role >= 100``) are exempt exactly like in the relay; missing/zero budgets
    and weekly/monthly/never subscriptions are not evaluated here (the relay
    enforces those and a monthly budget must never be treated as a daily one).

    Returns ``{"eligible": bool, "reason": str, "limit": int, "spend": int,
    "budget_pct": float, ...}``; ``reason`` is one of
    :data:`DAILY_CAP_SKIP_REASONS` when not eligible.
    """
    try:
        if int(role or 0) >= ADMIN_ROLE_MIN:
            return {"eligible": False, "reason": "admin_exempt"}
    except (TypeError, ValueError):
        pass
    sub = active_daily_subscription_row(conn, int(user_id), int(now))
    if sub is None:
        # Preserve the skip reason for owners whose only active subscription is
        # weekly/monthly/never (and report "no subscription" when none exist).
        any_sub = active_subscription_row(conn, int(user_id), int(now))
        if any_sub is None:
            return {"eligible": False, "reason": "no_active_subscription"}
        other_limit = _row_int(any_sub, "amount_total", 0)
        if other_limit <= 0:
            return {"eligible": False, "reason": "budget_unavailable", "limit": other_limit}
        return {
            "eligible": False, "reason": "non_daily_period", "limit": other_limit,
            "period": _row_text(any_sub, "quota_reset_period", "day").strip().lower() or "day",
        }
    limit = _row_int(sub, "amount_total", 0)
    if limit <= 0:
        return {"eligible": False, "reason": "budget_unavailable", "limit": limit}
    period = _row_text(sub, "quota_reset_period", "day").strip().lower() or "day"
    if period != "day":
        return {"eligible": False, "reason": "non_daily_period", "limit": limit, "period": period}
    spend = effective_user_spend(conn, int(user_id), int(now), int(tz_offset))
    return {
        "eligible": True,
        "reason": "",
        "subscription_id": _row_int(sub, "id", 0),
        "limit": limit,
        "spend": spend,
        "budget_pct": round(float(spend) * 100.0 / float(limit), 2),
        "period": "day",
    }


def daily_budget_overview(
    db: Any, now: Optional[int] = None, tz_offset: Optional[int] = None
) -> Dict[str, Any]:
    """Read-only snapshot of non-admin employees' active daily budgets.

    Exposed as ``meta.daily_budget_overview`` on ``GET /api/admin/mods`` so the
    rule center can show that ``daily_cap`` follows each employee's own budget
    (rather than a fixed global threshold).  Source of truth is the same as
    :func:`run_daily_cap`: latest active subscription with a ``day`` period and
    a positive budget; administrators are exempt and excluded.  Pure read: no
    due-reset or other DB side effects.
    """
    now_i = int(now) if now is not None else now_ts()
    try:
        qpu = get_quota_per_unit(db)
    except Exception:
        qpu = 1_000_000
    try:
        default_budget = get_float_option(
            db, "default.daily_budget_yuan", float(defaults.DEFAULT_DAILY_BUDGET_YUAN)
        )
    except Exception:
        default_budget = float(defaults.DEFAULT_DAILY_BUDGET_YUAN)
    if (
        default_budget != default_budget
        or default_budget in (float("inf"), float("-inf"))
        or default_budget < 0
    ):
        default_budget = float(defaults.DEFAULT_DAILY_BUDGET_YUAN)
    default_yuan = _quota_to_yuan(int(round(default_budget * qpu)), qpu)
    default_quota = int(round(float(default_budget) * float(qpu)))

    rows: List[Dict[str, Any]] = []
    try:
        rows = db.query(
            "SELECT u.id AS user_id, u.username, u.display_name, u.role, "
            "s.id AS subscription_id, s.amount_total, s.quota_reset_period "
            "FROM users u JOIN user_subscriptions s ON s.id = ("
            "SELECT s2.id FROM user_subscriptions s2 WHERE s2.user_id=u.id AND s2.status=1 "
            "AND s2.quota_reset_period='day' "
            "AND s2.start_time<=? AND (s2.end_time=0 OR s2.end_time>?) ORDER BY s2.id DESC LIMIT 1"
            ") WHERE u.role < ? ORDER BY u.id",
            (now_i, now_i, ADMIN_ROLE_MIN),
        )
    except Exception:
        logger.exception("daily_budget_overview query failed")
        rows = []

    budgets: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {}
    for row in rows or []:
        try:
            uid = int(row.get("user_id") or 0)
            limit = int(row.get("amount_total") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        period = str(row.get("quota_reset_period") or "day").strip().lower() or "day"
        if limit <= 0 or period != "day":
            continue
        yuan = _quota_to_yuan(limit, qpu)
        key = _fmt_yuan(limit, qpu)
        counts[key] = counts.get(key, 0) + 1
        budgets.append(
            {
                "employee_id": uid,
                "username": str(row.get("username") or ""),
                "display_name": str(row.get("display_name") or ""),
                "budget_quota": limit,
                "daily_budget_quota": limit,
                "daily_budget_yuan": yuan,
                "is_default": int(limit) == default_quota,
            }
        )
    ordered_counts: Dict[str, int] = {}
    try:
        for key in sorted(counts.keys(), key=lambda k: (-counts[k], -float(k))):
            ordered_counts[key] = counts[key]
    except (TypeError, ValueError):
        ordered_counts = dict(counts)
    return {
        "mode": DAILY_CAP_MODE,
        "budget_source": "user_subscriptions (active, quota_reset_period='day', amount_total>0)",
        "employees": len(budgets),
        "default_budget": default_yuan,
        "default_budget_quota": int(default_quota),
        "custom_count": sum(1 for b in budgets if not b["is_default"]),
        "counts_by_budget": ordered_counts,
        "budgets": budgets,
        "generated_at": now_i,
    }


# ---------------------------------------------------------------------------
# Builtin helpers
# ---------------------------------------------------------------------------

def _as_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _positive_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        out = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return out if out > 0 else default


def _int_or(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _float_or(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if out != out or out in (float("inf"), float("-inf")):
        return default
    return out


def _fmt_yuan(quota: int, quota_per_unit: int) -> str:
    qpu = quota_per_unit if quota_per_unit > 0 else 1_000_000
    yuan = float(quota) / float(qpu)
    if abs(yuan - round(yuan)) < 1e-9:
        return str(int(round(yuan)))
    return ("%.2f" % yuan).rstrip("0").rstrip(".")


def _fmt_pct(value: float) -> str:
    text = ("%.2f" % float(value)).rstrip("0").rstrip(".")
    return text or "0"


def _set_channel_last_error(db: Any, channel_id: int, message: str) -> None:
    try:
        db.execute(
            "UPDATE channels SET last_error=? WHERE id=?",
            (str(message)[:500], int(channel_id)),
        )
    except Exception:
        logger.exception("failed to update channel %s last_error", channel_id)


def _clear_probe_error(db: Any, channel_id: int) -> None:
    """Clear a previous probe error but keep relay/upstream last_error intact."""
    try:
        db.execute(
            "UPDATE channels SET last_error='' WHERE id=? AND last_error LIKE ?",
            (int(channel_id), PROBE_ERROR_PREFIX + "%"),
        )
    except Exception:
        logger.exception("failed to clear channel %s probe last_error", channel_id)


# ---------------------------------------------------------------------------
# 1) Daily subscription reset
# ---------------------------------------------------------------------------

def run_subscription_reset(
    db: Database, mod: Dict[str, Any], now: int, tz_offset: int = 8
) -> Tuple[str, str, Dict[str, Any]]:
    """Reset due daily/weekly/monthly subscriptions and restore auto-disabled tokens.

    * ``last_reset_at`` is set to the *period start* (e.g. local 00:00:00).
    * ``next_reset_at`` is the next period start.
    * Due subscriptions are reset **first**; restoration then follows the same
      per-employee daily-budget helper as :func:`run_daily_cap`:

      - eligible (non-admin, active ``day`` subscription, ``amount_total > 0``)
        and ``spend < limit`` -> restore;
      - eligible and ``spend >= limit`` -> keep disabled (so this rule running
        every minute cannot defeat the cap in the same day);
      - no longer eligible (admin / no active subscription / non-day period /
        ``limit <= 0``) -> restore, so legacy ``auto_disabled`` rows left by the
        old fixed-threshold rule are never stuck forever.
    """
    now = int(now)
    try:
        qpu = get_quota_per_unit(db)
    except Exception:
        qpu = 1_000_000
    reset_subs: List[Dict[str, Any]] = []
    restored_tokens: List[Dict[str, Any]] = []
    kept_disabled: List[Dict[str, Any]] = []
    with db.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM user_subscriptions WHERE status=1 "
            "AND quota_reset_period IN ('day','week','month') "
            "AND start_time<=? AND (end_time=0 OR end_time>?) ORDER BY id",
            (now, now),
        ).fetchall()
        for row in rows:
            period = str(row["quota_reset_period"] or "day").lower()
            if period not in ("day", "week", "month"):
                continue
            start = int(period_start_ts(now, period, tz_offset))
            last = int(row["last_reset_at"] or 0)
            if last >= start:
                continue
            next_reset = int(next_period_start_ts(now, period, tz_offset))
            before_used = int(row["amount_used"] or 0)
            conn.execute(
                "UPDATE user_subscriptions SET amount_used=0, last_reset_at=?, next_reset_at=?, updated_at=? WHERE id=?",
                (start, next_reset, now, int(row["id"])),
            )
            reset_subs.append(
                {
                    "subscription_id": int(row["id"]),
                    "user_id": int(row["user_id"]),
                    "period": period,
                    "amount_used_before": before_used,
                    "last_reset_at": start,
                    "next_reset_at": next_reset,
                }
            )

        auto_rows = conn.execute(
            "SELECT t.id, t.user_id, t.name, t.status, t.auto_disabled, "
            "u.role, u.username FROM tokens t LEFT JOIN users u ON u.id=t.user_id "
            "WHERE t.auto_disabled=1 ORDER BY t.id"
        ).fetchall()
        eval_cache: Dict[int, Dict[str, Any]] = {}
        for tk in auto_rows:
            uid = int(tk["user_id"])
            if uid not in eval_cache:
                eval_cache[uid] = evaluate_daily_budget(
                    conn, uid, tk["role"], now, tz_offset
                )
            info = eval_cache[uid]
            limit = int(info.get("limit") or 0)
            spend = int(info.get("spend") or 0)
            if bool(info.get("eligible")) and spend >= limit:
                # Still at/over the owner's own daily budget: keep disabled until
                # the next local day (or until the admin resets the quota window).
                kept_disabled.append(
                    {
                        "token_id": int(tk["id"]),
                        "token_name": _row_text(tk, "name"),
                        "user_id": uid,
                        "username": _row_text(tk, "username"),
                        "spend_quota": spend,
                        "spend_yuan": _quota_to_yuan(spend, qpu),
                        "daily_budget_quota": limit,
                        "daily_budget_yuan": _quota_to_yuan(limit, qpu),
                        "budget_pct": info.get("budget_pct"),
                    }
                )
                continue
            if bool(info.get("eligible")):
                reason = "below_daily_budget"
            else:
                reason = str(info.get("reason") or "not_eligible")
            cur = conn.execute(
                "UPDATE tokens SET status=1, auto_disabled=0, updated_at=? WHERE id=? AND auto_disabled=1",
                (now, int(tk["id"])),
            )
            if int(cur.rowcount or 0) > 0:
                restored_tokens.append(
                    {
                        "token_id": int(tk["id"]),
                        "token_name": _row_text(tk, "name"),
                        "user_id": uid,
                        "spend_today": spend,
                        "daily_budget_quota": limit,
                        "daily_budget_yuan": _quota_to_yuan(limit, qpu),
                        "reason": reason,
                    }
                )

    parts: List[str] = []
    if reset_subs:
        parts.append("重置 %d 个到期订阅" % len(reset_subs))
    if restored_tokens:
        parts.append("恢复 %d 个自动停用令牌" % len(restored_tokens))
    if kept_disabled:
        parts.append("保持 %d 个令牌停用（仍达到每日预算）" % len(kept_disabled))
    summary = "，".join(parts) if parts else "无到期订阅，无需恢复的令牌"
    detail = {
        "mode": DAILY_CAP_MODE,
        "subscriptions_reset": len(reset_subs),
        "subscriptions": reset_subs,
        "tokens_restored_count": len(restored_tokens),
        "tokens_restored": restored_tokens,
        "tokens_kept_disabled_count": len(kept_disabled),
        "tokens_kept_disabled": kept_disabled,
        "budget_source": "user_subscriptions (active, quota_reset_period='day', amount_total>0)",
        "spend_window": "max(本地自然日 00:00, active 订阅 last_reset_at) ~ 次日 00:00",
    }
    return ("ok", summary, detail)


# ---------------------------------------------------------------------------
# 2) Daily budget cap (per-employee active daily subscription budget)
# ---------------------------------------------------------------------------

def _reached_budget_text(disabled: List[Dict[str, Any]], qpu: int) -> str:
    """Human-readable "who reached which daily budget" fragment for summaries."""
    seen: Dict[int, Dict[str, Any]] = {}
    order: List[int] = []
    for item in disabled:
        uid = int(item.get("user_id") or 0)
        if uid not in seen:
            seen[uid] = item
            order.append(uid)
    labels: List[str] = []
    for uid in order[:3]:
        item = seen[uid]
        name = str(item.get("username") or "").strip() or ("用户 #%d" % uid)
        labels.append(
            "%s 达到每日预算 ¥%s" % (name, _fmt_yuan(int(item.get("daily_budget_quota") or 0), qpu))
        )
    text = "、".join(labels)
    if len(order) > 3:
        text += " 等 %d 名成员" % len(order)
    return text


def run_daily_cap(
    db: Database, mod: Dict[str, Any], now: int, tz_offset: int = 8
) -> Tuple[str, str, Dict[str, Any]]:
    """Disable enabled tokens whose owner reached their own daily budget.

    Counting window per user: ``[max(local day start, active sub last_reset_at),
    local next day start)`` -- the same window as :func:`effective_user_spend`.
    The only threshold source is the owner's latest active subscription with
    ``quota_reset_period='day'`` and ``amount_total>0``; administrators, missing
    subscriptions, non-positive budgets and non-daily periods are skipped.  The
    mod config is intentionally ignored: legacy ``threshold_quota`` no longer
    has any effect (fixed global thresholds would miss JX1's ¥10 budget and
    wrongly disable employees whose budget is above ¥50).
    """
    now = int(now)
    try:
        qpu = get_quota_per_unit(db)
    except Exception:
        qpu = 1_000_000
    disabled: List[Dict[str, Any]] = []
    skipped: Dict[str, int] = {reason: 0 for reason in DAILY_CAP_SKIP_REASONS}
    evaluated_employees: Dict[int, Dict[str, Any]] = {}
    checked = 0
    with db.transaction() as conn:
        tokens = conn.execute(
            "SELECT t.id, t.user_id, t.name, t.status, t.auto_disabled, "
            "u.username, u.display_name, u.role FROM tokens t "
            "LEFT JOIN users u ON u.id=t.user_id WHERE t.status=1 ORDER BY t.id"
        ).fetchall()
        checked = len(tokens)
        eval_cache: Dict[int, Dict[str, Any]] = {}
        for tk in tokens:
            uid = int(tk["user_id"])
            if uid not in eval_cache:
                eval_cache[uid] = evaluate_daily_budget(
                    conn, uid, tk["role"], now, tz_offset
                )
            info = eval_cache[uid]
            if not bool(info.get("eligible")):
                reason = str(info.get("reason") or "not_eligible")
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
            evaluated_employees[uid] = info
            limit = int(info.get("limit") or 0)
            spend = int(info.get("spend") or 0)
            if spend < limit:
                continue
            cur = conn.execute(
                "UPDATE tokens SET status=2, auto_disabled=1, updated_at=? WHERE id=? AND status=1",
                (now, int(tk["id"])),
            )
            if int(cur.rowcount or 0) > 0:
                disabled.append(
                    {
                        "token_id": int(tk["id"]),
                        "token_name": _row_text(tk, "name"),
                        "user_id": uid,
                        "username": _row_text(tk, "username"),
                        "display_name": _row_text(tk, "display_name"),
                        "subscription_id": info.get("subscription_id"),
                        "daily_budget_quota": limit,
                        "daily_budget_yuan": _quota_to_yuan(limit, qpu),
                        "spend_quota": spend,
                        "spend_yuan": _quota_to_yuan(spend, qpu),
                        "budget_pct": info.get("budget_pct"),
                    }
                )

    employees_checked = len(evaluated_employees)
    if disabled:
        summary = "今日消费达到成员每日预算，自动停用 %d 个令牌（%s；检查 %d 个启用令牌，%d 名成员）" % (
            len(disabled),
            _reached_budget_text(disabled, qpu),
            checked,
            employees_checked,
        )
    else:
        summary = "今日无令牌达到所属成员的每日预算（检查 %d 个启用令牌，%d 名成员）" % (
            checked,
            employees_checked,
        )
    detail = {
        "mode": DAILY_CAP_MODE,
        "checked_tokens": checked,
        "employees_checked": employees_checked,
        "disabled_count": len(disabled),
        "disabled": disabled,
        "skipped": skipped,
        "skipped_count": sum(skipped.values()),
        "budget_source": "user_subscriptions (active, quota_reset_period='day', amount_total>0)",
        "spend_window": "max(本地自然日 00:00, active 订阅 last_reset_at) ~ 次日 00:00",
    }
    return ("ok", summary, detail)


# ---------------------------------------------------------------------------
# 3) MiniMax weekly quota demotion
# ---------------------------------------------------------------------------

def _iter_dicts(obj: Any, depth: int = 0):
    if depth > 6:
        return
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            if isinstance(value, (dict, list)):
                for item in _iter_dicts(value, depth + 1):
                    yield item
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                for sub in _iter_dicts(item, depth + 1):
                    yield sub


def _parse_percent(value: Any) -> Optional[float]:
    """Parse "97%", 97, 0.97 and similar into a percentage number."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if num != num or num in (float("inf"), float("-inf")) or num < 0:
            return None
        if num <= 1.0:
            return round(num * 100.0, 4)
        return num
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        had_percent = text.endswith("%") or text.endswith("％")
        if had_percent:
            text = text[:-1].strip()
        try:
            num = float(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if num != num or num in (float("inf"), float("-inf")) or num < 0:
            return None
        if had_percent:
            return num
        if num <= 1.0:
            return round(num * 100.0, 4)
        return num
    return None


def _extract_used_percent(payload: Any) -> Optional[float]:
    """Extract ``current_weekly_used_percent`` from a MiniMax quota payload.

    Preference: an explicit ``general`` entry first, then any entry whose
    name/type/title mentions "general", then the first item exposing the key.
    """
    dicts = list(_iter_dicts(payload))
    # 1) explicit "general" entry
    for d in dicts:
        if "general" not in d:
            continue
        general = d.get("general")
        if isinstance(general, dict) and "current_weekly_used_percent" in general:
            parsed = _parse_percent(general.get("current_weekly_used_percent"))
            if parsed is not None:
                return parsed
        if isinstance(general, list):
            for item in general:
                if isinstance(item, dict) and "current_weekly_used_percent" in item:
                    parsed = _parse_percent(item.get("current_weekly_used_percent"))
                    if parsed is not None:
                        return parsed
    # 2) dicts exposing the key, preferring a "general"-labelled entry
    candidates = [d for d in dicts if "current_weekly_used_percent" in d]
    for d in candidates:
        for key in ("name", "type", "plan", "key", "title", "label", "item", "model"):
            val = d.get(key)
            if isinstance(val, str) and "general" in val.lower():
                parsed = _parse_percent(d.get("current_weekly_used_percent"))
                if parsed is not None:
                    return parsed
    # 3) first item exposing the key
    for d in candidates:
        parsed = _parse_percent(d.get("current_weekly_used_percent"))
        if parsed is not None:
            return parsed
    return None


def _resolve_quota_url(config: Dict[str, Any]) -> str:
    base = config.get("quota_base_url")
    if isinstance(base, str) and base.strip():
        return base.strip().rstrip("/") + MINIMAX_REMAINS_PATH
    url = config.get("quota_url")
    if isinstance(url, str) and url.strip():
        return url.strip()
    return str(DEFAULT_MINIMAX_CONFIG["quota_url"])


def _validate_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _payload_preview(payload: Any, limit: int = 2000) -> Any:
    try:
        text = json.dumps(payload, ensure_ascii=False, default=str)
    except Exception:
        return str(payload)[:limit]
    if len(text) <= limit:
        return payload
    return {"_truncated": text[:limit]}


async def _probe_get(url: str, headers: Dict[str, str], http_client: Any) -> Any:
    if http_client is not None:
        try:
            return await http_client.get(url, headers=headers, timeout=MINIMAX_TIMEOUT_SECONDS)
        except TypeError:
            # Minimal injected clients may not accept a timeout kwarg.
            return await http_client.get(url, headers=headers)
    async with httpx.AsyncClient(timeout=MINIMAX_TIMEOUT_SECONDS, trust_env=False) as client:
        return await client.get(url, headers=headers)


async def run_minimax_priority(
    db: Database,
    mod: Dict[str, Any],
    now: int,
    tz_offset: int = 8,
    http_client: Any = None,
) -> Tuple[str, str, Dict[str, Any]]:
    """Probe MiniMax weekly quota and adjust channel priority; never on error."""
    now = int(now)
    config = dict(DEFAULT_MINIMAX_CONFIG)
    supplied = _as_dict(mod.get("config"))
    config.update(supplied)

    channel_id = _positive_int(config.get("channel_id"), int(DEFAULT_MINIMAX_CONFIG["channel_id"]))
    threshold = _float_or(config.get("threshold_percent"), float(DEFAULT_MINIMAX_CONFIG["threshold_percent"]))
    normal_priority = _int_or(config.get("normal_priority"), int(DEFAULT_MINIMAX_CONFIG["normal_priority"]))
    demote_priority = _int_or(config.get("demote_priority"), int(DEFAULT_MINIMAX_CONFIG["demote_priority"]))
    normal_priority = max(-1000, min(1000, normal_priority))
    demote_priority = max(-1000, min(1000, demote_priority))
    threshold = max(0.0, min(100.0, threshold))

    row = db.query_one("SELECT * FROM channels WHERE id=?", (channel_id,))
    if row is None:
        return (
            "skipped",
            "渠道 #%s 不存在，跳过 MiniMax 周额度探测" % channel_id,
            {"channel_id": channel_id, "reason": "channel_not_found", "changed": False},
        )
    channel_name = str(row.get("name") or "")
    key = str(row.get("key") or "").strip()
    before = int(row.get("priority") or 0)
    base_detail: Dict[str, Any] = {
        "channel_id": channel_id,
        "channel_name": channel_name,
        "threshold_percent": threshold,
        "normal_priority": normal_priority,
        "demote_priority": demote_priority,
        "priority_before": before,
        "priority_after": before,
        "changed": False,
    }
    if not key:
        return (
            "skipped",
            "渠道「%s」未配置 Key，跳过 MiniMax 周额度探测" % channel_name,
            dict(base_detail, reason="no_key"),
        )
    if key.lower() == "demo" or key.lower().startswith("demo-"):
        return (
            "skipped",
            "渠道「%s」使用 demo Key，跳过 MiniMax 周额度探测" % channel_name,
            dict(base_detail, reason="demo_key"),
        )

    url = _resolve_quota_url(config)
    base_detail["url"] = url
    if not _validate_http_url(url):
        msg = "%s: 额度探测 URL 无效（%s）" % (PROBE_ERROR_PREFIX, url[:200])
        _set_channel_last_error(db, channel_id, msg)
        return ("error", msg, dict(base_detail, error=msg, error_type="invalid_url"))

    headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
    try:
        resp = await _probe_get(url, headers, http_client)
    except Exception as exc:
        msg = "%s: %s" % (PROBE_ERROR_PREFIX, (str(exc) or exc.__class__.__name__)[:200])
        _set_channel_last_error(db, channel_id, msg)
        return (
            "error",
            msg,
            dict(base_detail, error=str(exc) or exc.__class__.__name__, error_type=exc.__class__.__name__),
        )

    status_code = int(getattr(resp, "status_code", 0) or 0)
    if status_code < 200 or status_code >= 300:
        msg = "%s: HTTP %s" % (PROBE_ERROR_PREFIX, status_code)
        _set_channel_last_error(db, channel_id, msg)
        return (
            "error",
            msg,
            dict(base_detail, error=msg, error_type="http_status", status_code=status_code),
        )

    try:
        payload = resp.json()
    except Exception as exc:
        msg = "%s: 响应不是有效 JSON" % PROBE_ERROR_PREFIX
        _set_channel_last_error(db, channel_id, msg)
        return (
            "error",
            msg,
            dict(base_detail, error=str(exc) or "invalid json", error_type="invalid_json"),
        )

    used = _extract_used_percent(payload)
    if used is None:
        msg = "%s: 无法解析周额度百分比（current_weekly_used_percent）" % PROBE_ERROR_PREFIX
        _set_channel_last_error(db, channel_id, msg)
        return (
            "error",
            msg,
            dict(
                base_detail,
                error=msg,
                error_type="parse_error",
                payload=_payload_preview(payload),
            ),
        )

    demote = used >= threshold
    target_priority = demote_priority if demote else normal_priority
    changed = before != target_priority
    if changed:
        try:
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE channels SET priority=?, updated_at=? WHERE id=?",
                    (target_priority, now, channel_id),
                )
        except Exception as exc:
            msg = "%s: 更新渠道优先级失败: %s" % (PROBE_ERROR_PREFIX, str(exc)[:200])
            logger.exception("failed to update MiniMax channel priority")
            return ("error", msg, dict(base_detail, error=str(exc), error_type="db_error"))
    _clear_probe_error(db, channel_id)

    pct_text = _fmt_pct(used)
    if changed and demote:
        summary = "MiniMax 周额度 %s%%，优先级 %s → %s（降级）" % (
            pct_text, before, target_priority
        )
    elif changed:
        summary = "MiniMax 周额度 %s%%，优先级 %s → %s（恢复）" % (
            pct_text, before, target_priority
        )
    elif demote:
        summary = "MiniMax 周额度 %s%%，保持降级优先级 %s" % (pct_text, target_priority)
    else:
        summary = "MiniMax 周额度 %s%%，保持优先级 %s" % (pct_text, target_priority)

    detail = dict(base_detail)
    detail.update(
        {
            "used_percent": round(float(used), 2),
            "threshold_percent": threshold,
            "priority_before": before,
            "priority_after": target_priority,
            "changed": changed,
            "action": "demote" if demote else "normal",
            "payload": _payload_preview(payload),
        }
    )
    return ("ok", summary, detail)


# ---------------------------------------------------------------------------
# Dispatcher + config validation (used by service)
# ---------------------------------------------------------------------------

async def run_builtin(
    mod: Dict[str, Any],
    db: Database,
    settings: Any = None,
    http_client: Any = None,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
) -> Tuple[str, str, Dict[str, Any]]:
    """Dispatch a builtin mod by ``builtin_key``; returns (status, summary, detail)."""
    now_i = int(now) if now is not None else now_ts()
    if tz_offset is None:
        fallback_tz = int(getattr(settings, "timezone_offset", 8) or 8)
        try:
            tz_offset = get_timezone_offset(db, fallback_tz)
        except Exception:
            tz_offset = fallback_tz
    key = str(mod.get("builtin_key") or "")
    try:
        if key == "subscription_reset":
            return run_subscription_reset(db, mod, now_i, int(tz_offset))
        if key == "daily_cap":
            return run_daily_cap(db, mod, now_i, int(tz_offset))
        if key == "minimax_priority":
            return await run_minimax_priority(db, mod, now_i, int(tz_offset), http_client=http_client)
    except Exception:
        raise
    return (
        "error",
        "未知内置规则: %s" % (key or "(空)"),
        {"builtin_key": key, "error": "unknown_builtin"},
    )


def validate_builtin_config(builtin_key: str, config: Any) -> Dict[str, Any]:
    """Validate a builtin rule config; raises ValueError with Chinese message.

    Returns a shallow copy of the (possibly partial) config.  Missing keys fall
    back to defaults at run time.
    """
    if builtin_key == "daily_cap":
        if config is None:
            return dict(DEFAULT_DAILY_CAP_CONFIG)
        if not isinstance(config, dict):
            raise ValueError("config 必须是 JSON 对象")
        out = dict(config)
        if "threshold_quota" in out:
            raise ValueError(
                "每日预算封顶已改为按成员每日预算执行，旧 threshold_quota 不再生效；"
                "每日预算请到「成员管理」中逐人修改（来源：active 日订阅的 amount_total > 0），"
                "config 可留空 {} 或保持 {\"mode\": \"employee_daily_budget\"}"
            )
        unknown = sorted(k for k in out if k != "mode")
        if unknown:
            raise ValueError(
                "每日预算封顶规则无需配置，不支持字段: %s；仅可选 mode=\"employee_daily_budget\"，"
                "每日预算请在「成员管理」中逐人设置" % ", ".join(str(k) for k in unknown)
            )
        mode = out.get("mode", DAILY_CAP_MODE)
        if mode != DAILY_CAP_MODE:
            raise ValueError(
                "每日预算封顶 mode 仅支持 \"%s\"（当前 %r）" % (DAILY_CAP_MODE, mode)
            )
        return dict(DEFAULT_DAILY_CAP_CONFIG)
    if config is None:
        return {}
    if not isinstance(config, dict):
        raise ValueError("config 必须是 JSON 对象")
    out = dict(config)
    if builtin_key == "minimax_priority":
        if "channel_id" in out:
            value = out.get("channel_id")
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError("MiniMax 探测 channel_id 必须为正整数")
        if "threshold_percent" in out:
            value = out.get("threshold_percent")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("MiniMax 探测 threshold_percent 必须为数字（0–100）")
            try:
                num = float(value)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("MiniMax 探测 threshold_percent 必须为数字（0–100）")
            if not (0.0 <= num <= 100.0):
                raise ValueError("MiniMax 探测 threshold_percent 必须在 0–100 之间")
        for key in ("normal_priority", "demote_priority"):
            if key in out:
                value = out.get(key)
                if isinstance(value, bool) or not isinstance(value, int) or value < -1000 or value > 1000:
                    raise ValueError("MiniMax 探测 %s 必须为 -1000–1000 的整数" % key)
        for key in ("quota_url", "quota_base_url"):
            if key in out:
                value = out.get(key)
                if not isinstance(value, str):
                    raise ValueError("MiniMax 探测 %s 必须为字符串" % key)
                text = value.strip()
                if len(text) > 500:
                    raise ValueError("MiniMax 探测 %s 过长（上限 500 字符）" % key)
                if text and not _validate_http_url(text):
                    raise ValueError("MiniMax 探测 %s 必须为 http(s) URL 或留空" % key)
    return out
