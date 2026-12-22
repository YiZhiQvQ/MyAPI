"""Admin API for flexible budgets (v1.4.5) and channel quota display."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Body, Depends, Query, Request

from .. import budgets, channel_quota
from ..auth import get_current_admin
from ..db import Database, get_quota_per_unit, get_timezone_offset
from ..errors import ApiError
from ..timeutil import now_ts
from .common import audit, body_dict, parse_id, parse_money, request_ip, yuan_to_quota

router = APIRouter(prefix="/api/admin", tags=["budgets"])

_SCOPE_LABELS = {"global": "全站总预算", "member": "成员预算"}
_MISSING = object()
_MONEY_RE = re.compile(r"^\d+(?:\.\d{1,2})?$")


def _qpu(db: Database) -> int:
    try:
        return int(get_quota_per_unit(db))
    except Exception:
        return 1_000_000


def _yuan_text(quota: Any, qpu: int) -> str:
    try:
        value = float(quota or 0) / float(qpu or 1_000_000)
    except (TypeError, ValueError, ZeroDivisionError):
        value = 0.0
    if abs(value - round(value)) < 1e-9:
        return "¥%d" % int(round(value))
    return ("¥%.2f" % value).rstrip("0").rstrip(".")


def _amounts_summary(amounts: Dict[str, int], qpu: int) -> str:
    parts = []
    for p in budgets.PERIODS:
        if p in amounts:
            parts.append("%s %s" % (budgets.PERIOD_LABELS[p], _yuan_text(amounts[p], qpu)))
    return "；".join(parts) if parts else "未设置"


def _amounts_for_audit(amounts: Dict[str, int], qpu: int) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for p in budgets.PERIODS:
        if p in amounts:
            out[p] = round(float(amounts[p] or 0) / float(qpu or 1_000_000), 2)
    return out


def _parse_rules_payload(db: Database, raw: Any) -> List[Tuple[str, int]]:
    """Validate the ``rules`` array from JSON and convert yuan -> quota.

    Items whose ``amount`` is null / empty are treated as "not enabled" and
    skipped, so a client may send all three period slots.  Amounts must be
    non-negative numbers (0 is allowed and blocks immediately).
    """
    if raw is _MISSING or raw is None:
        raise ApiError(
            400, "请求体必须包含 rules 数组（清空规则请传 rules: []）", "invalid_budget_rules"
        )
    if not isinstance(raw, list):
        raise ApiError(400, "预算规则必须是数组", "invalid_budget_rules")
    if len(raw) > len(budgets.PERIODS):
        raise ApiError(400, "预算规则最多 3 条（5 小时 / 1 天 / 1 个月）", "too_many_budget_rules")
    qpu = _qpu(db)
    pairs: List[Tuple[str, int]] = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ApiError(400, "每条预算规则必须是 JSON 对象", "invalid_budget_rules")
        period = str(item.get("period") or "").strip().lower()
        if period not in budgets.PERIODS:
            raise ApiError(
                400,
                "预算周期仅支持 5h / 1d / 1m（5 小时 / 1 天 / 1 个月）",
                "invalid_budget_period",
            )
        if period in seen:
            raise ApiError(
                400,
                "预算周期重复：%s（%s）" % (period, budgets.PERIOD_LABELS[period]),
                "duplicate_budget_period",
            )
        seen.add(period)
        label = budgets.PERIOD_LABELS[period]
        amount = item.get("amount", item.get("amount_yuan", _MISSING))
        if amount is _MISSING:
            raise ApiError(
                400,
                "「%s」预算必须提供 amount（不启用该周期请从 rules 中移除，或显式传 null / 空串）" % label,
                "invalid_budget_amount",
            )
        if amount is None or (isinstance(amount, str) and not amount.strip()):
            continue
        if isinstance(amount, bool) or not isinstance(amount, (int, float, str)):
            raise ApiError(400, "「%s」预算金额必须是数字" % label, "invalid_budget_amount")
        text = str(amount).strip()
        if not _MONEY_RE.match(text):
            raise ApiError(
                400,
                "「%s」预算金额格式无效：需为 0–1,000,000,000 元，最多两位小数" % label,
                "invalid_budget_amount",
            )
        dec = Decimal(text)
        if dec > Decimal("1000000000"):
            raise ApiError(400, "「%s」预算金额不能大于 1,000,000,000 元" % label, "invalid_budget_amount")
        pairs.append((period, yuan_to_quota(dec, qpu)))
        if dec > 0 and pairs[-1][1] <= 0:
            raise ApiError(
                400,
                "「%s」预算金额过小：按当前 quota_per_unit 折算不足 1 quota，请调大金额" % label,
                "invalid_budget_amount",
            )
    return pairs


def _member_view(overview: Dict[str, Any], user_id: int) -> Optional[Dict[str, Any]]:
    for m in overview.get("members", []):
        if int(m.get("id") or 0) == int(user_id):
            return m
    return None


@router.get("/budgets")
def get_budgets(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    """Budget management overview (global rules + per-member 5h/1d/1m rules).

    Also lazily maps legacy active daily/monthly subscriptions to member rules
    for members that have no rules yet (e.g. a member just created through the
    legacy employee API), so new members show up with their default budget.
    """
    db: Database = request.app.state.db
    try:
        budgets.sync_legacy_subscription_rules(db)
    except Exception:
        # A sync failure must not hide the budget overview; legacy gate stays.
        import logging

        logging.getLogger("myapi.budgets").exception("legacy subscription -> rule sync failed")
    return budgets.get_overview(db)


@router.put("/budgets/global")
def put_global_budget(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    body = body_dict(payload)
    pairs = _parse_rules_payload(db, body.get("rules", _MISSING))
    now = now_ts()
    qpu = _qpu(db)
    delta = budgets.set_global_rules(db, pairs, now=now)
    audit(
        db,
        admin,
        "budget.global_update",
        "budget",
        "global",
        "更新全站总预算：%s" % _amounts_summary(delta["after_amounts"], qpu),
        {
            "before": _amounts_for_audit(delta["before_amounts"], qpu),
            "after": _amounts_for_audit(delta["after_amounts"], qpu),
        },
        ip=request_ip(request),
    )
    overview = budgets.get_overview(db, now=now)
    changed = delta["before_amounts"] != delta["after_amounts"]
    return {
        "ok": True,
        "message": "全站总预算已保存" if changed else "全站总预算未变化",
        "changed": changed,
        "global": overview["global"],
        "summary": overview["summary"],
    }


@router.put("/budgets/members/{employee_id}")
def put_member_budget(
    employee_id: int,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    uid = parse_id(employee_id, "成员 ID")
    body = body_dict(payload)
    user = db.query_one("SELECT id, username, display_name, role FROM users WHERE id=?", (uid,))
    if user is None:
        raise ApiError(404, "成员不存在", "not_found")
    if int(user.get("role") or 0) >= 100:
        raise ApiError(400, "管理员不受成员预算限制，无需设置成员预算", "admin_exempt")
    pairs = _parse_rules_payload(db, body.get("rules", _MISSING))
    now = now_ts()
    qpu = _qpu(db)
    name = str(user.get("display_name") or user.get("username") or ("成员 #%d" % uid))
    try:
        delta = budgets.set_member_rules(
            db, uid, pairs, now=now,
            tz_offset=get_timezone_offset(db), qpu=qpu,
        )
    except budgets.BudgetError as exc:
        raise ApiError(exc.status, exc.message, exc.code)
    before_text = _amounts_summary(delta["before_amounts"], qpu)
    after_text = _amounts_summary(delta["after_amounts"], qpu)
    changed = delta["before_amounts"] != delta["after_amounts"]
    if delta["after_amounts"]:
        summary = "调整成员「%s」预算：%s" % (name, after_text)
    else:
        summary = "清除成员「%s」的预算规则（原：%s）" % (name, before_text)
    audit(
        db,
        admin,
        "budget.member_update",
        "employee",
        uid,
        summary,
        {
            "user_id": uid,
            "before": _amounts_for_audit(delta["before_amounts"], qpu),
            "after": _amounts_for_audit(delta["after_amounts"], qpu),
            "restored_tokens": int(delta.get("restored_tokens") or 0),
        },
        ip=request_ip(request),
    )
    overview = budgets.get_overview(db, now=now)
    message = ("成员预算已保存" if changed else "成员预算未变化")
    if delta.get("restored_tokens"):
        message += "；已恢复 %d 个因预算停用的令牌" % int(delta["restored_tokens"])
    return {
        "ok": True,
        "message": message,
        "changed": changed,
        "member": _member_view(overview, uid),
        "summary": overview["summary"],
    }


@router.post("/budgets/reset")
def post_budget_reset(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    body = body_dict(payload)
    scope = str(body.get("scope") or "").strip().lower()
    period = str(body.get("period") or "all").strip().lower()
    raw_uid = body.get("user_id", body.get("employee_id"))
    uid: Optional[int] = None
    user: Optional[Dict[str, Any]] = None
    if scope == "member":
        if raw_uid is None:
            raise ApiError(400, "重置成员预算用量时必须提供 user_id", "invalid_request")
        uid = parse_id(raw_uid, "成员 ID")
        user = db.query_one("SELECT id, username, display_name, role FROM users WHERE id=?", (uid,))
        if user is None:
            raise ApiError(404, "成员不存在", "not_found")
        if int(user.get("role") or 0) >= 100:
            raise ApiError(400, "管理员不受成员预算限制", "admin_exempt")
    elif scope != "global":
        raise ApiError(400, "预算范围仅支持 global / member", "invalid_budget_scope")
    now = now_ts()
    try:
        result = budgets.reset_rules(
            db, scope, period=period, user_id=uid, now=now,
            tz_offset=get_timezone_offset(db),
        )
    except budgets.BudgetError as exc:
        raise ApiError(exc.status, exc.message, exc.code)
    labels = "、".join(budgets.PERIOD_LABELS.get(p, p) for p in result["reset_periods"])
    if scope == "global":
        summary = "重置全站总预算用量：%s" % labels
    else:
        name = str((user or {}).get("display_name") or (user or {}).get("username") or ("成员 #%s" % uid))
        summary = "重置成员「%s」预算用量：%s" % (name, labels)
    audit(
        db,
        admin,
        "budget.reset",
        "employee" if scope == "member" else "budget",
        uid if scope == "member" else "global",
        summary,
        {
            "scope": scope,
            "user_id": uid or 0,
            "period": period,
            "periods": result["reset_periods"],
            "restored_tokens": int(result.get("restored_tokens") or 0),
        },
        ip=request_ip(request),
    )
    message = "已重置预算用量（%s）" % labels
    if result.get("restored_tokens"):
        message += "；已恢复 %d 个因预算停用的令牌" % int(result["restored_tokens"])
    return {
        "ok": True,
        "message": message,
        "reset": {
            "scope": scope,
            "user_id": uid or 0,
            "periods": result["reset_periods"],
            "restored_tokens": int(result.get("restored_tokens") or 0),
        },
    }


@router.get("/channel-quotas")
async def get_channel_quotas(
    request: Request,
    refresh: int = Query(0, ge=0, le=1),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    """Query upstream channel quotas for the dashboard / channel cards.

    DeepSeek -> remaining account balance (CNY); MiniMax -> current weekly
    used-percent; unsupported/custom providers or failed probes -> ``暂无``.
    Results are cached briefly (see channel_quota.CACHE_TTL_SECONDS); pass
    ``?refresh=1`` to bypass the cache.
    """
    db: Database = request.app.state.db
    http_client = getattr(request.app.state, "http_client", None)
    try:
        return await channel_quota.get_channel_quotas(
            db, http_client=http_client, force_refresh=bool(refresh),
        )
    except Exception:
        import logging

        logging.getLogger("myapi.budgets").exception("channel quota query endpoint failed")
        return {
            "items": [],
            "generated_at": now_ts(),
            "cached": False,
            "error": "channel_quota_failed",
        }
