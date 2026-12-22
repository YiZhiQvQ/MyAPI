"""Employee & daily-budget management."""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, Request

from .. import budgets, tombstones
from ..auth import (
    generate_api_key,
    get_current_admin,
    hash_password,
    validate_password,
    validate_username,
)
from ..db import Database, get_quota_per_unit, get_timezone_offset
from ..errors import ApiError
from ..timeutil import next_period_start_ts, now_ts
from .common import (
    audit,
    body_dict,
    clean_text,
    create_subscription_in_tx,
    employee_summary,
    get_default_plan,
    parse_bool,
    parse_id,
    parse_int,
    parse_money,
    request_ip,
    validate_allow_ips,
    yuan_to_quota,
)

router = APIRouter(prefix="/api/admin", tags=["employees"])
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _new_unique_token_key(db: Database) -> str:
    for _ in range(10):
        key = generate_api_key()
        if db.query_one("SELECT id FROM tokens WHERE key=?", (key,)) is None:
            return key
    raise ApiError(500, "生成 API Key 失败，请重试", "key_generation_failed")


def _default_model_limits(db: Database) -> str:
    rows = db.query("SELECT model_name FROM models WHERE enabled=1 ORDER BY id")
    names = [str(r["model_name"]) for r in rows if r.get("model_name")]
    return ",".join(names)


def _validate_optional_email(value: Any) -> str:
    email = clean_text(value, 120)
    if email and not EMAIL_RE.match(email):
        raise ApiError(400, "邮箱格式无效")
    return email


@router.get("/employees")
def list_employees(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    from ..analytics import AnalyticsError, get_employees

    db: Database = request.app.state.db
    try:
        return get_employees(db, dict(request.query_params))
    except AnalyticsError as exc:
        raise ApiError(400, str(exc), "invalid_request")


@router.post("/employees", status_code=201)
def create_employee(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    from .tokens_routes import get_token_payload

    db: Database = request.app.state.db
    body = body_dict(payload)
    now = now_ts()
    tz = get_timezone_offset(db)
    qpu = get_quota_per_unit(db)

    try:
        username = validate_username(str(body.get("username") or ""))
    except ValueError as exc:
        raise ApiError(400, str(exc), "invalid_username")
    display_name = clean_text(body.get("display_name"), 64) or username
    password = str(body.get("password") or "")
    try:
        validate_password(password)
    except ValueError as exc:
        raise ApiError(400, str(exc), "weak_password")
    if db.query_one("SELECT id FROM users WHERE username=? COLLATE NOCASE", (username,)):
        raise ApiError(409, "用户名已存在，请换一个", "username_exists")
    email = _validate_optional_email(body.get("email"))
    note = clean_text(body.get("note"), 500)
    status = parse_int(body.get("status", 1), "状态", 1, 2)
    plan = get_default_plan(db)
    if body.get("daily_budget") not in (None, ""):
        budget_dec = parse_money(body.get("daily_budget"), "每日预算")
    else:
        budget_dec = (Decimal(int(plan.get("amount_total") or 0)) / Decimal(qpu)).quantize(Decimal("0.01"))
    amount_q = yuan_to_quota(budget_dec, qpu)
    create_token = parse_bool(body.get("create_token"), True)
    token_name = clean_text(body.get("token_name"), 64) or "默认密钥"
    allow_ips = validate_allow_ips(body.get("allow_ips", ""))
    model_limits = _default_model_limits(db)
    pw_hash = hash_password(password)

    token_key: Optional[str] = None
    token_id: Optional[int] = None
    user_id = 0
    try:
        with db.transaction() as conn:
            # group_name is not an API field anymore. Legacy clients may still send it,
            # but it is ignored: new rows always start at 'default' (DB column retained
            # only for legacy gateway import / internal compatibility).
            cur = conn.execute(
                "INSERT INTO users(username, display_name, password_hash, role, status, group_name, quota, used_quota, email, note, created_at, updated_at) "
                "VALUES(?, ?, ?, 1, ?, 'default', 0, 0, ?, ?, ?, ?)",
                (username, display_name, pw_hash, status, email, note, now, now),
            )
            user_id = int(cur.lastrowid)
            create_subscription_in_tx(conn, user_id, plan, amount_total=amount_q, now=now, tz_offset=tz)
            # v1.4.5: new members get a visible 1d member budget immediately
            # (the same amount as their default daily subscription) so the
            # budget page and the request gate agree from the first request.
            budgets.upsert_member_daily_rule_in_tx(conn, user_id, amount_q, now)
            if create_token:
                token_key = _new_unique_token_key(db)
                cur2 = conn.execute(
                    "INSERT INTO tokens(user_id, key, name, status, allow_ips, model_limits_enabled, model_limits, group_name, "
                    "unlimited_quota, remain_quota, used_quota, expires_at, auto_disabled, created_at, updated_at) "
                    "VALUES(?, ?, ?, 1, ?, ?, ?, 'default', 1, 0, 0, 0, 0, ?, ?)",
                    (
                        user_id, token_key, token_name, allow_ips,
                        1 if model_limits else 0, model_limits, now, now,
                    ),
                )
                token_id = int(cur2.lastrowid)
    except ApiError:
        raise
    except Exception as exc:
        if "UNIQUE" in str(exc).upper():
            raise ApiError(409, "用户名已存在，请换一个", "username_exists")
        raise

    audit(
        db, admin, "employee.create", "employee", user_id,
        "创建成员 %s" % (display_name or username),
        {"username": username, "daily_budget": str(budget_dec), "create_token": bool(create_token)},
        ip=request_ip(request),
    )
    if token_id:
        audit(
            db, admin, "token.create", "token", token_id,
            "为成员 %s 创建 API Key" % display_name,
            {"user_id": user_id, "name": token_name}, ip=request_ip(request),
        )
    emp = employee_summary(db, user_id, now=now) or {}
    token_obj: Optional[Dict[str, Any]] = None
    if token_id:
        token_obj = get_token_payload(db, token_id)
        if token_obj is not None:
            token_obj["key"] = token_key or ""
    return {
        "employee": emp,
        "token": token_obj,
        "message": "成员已创建" + ("，请立即保存 API Key（仅显示一次）" if token_obj else ""),
    }


@router.patch("/employees/{employee_id}")
def update_employee(
    employee_id: int,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    employee_id = parse_id(employee_id, "成员 ID")
    db: Database = request.app.state.db
    now = now_ts()
    tz = get_timezone_offset(db)
    qpu = get_quota_per_unit(db)
    body = body_dict(payload)
    user = db.query_one("SELECT * FROM users WHERE id=?", (employee_id,))
    if user is None:
        raise ApiError(404, "成员不存在", "not_found")

    sets: List[str] = []
    params: List[Any] = []
    changed: List[str] = []
    budget_dec: Optional[Decimal] = None

    if "display_name" in body:
        name = clean_text(body.get("display_name"), 64) or user.get("username") or ""
        sets.append("display_name=?"); params.append(name); changed.append("display_name")
    if "email" in body:
        sets.append("email=?"); params.append(_validate_optional_email(body.get("email"))); changed.append("email")
    if "note" in body:
        sets.append("note=?"); params.append(clean_text(body.get("note"), 500)); changed.append("note")
    # Legacy group_name input is deliberately ignored: the DB column is retained only
    # for legacy gateway import compatibility, and existing (imported) values must stay intact.
    if "status" in body:
        status = parse_int(body.get("status"), "状态", 1, 2)
        if status != 1 and employee_id == int(admin["id"]):
            raise ApiError(400, "不能停用当前登录的管理员账号", "cannot_disable_self")
        sets.append("status=?"); params.append(status); changed.append("status")

    amount_q: Optional[int] = None
    if "daily_budget" in body:
        budget_dec = parse_money(body.get("daily_budget"), "每日预算")
        amount_q = yuan_to_quota(budget_dec, qpu)
        changed.append("daily_budget")

    if not sets and amount_q is None:
        return {"employee": employee_summary(db, employee_id, now=now) or {}}

    with db.transaction() as conn:
        if sets:
            conn.execute(
                "UPDATE users SET " + ", ".join(sets) + ", updated_at=? WHERE id=?",
                params + [now, employee_id],
            )
        if amount_q is not None:
            # v1.4.5: the legacy daily_budget field maps onto the member's 1d
            # budget rule (created when absent) and the legacy day subscription
            # is re-aligned from all current rules.  This keeps the value visible
            # in 预算管理 and prevents a positive legacy day subscription without
            # a matching 1d rule (which would let daily_cap disable tokens at an
            # invisible budget); month subscriptions are not overwritten by the
            # daily-budget API.
            # Administrators are exempt from member budgets (not listed by
            # GET /budgets, their member rules are ignored by the relay), so do
            # NOT create an orphan member rule for them; preserve the legacy
            # subscription update only.
            if int(user.get("role") or 0) >= 100:
                sub = conn.execute(
                    "SELECT id FROM user_subscriptions WHERE user_id=? AND status=1 "
                    "AND start_time<=? AND (end_time=0 OR end_time>?) ORDER BY id DESC LIMIT 1",
                    (employee_id, now, now),
                ).fetchone()
                if sub is not None:
                    conn.execute(
                        "UPDATE user_subscriptions SET amount_total=?, updated_at=? WHERE id=?",
                        (amount_q, now, int(sub["id"])),
                    )
                else:
                    plan = get_default_plan(db)
                    create_subscription_in_tx(conn, employee_id, plan, amount_total=amount_q, now=now, tz_offset=tz)
            else:
                budgets.upsert_member_daily_rule_in_tx(conn, employee_id, amount_q, now)
                budgets.sync_member_legacy_from_rules(conn, employee_id, now, tz_offset=tz, qpu=qpu)

    audit(
        db, admin, "employee.update", "employee", employee_id,
        "更新成员 %s" % (clean_text(body.get("display_name"), 64) or user.get("username") or employee_id),
        {"fields": changed}, ip=request_ip(request),
    )
    if amount_q is not None and budget_dec is not None:
        audit(
            db, admin, "employee.budget", "employee", employee_id,
            "调整每日预算为 ¥%s" % str(budget_dec),
            {"quota": amount_q}, ip=request_ip(request),
        )
    return {"employee": employee_summary(db, employee_id, now=now) or {}}


@router.post("/employees/{employee_id}/reset-password")
def reset_employee_password(
    employee_id: int,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    employee_id = parse_id(employee_id, "成员 ID")
    db: Database = request.app.state.db
    body = body_dict(payload)
    user = db.query_one("SELECT * FROM users WHERE id=?", (employee_id,))
    if user is None:
        raise ApiError(404, "成员不存在", "not_found")
    password = str(body.get("new_password") or "")
    try:
        validate_password(password)
    except ValueError as exc:
        raise ApiError(400, str(exc), "weak_password")
    now = now_ts()
    db.execute(
        "UPDATE users SET password_hash=?, updated_at=? WHERE id=?",
        (hash_password(password), now, employee_id),
    )
    audit(db, admin, "employee.reset_password", "employee", employee_id,
          "重置成员 %s 的密码" % (user.get("display_name") or user.get("username")),
          ip=request_ip(request))
    return {"ok": True, "message": "密码已重置"}


@router.post("/employees/{employee_id}/reset-quota")
def reset_employee_quota(
    employee_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    employee_id = parse_id(employee_id, "成员 ID")
    db: Database = request.app.state.db
    now = now_ts()
    tz = get_timezone_offset(db)
    user = db.query_one("SELECT * FROM users WHERE id=?", (employee_id,))
    if user is None:
        raise ApiError(404, "成员不存在", "not_found")
    with db.transaction() as conn:
        # v1.4.5: "today's quota" is the daily subscription only.  Do not reset
        # a newer monthly/weekly subscription by mistake, and never create a
        # legacy day subscription for a member whose budgets are managed by
        # flexible rules without a 1d rule.
        day_sub = conn.execute(
            "SELECT * FROM user_subscriptions WHERE user_id=? AND status=1 "
            "AND quota_reset_period='day' AND start_time<=? AND (end_time=0 OR end_time>?) "
            "ORDER BY id DESC LIMIT 1",
            (employee_id, now, now),
        ).fetchone()
        has_flex_rules = conn.execute(
            "SELECT 1 FROM budget_rules WHERE scope='member' AND user_id=? LIMIT 1",
            (employee_id,),
        ).fetchone() is not None
        if day_sub is not None:
            next_reset = next_period_start_ts(now, "day", tz)
            conn.execute(
                "UPDATE user_subscriptions SET amount_used=0, last_reset_at=?, next_reset_at=?, updated_at=? WHERE id=?",
                (now, next_reset, now, int(day_sub["id"])),
            )
        elif not has_flex_rules:
            plan = get_default_plan(db)
            create_subscription_in_tx(conn, employee_id, plan, now=now, tz_offset=tz)
        conn.execute(
            "UPDATE tokens SET status=1, auto_disabled=0, updated_at=? WHERE user_id=? AND auto_disabled=1",
            (now, employee_id),
        )
        # v1.4.5: the legacy reset-quota action resets today's usage; mirror it
        # onto the member's flexible 1d rule so both gates agree after resets.
        budgets.reset_member_daily_rule_if_present(conn, employee_id, now)
    audit(db, admin, "employee.reset_quota", "employee", employee_id,
          "重置成员 %s 的今日额度" % (user.get("display_name") or user.get("username")),
          ip=request_ip(request))
    return {
        "ok": True,
        "message": "今日额度已重置，自动停用的令牌已恢复",
        "employee": employee_summary(db, employee_id, now=now) or {},
    }


@router.delete("/employees/{employee_id}")
def delete_employee(
    employee_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    employee_id = parse_id(employee_id, "成员 ID")
    db: Database = request.app.state.db
    user = db.query_one("SELECT * FROM users WHERE id=?", (employee_id,))
    if user is None:
        raise ApiError(404, "成员不存在", "not_found")
    if employee_id == int(admin["id"]):
        raise ApiError(400, "不能删除当前登录的账号", "cannot_delete_self")
    now = now_ts()
    with db.transaction() as conn:
        # Snapshot the employee and every API key they own (the tokens are
        # removed by ON DELETE CASCADE below).  History keeps the names with a
        # “（已删除）” marker; credentials stop working immediately.
        for token_row in db.query("SELECT * FROM tokens WHERE user_id=?", (employee_id,)):
            tombstones.record_token(conn, token_row, now=now, actor=admin["id"])
        tombstones.record_employee(conn, user, now=now, actor=admin["id"])
        conn.execute("DELETE FROM quota_reservations WHERE user_id=?", (employee_id,))
        # v1.4.5: member budget rules belong to the user row; remove them with the member.
        conn.execute("DELETE FROM budget_rules WHERE scope='member' AND user_id=?", (employee_id,))
        conn.execute("DELETE FROM users WHERE id=?", (employee_id,))
    audit(db, admin, "employee.delete", "employee", employee_id,
          "删除成员 %s（同时失效其全部 API Key；历史用量记录保留，显示为已删除）"
          % (user.get("display_name") or user.get("username")),
          ip=request_ip(request))
    return {
        "ok": True,
        "message": "成员已删除；其登录账号与全部 API Key 立即失效，历史用量记录仍会保留并标记为（已删除）",
    }
