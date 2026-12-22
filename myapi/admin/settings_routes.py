"""System settings: billing expressions, routing, defaults, health."""

from __future__ import annotations

import json
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, Request

from .. import __version__, defaults
from ..auth import get_current_admin
from ..db import (
    Database,
    get_int_option,
    get_json_option,
    get_option,
    get_quota_per_unit,
    get_timezone_offset,
    set_json_option,
    set_option,
)
from ..errors import ApiError
from ..health import build_health
from ..timeutil import now_ts
from .common import (
    audit,
    body_dict,
    ensure_str,
    get_default_plan,
    parse_int,
    parse_money,
    request_ip,
    yuan_to_quota,
)

router = APIRouter(prefix="/api/admin", tags=["settings"])

VARIABLES = [
    {"name": "p", "label": "非缓存输入 tokens（含缓存写入）"},
    {"name": "c", "label": "输出 tokens"},
    {"name": "cr", "label": "缓存命中读取 tokens"},
]
FUNCTIONS = [
    {"name": "weekday([tz])", "label": "星期几（周一=1 … 周日=7）"},
    {"name": "hour([tz])", "label": "本地小时（0–23）"},
    {"name": "tier(name, expr)", "label": "设置计费时段名称并返回 expr 的数值"},
]


def _billing_module():
    from .. import billing

    return billing


def _trim_number(value: Any) -> str:
    try:
        text = format(Decimal(str(value)).normalize(), "f")
    except Exception:
        text = str(value)
    return text


def _quota_per_unit_lock_reason(db: Database) -> str:
    """Return why quota_per_unit cannot be changed, or '' when the DB is pristine.

    Changing qpu reinterprets every stored quota value in CNY, so it is only safe
    before any real business data exists. The bootstrap admin and the single
    auto-seeded default plan are configuration, not history: the default plan is
    rescaled to keep its CNY value/name stable. Any usage, subscription, log or
    additional plan locks the setting.
    """
    checks = (
        ("已有用量日志", "SELECT 1 FROM logs LIMIT 1"),
        ("已有成员订阅", "SELECT 1 FROM user_subscriptions LIMIT 1"),
        ("已有令牌用量", "SELECT 1 FROM tokens WHERE used_quota > 0 OR remain_quota != 0 LIMIT 1"),
        ("已有用户额度", "SELECT 1 FROM users WHERE used_quota > 0 OR quota != 0 LIMIT 1"),
    )
    for label, sql in checks:
        if db.query_one(sql) is not None:
            return label
    plan = get_default_plan(db)
    default_id = int(plan["id"]) if plan else 0
    other_plans = [
        int(row["id"])
        for row in db.query("SELECT id FROM subscription_plans")
        if int(row["id"]) != default_id
    ]
    if other_plans:
        return "已有自定义套餐"
    return ""


def _settings_payload(db: Database, request: Request) -> Dict[str, Any]:
    qpu = get_quota_per_unit(db)
    tz = get_timezone_offset(db)
    site_name = get_option(db, "site.name") or defaults.DEFAULT_SITE_NAME
    plan = get_default_plan(db)
    default_budget = round(float(plan.get("amount_total") or 0) / float(qpu), 2) if plan else 0.0
    billing_mod = _billing_module()
    try:
        bcfg = billing_mod.get_billing_config(db)
    except Exception:
        bcfg = {
            "quota_per_unit": qpu,
            "default_expr": defaults.DEFAULT_BILLING_FALLBACK,
            "expressions": {defaults.DEFAULT_MODEL_NAME: defaults.DEFAULT_BILLING_EXPR_MODEL},
        }
    expressions = bcfg.get("expressions") or {}
    default_expr = bcfg.get("default_expr") or defaults.DEFAULT_BILLING_FALLBACK
    # The default-expression editor is the only billing input on the settings
    # page now; per-model pricing lives in model management. Estimate the sample
    # from the default fallback expression so it never reflects an arbitrary
    # model's custom price.
    sample_expr = default_expr
    sample: Optional[Dict[str, Any]] = None
    try:
        result = billing_mod.evaluate_expr(
            sample_expr, p=1_000_000, c=100_000, cr=500_000, at=now_ts(), tz_offset=tz
        )
        sample = {
            "p": 1_000_000,
            "c": 100_000,
            "cr": 500_000,
            "expression": sample_expr,
            "quota": int(result.quota),
            "yuan": round(float(result.quota) / float(qpu), 4),
            "tier": result.tier or "default",
        }
    except Exception:
        sample = None

    return {
        "site_name": site_name,
        "version": __version__,
        "timezone_offset": tz,
        "quota_per_unit": qpu,
        "default_daily_budget": default_budget,
        "default_plan_name": plan.get("name") if plan else "",
        "default_plan_id": int(plan["id"]) if plan else None,
        "billing": {
            "default_expr": default_expr,
            "expressions": expressions,
            "source": "default",
            "variables": VARIABLES,
            "functions": FUNCTIONS,
            "sample": sample,
        },
        "routing": {
            "auto_ban_threshold": get_int_option(db, "routing.auto_ban_threshold", defaults.DEFAULT_AUTO_BAN_THRESHOLD),
            "auto_ban_cooldown_sec": get_int_option(db, "routing.auto_ban_cooldown_sec", defaults.DEFAULT_AUTO_BAN_COOLDOWN),
        },
        "health": build_health(request.app),
    }


@router.get("/settings")
def get_settings(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    return _settings_payload(request.app.state.db, request)


@router.put("/settings")
def update_settings(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    body = body_dict(payload)
    changed: List[str] = []
    option_updates: Dict[str, str] = {}
    json_updates: Dict[str, Any] = {}

    current_qpu = get_quota_per_unit(db)
    new_qpu = current_qpu
    new_budget_dec: Optional[Decimal] = None

    if "site_name" in body:
        option_updates["site.name"] = ensure_str(body.get("site_name"), "站点名称", 1, 40)
        changed.append("site_name")
    if "timezone_offset" in body:
        tz = parse_int(body.get("timezone_offset"), "时区偏移", -12, 14)
        option_updates["timezone_offset"] = str(tz)
        changed.append("timezone_offset")
    if "quota_per_unit" in body:
        new_qpu = parse_int(body.get("quota_per_unit"), "每元 quota", 1, 1_000_000_000)
        option_updates["billing.quota_per_unit"] = str(new_qpu)
        changed.append("quota_per_unit")
    if "default_daily_budget" in body:
        new_budget_dec = parse_money(body.get("default_daily_budget"), "默认每日预算", 0, 1_000_000_000)
        option_updates["default.daily_budget_yuan"] = _trim_number(new_budget_dec)
        changed.append("default_daily_budget")

    if "billing" in body:
        billing_body = body.get("billing")
        if not isinstance(billing_body, dict):
            raise ApiError(400, "billing 必须是对象", "invalid_billing")
        billing_mod = _billing_module()
        BillingError = billing_mod.BillingError
        if "default_expr" in billing_body:
            expr = billing_body.get("default_expr")
            if not isinstance(expr, str) or not expr.strip():
                raise ApiError(400, "默认计费表达式不能为空", "invalid_billing_expr")
            try:
                billing_mod.validate_expr(expr)
            except BillingError as exc:
                raise ApiError(400, "默认计费表达式无效：%s" % str(exc), "invalid_billing_expr")
            option_updates["billing.default_expr"] = expr.strip()
            changed.append("billing.default_expr")
        if "expressions" in billing_body:
            exprs = billing_body.get("expressions")
            if not isinstance(exprs, dict):
                raise ApiError(400, "模型计费表达式必须是 模型→表达式 的对象", "invalid_billing_expr")
            cleaned: Dict[str, str] = {}
            for model, expr in exprs.items():
                model_name = str(model).strip()
                if not model_name or len(model_name) > 128:
                    raise ApiError(400, "模型名称无效：%s" % str(model)[:40], "invalid_billing_expr")
                if not isinstance(expr, str) or not expr.strip():
                    raise ApiError(400, "模型 %s 的计费表达式不能为空" % model_name, "invalid_billing_expr")
                try:
                    billing_mod.validate_expr(expr)
                except BillingError as exc:
                    raise ApiError(400, "模型 %s 的计费表达式无效：%s" % (model_name, str(exc)), "invalid_billing_expr")
                cleaned[model_name] = expr.strip()
            json_updates["billing.expressions"] = cleaned
            changed.append("billing.expressions")

    if "routing" in body:
        routing_body = body.get("routing")
        if not isinstance(routing_body, dict):
            raise ApiError(400, "routing 必须是对象", "invalid_routing")
        if "auto_ban_threshold" in routing_body:
            threshold = parse_int(routing_body.get("auto_ban_threshold"), "自动熔断阈值", 1, 100)
            option_updates["routing.auto_ban_threshold"] = str(threshold)
            changed.append("routing.auto_ban_threshold")
        if "auto_ban_cooldown_sec" in routing_body:
            cooldown = parse_int(routing_body.get("auto_ban_cooldown_sec"), "熔断冷却秒数", 0, 86400)
            option_updates["routing.auto_ban_cooldown_sec"] = str(cooldown)
            changed.append("routing.auto_ban_cooldown_sec")

    if not changed:
        result = _settings_payload(db, request)
        result["message"] = "没有需要保存的变更"
        return result

    qpu_changed = new_qpu != current_qpu
    if qpu_changed:
        reason = _quota_per_unit_lock_reason(db)
        if reason:
            raise ApiError(
                409,
                "已有历史数据时不可修改 quota_per_unit；请重新导入或新建库（原因：%s）" % reason,
                "quota_per_unit_locked",
            )

    now = now_ts()
    new_budget_quota: Optional[int] = None
    if new_budget_dec is not None:
        new_budget_quota = yuan_to_quota(new_budget_dec, new_qpu)

    with db.transaction() as conn:
        for key, value in option_updates.items():
            conn.execute(
                "INSERT INTO options(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, now),
            )
        for key, value in json_updates.items():
            conn.execute(
                "INSERT INTO options(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, json.dumps(value, ensure_ascii=False, separators=(",", ":")), now),
            )
        if new_budget_quota is not None and new_budget_dec is not None:
            plan = get_default_plan(db)
            plan_id = int(plan["id"])
            plan_name = "每日 ¥%s" % _trim_number(new_budget_dec)
            conn.execute(
                "UPDATE subscription_plans SET name=?, amount_total=? WHERE id=?",
                (plan_name, new_budget_quota, plan_id),
            )
        elif qpu_changed:
            # No explicit default budget: keep the auto-seeded default plan's CNY
            # value/name stable by rescaling its quota amount to the new qpu.
            plan = get_default_plan(db)
            if plan is not None:
                old_amount = Decimal(int(plan.get("amount_total") or 0))
                new_amount = int(
                    (old_amount * Decimal(new_qpu) / Decimal(current_qpu)).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
                conn.execute(
                    "UPDATE subscription_plans SET amount_total=? WHERE id=?",
                    (new_amount, int(plan["id"])),
                )

    audit(db, admin, "settings.update", "settings", "", "更新系统设置：" + "、".join(changed),
          {"fields": changed}, ip=request_ip(request))
    result = _settings_payload(db, request)
    result["message"] = "设置已保存"
    return result
