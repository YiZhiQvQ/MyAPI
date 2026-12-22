"""Shared helpers for admin routes."""

from __future__ import annotations

import ipaddress
import json
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import Request

from .. import defaults
from ..auth import get_active_subscription, get_budget_state, get_client_ip
from ..db import (
    Database,
    get_int_option,
    get_quota_per_unit,
    get_timezone_offset,
)
from ..errors import ApiError
from ..timeutil import (
    add_days,
    date_to_start_ts,
    next_period_start_ts,
    now_ts,
    period_start_ts,
    ts_to_date,
)


def actor_name(actor: Dict[str, Any]) -> str:
    return str(actor.get("username") or "管理员")


def audit(
    db: Database,
    actor: Optional[Dict[str, Any]],
    action: str,
    target_type: str = "",
    target_id: Any = "",
    summary: str = "",
    detail: Optional[Dict[str, Any]] = None,
    ip: str = "",
) -> None:
    try:
        db.execute(
            "INSERT INTO audit_logs(actor_id, actor_name, action, target_type, target_id, summary, detail, ip, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(actor["id"]) if actor and actor.get("id") is not None else None,
                actor_name(actor) if actor else "",
                action,
                target_type,
                str(target_id) if target_id is not None else "",
                summary[:500],
                json.dumps(detail or {}, ensure_ascii=False, separators=(",", ":")),
                (ip or "")[:128],
                now_ts(),
            ),
        )
    except Exception:
        # Audit failures must never break the actual operation.
        pass


def body_dict(payload: Any) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ApiError(400, "请求体必须是 JSON 对象", "invalid_request")
    return payload


def parse_int(value: Any, field: str, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    if isinstance(value, bool) or value is None:
        raise ApiError(400, "%s 必须是整数" % field)
    try:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError
        result = int(str(value).strip())
    except (TypeError, ValueError):
        raise ApiError(400, "%s 必须是整数" % field)
    if minimum is not None and result < minimum:
        raise ApiError(400, "%s 不能小于 %s" % (field, minimum))
    if maximum is not None and result > maximum:
        raise ApiError(400, "%s 不能大于 %s" % (field, maximum))
    return result


MAX_SQLITE_ID = 2 ** 63 - 1
MIN_SQLITE_ID = -(2 ** 63)


def parse_id(value: Any, field: str = "ID") -> int:
    """Validate a signed-64-bit SQLite id without letting huge ints reach SQLite.

    Python ints are unbounded, but sqlite3 raises OverflowError when binding a
    value outside signed 64-bit range. Path/query/body ids are validated here so
    callers get a clean 400 instead of a 500; non-numeric ids are rejected too.
    Negative/zero ids stay valid inputs (they simply match no row -> 404/empty),
    preserving the existing filter semantics.
    """
    if isinstance(value, bool) or value is None:
        raise ApiError(400, "%s 无效" % field, "invalid_id")
    try:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError
        result = int(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        raise ApiError(400, "%s 无效" % field, "invalid_id")
    if result < MIN_SQLITE_ID or result > MAX_SQLITE_ID:
        raise ApiError(400, "%s 无效或超出范围" % field, "invalid_id")
    return result


def parse_money(value: Any, field: str, minimum: float = 0.0, maximum: float = 1_000_000_000.0) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ApiError(400, "%s 必须是数字" % field)
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise ApiError(400, "%s 必须是数字" % field)
    if not dec.is_finite():
        raise ApiError(400, "%s 必须是有效数字" % field)
    if dec < Decimal(str(minimum)) or dec > Decimal(str(maximum)):
        raise ApiError(400, "%s 需在 %s–%s 之间" % (field, _trim(minimum), _trim(maximum)))
    return dec


def _trim(value: Any) -> str:
    try:
        dec = Decimal(str(value))
    except Exception:
        return str(value)
    text = format(dec.normalize(), "f")
    return text


def yuan_to_quota(yuan: Any, quota_per_unit: int) -> int:
    dec = Decimal(str(yuan))
    value = dec * Decimal(int(quota_per_unit))
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def quota_to_yuan(quota: Any, quota_per_unit: int) -> float:
    return round(float(quota or 0) / float(quota_per_unit or 1), 4)


def parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    return default


def clean_text(value: Any, max_len: int = 200) -> str:
    if value is None:
        return ""
    return str(value).strip()[:max_len]


def ensure_str(value: Any, field: str, min_len: int = 1, max_len: int = 200) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "%s 格式无效" % field)
    text = value.strip()
    if len(text) < min_len:
        raise ApiError(400, "%s 不能为空" % field)
    if len(text) > max_len:
        raise ApiError(400, "%s 过长（最多 %d 个字符）" % (field, max_len))
    return text


def split_csv_list(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
    else:
        items = [x.strip() for x in re.split(r"[\s,]+", str(raw)) if x.strip()]
    out: List[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return out


def validate_allow_ips(raw: Any) -> str:
    """Validate comma/newline/space separated CIDRs or IPs.

    Returns the list **as the admin typed it** (line breaks, commas/spaces and
    bare IPs preserved) after validating every entry.  Only CRLF line endings
    and trailing whitespace are normalized.  The whitelist is enforced by
    splitting on whitespace/commas (``auth._split_list``), so rewriting bare
    IPs to ``/32`` or flattening newlines into commas was unnecessary — and it
    made the token edit form impossible to keep in the formatting the admin
    entered (every save rewrote it).
    """
    if raw is None:
        return ""
    if isinstance(raw, (list, tuple)):
        text = "\n".join(str(x).strip() for x in raw if str(x).strip())
    else:
        text = str(raw).replace("\r\n", "\n").replace("\r", "\n")
    text = "\n".join(line.rstrip() for line in text.split("\n")).strip()
    if not text:
        return ""
    parts = [p for p in re.split(r"[\s,]+", text) if p]
    for part in parts:
        try:
            ipaddress.ip_network(part, strict=False)
        except ValueError:
            raise ApiError(
                400,
                "IP 白名单格式无效：%s（请填写 IP 或 CIDR，例如 192.168.0.0/16）" % part,
            )
    return text


def get_default_plan(db: Database) -> Dict[str, Any]:
    plan_id = get_int_option(db, "default_plan_id", 0)
    plan = None
    if plan_id:
        plan = db.query_one("SELECT * FROM subscription_plans WHERE id=?", (plan_id,))
    if plan is None:
        plan = db.query_one(
            "SELECT * FROM subscription_plans WHERE enabled=1 ORDER BY CASE WHEN reset_period='day' THEN 0 ELSE 1 END, id LIMIT 1"
        )
    if plan is None:
        now = now_ts()
        qpu = get_quota_per_unit(db)
        budget_yuan = get_int_option(db, "default.daily_budget_yuan", defaults.DEFAULT_DAILY_BUDGET_YUAN)
        budget = budget_yuan * qpu
        cur = db.execute(
            "INSERT INTO subscription_plans(name, amount_total, reset_period, price_cents, description, enabled, created_at) "
            "VALUES(?, ?, 'day', 0, '默认每日额度', 1, ?)",
            ("每日 ¥%s" % budget_yuan, budget, now),
        )
        plan = db.query_one("SELECT * FROM subscription_plans WHERE id=?", (cur,))
    return plan


def create_subscription_in_tx(
    conn: Any,
    user_id: int,
    plan: Dict[str, Any],
    amount_total: Optional[int] = None,
    now: Optional[int] = None,
    tz_offset: int = 8,
) -> int:
    current = int(now) if now else now_ts()
    period = str(plan.get("reset_period") or "day")
    amount = int(amount_total if amount_total is not None else plan.get("amount_total") or 0)
    next_reset = next_period_start_ts(current, period, tz_offset) if period != "never" else 0
    period_start = period_start_ts(current, period, tz_offset) if period != "never" else 0
    cur = conn.execute(
        "INSERT INTO user_subscriptions(user_id, plan_id, amount_total, amount_used, quota_reset_period, "
        "status, start_time, end_time, last_reset_at, next_reset_at, created_at, updated_at) "
        "VALUES(?, ?, ?, 0, ?, 1, ?, 0, ?, ?, ?, ?)",
        (user_id, plan.get("id"), amount, period, current, period_start, next_reset, current, current),
    )
    return int(cur.lastrowid)


def ensure_subscription(
    conn: Any,
    db: Database,
    user_id: int,
    amount_total: int,
    now: int,
    tz_offset: int,
) -> int:
    """Return the active subscription id, creating a default-plan one if absent."""
    sub = conn.execute(
        "SELECT id FROM user_subscriptions WHERE user_id=? AND status=1 "
        "AND start_time<=? AND (end_time=0 OR end_time>?) ORDER BY id DESC LIMIT 1",
        (user_id, now, now),
    ).fetchone()
    if sub is not None:
        return int(sub["id"])
    plan = get_default_plan(db)
    return create_subscription_in_tx(
        conn, user_id, plan, amount_total=amount_total, now=now, tz_offset=tz_offset
    )


def employee_summary(db: Database, user_id: int, now: Optional[int] = None) -> Optional[Dict[str, Any]]:
    from ..analytics import get_employees

    data = get_employees(db, {}, now=now)
    for item in data["items"]:
        if int(item["id"]) == int(user_id):
            return item
    return None


def token_mask_info(key: str) -> Dict[str, str]:
    from ..auth import mask_key

    return {"masked_key": mask_key(key or "")}


def request_ip(request: Request) -> str:
    settings = getattr(request.app.state, "settings", None)
    return get_client_ip(request, bool(getattr(settings, "trust_proxy", False)))


class LoginLimiter:
    """Tiny in-memory login failure limiter (8 failures / 5 minutes per IP)."""

    def __init__(self, max_failures: int = 8, window_seconds: int = 300):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: Dict[str, List[float]] = {}
        self._lock = None

    def _now(self) -> float:
        import time

        return time.time()

    def _prune(self, key: str) -> List[float]:
        now = self._now()
        items = [t for t in self._failures.get(key, []) if now - t < self.window_seconds]
        if items:
            self._failures[key] = items
        else:
            self._failures.pop(key, None)
        return items

    def blocked(self, ip: str) -> bool:
        return len(self._prune(ip or "unknown")) >= self.max_failures

    def failure(self, ip: str) -> None:
        key = ip or "unknown"
        items = self._prune(key)
        items.append(self._now())
        self._failures[key] = items

    def success(self, ip: str) -> None:
        self._failures.pop(ip or "unknown", None)


login_limiter = LoginLimiter()


__all__ = [
    "actor_name", "audit", "body_dict", "parse_int", "parse_id", "MAX_SQLITE_ID", "MIN_SQLITE_ID", "parse_money", "yuan_to_quota",
    "quota_to_yuan", "parse_bool", "clean_text", "ensure_str", "split_csv_list",
    "validate_allow_ips", "get_default_plan", "create_subscription_in_tx",
    "ensure_subscription", "employee_summary", "token_mask_info", "request_ip",
    "login_limiter",
]
