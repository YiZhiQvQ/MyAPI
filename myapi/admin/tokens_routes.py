"""API token management."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Body, Depends, Request

from .. import model_registry, tombstones
from ..auth import generate_api_key, get_current_admin, mask_key
from ..db import Database, get_quota_per_unit, get_timezone_offset
from ..errors import ApiError
from ..timeutil import add_days, date_to_start_ts, now_ts, ts_to_date
from .common import (
    audit,
    body_dict,
    ensure_str,
    parse_bool,
    parse_int,
    parse_id,
    request_ip,
    split_csv_list,
    validate_allow_ips,
    yuan_to_quota,
)

router = APIRouter(prefix="/api/admin", tags=["tokens"])


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _base_query() -> str:
    return (
        "SELECT t.*, u.username AS employee_username, "
        "COALESCE(NULLIF(u.display_name, ''), u.username, '未知员工') AS employee_name, "
        "u.role AS employee_role, u.status AS employee_status "
        "FROM tokens t LEFT JOIN users u ON u.id = t.user_id "
    )


def _new_unique_key(db: Database) -> str:
    for _ in range(10):
        key = generate_api_key()
        if db.query_one("SELECT id FROM tokens WHERE key=?", (key,)) is None:
            return key
    raise ApiError(500, "生成 API Key 失败，请重试", "key_generation_failed")


def _enabled_model_names(db: Database) -> List[str]:
    try:
        model_registry.ensure_model_catalogue(db)
    except Exception:
        pass
    return [
        str(r["model_name"])
        for r in db.query("SELECT model_name FROM models WHERE enabled=1 ORDER BY id")
        if r.get("model_name")
    ]


def _parse_expiry(value: Any) -> int:
    if value is None or value == "":
        return 0
    return parse_int(value, "过期时间", 0, 4102444800)


def _token_payloads(db: Database, rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    ids = [int(r["id"]) for r in rows]
    qpu = get_quota_per_unit(db)
    tz = get_timezone_offset(db)
    now = now_ts()
    today = ts_to_date(now, tz)
    today_start = date_to_start_ts(today, tz)
    today_end = date_to_start_ts(add_days(today, 1), tz)
    # Token "today" uses the same window as employee/dashboard today_*:
    # start = max(local midnight, active subscription last_reset_at). One batched
    # query per distinct boundary keeps this N+1-free.
    owner_boundary: Dict[int, int] = {}
    owner_ids = sorted({int(r["user_id"]) for r in rows})
    if owner_ids:
        owner_ph = ",".join("?" for _ in owner_ids)
        for r in db.query(
            "SELECT user_id, last_reset_at FROM user_subscriptions "
            "WHERE status=1 AND start_time<=? AND (end_time=0 OR end_time>?) "
            "AND user_id IN (%s) ORDER BY user_id, id DESC" % owner_ph,
            [now, now] + owner_ids,
        ):
            uid = int(r["user_id"])
            if uid in owner_boundary:
                continue
            try:
                last_reset = int(r.get("last_reset_at") or 0)
            except (TypeError, ValueError, OverflowError):
                last_reset = 0
            owner_boundary[uid] = max(today_start, last_reset)
    spend: Dict[int, int] = {}
    calls: Dict[int, int] = {}
    last_log: Dict[int, int] = {}
    if ids:
        by_boundary: Dict[int, List[int]] = {}
        for r in rows:
            boundary = owner_boundary.get(int(r["user_id"]), today_start)
            by_boundary.setdefault(boundary, []).append(int(r["id"]))
        for boundary, token_ids in by_boundary.items():
            ph = ",".join("?" for _ in token_ids)
            for r in db.query(
                "SELECT token_id AS tid, COUNT(*) AS calls, COALESCE(SUM(quota),0) AS spend_q "
                "FROM logs WHERE token_id IN (%s) AND created_at>=? AND created_at<? GROUP BY token_id" % ph,
                token_ids + [boundary, today_end],
            ):
                tid = int(r["tid"])
                spend[tid] = int(r["spend_q"] or 0)
                calls[tid] = int(r["calls"] or 0)
        ph = ",".join("?" for _ in ids)
        for r in db.query(
            "SELECT t.id AS tid, (SELECT MAX(l.created_at) FROM logs l WHERE l.token_id = t.id) AS last_ts "
            "FROM tokens t WHERE t.id IN (%s)" % ph,
            ids,
        ):
            if r["last_ts"] is not None:
                last_log[int(r["tid"])] = int(r["last_ts"])
    out: List[Dict[str, Any]] = []
    for r in rows:
        tid = int(r["id"])
        accessed = int(r["accessed_at"]) if r.get("accessed_at") is not None else None
        last_active = last_log.get(tid)
        if last_active is None:
            last_active = accessed
        elif accessed is not None:
            last_active = max(last_active, accessed)
        out.append({
            "id": tid,
            "user_id": int(r["user_id"]),
            "employee_name": r.get("employee_name") or "未知员工",
            "employee_username": r.get("employee_username") or "",
            "name": r.get("name") or "",
            "masked_key": mask_key(r.get("key") or ""),
            "status": int(r.get("status") or 0),
            "allow_ips": r.get("allow_ips") or "",
            "model_limits_enabled": int(r.get("model_limits_enabled") or 0),
            "model_limits": r.get("model_limits") or "",
            "expires_at": int(r.get("expires_at") or 0),
            "auto_disabled": int(r.get("auto_disabled") or 0),
            "created_at": int(r.get("created_at") or 0),
            "updated_at": int(r.get("updated_at") or 0),
            "accessed_at": accessed,
            "last_active_at": last_active,
            "today_spend": round(float(spend.get(tid, 0)) / float(qpu), 4),
            "today_calls": calls.get(tid, 0),
            "has_usage": tid in last_log,
        })
    return out


def get_token_payload(db: Database, token_id: int) -> Optional[Dict[str, Any]]:
    row = db.query_one(_base_query() + "WHERE t.id=?", (int(token_id),))
    if row is None:
        return None
    return _token_payloads(db, [row])[0]


def _token_meta(db: Database) -> Tuple[List[Dict[str, Any]], List[str]]:
    employees = [
        {"id": int(u["id"]), "username": u.get("username") or "", "display_name": u.get("display_name") or u.get("username") or ""}
        for u in db.query("SELECT id, username, display_name FROM users WHERE role < 100 ORDER BY id")
    ]
    return employees, _enabled_model_names(db)


@router.get("/tokens")
def list_tokens(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    qp = request.query_params
    conds: List[str] = []
    args: List[Any] = []
    employee_raw = (qp.get("employee_id") or "").strip()
    if employee_raw and employee_raw != "all":
        try:
            emp_id = parse_id(employee_raw, "员工筛选参数")
        except ApiError:
            raise ApiError(400, "员工筛选参数无效")
        conds.append("t.user_id = ?")
        args.append(emp_id)
    status_raw = (qp.get("status") or "all").strip().lower()
    if status_raw in ("1", "2"):
        conds.append("t.status = ?")
        args.append(int(status_raw))
    q = (qp.get("q") or "").strip()
    if q:
        pat = _like(q)
        parts = ["t.name LIKE ? ESCAPE '\\'", "u.username LIKE ? ESCAPE '\\'", "u.display_name LIKE ? ESCAPE '\\'"]
        args.extend([pat, pat, pat])
        if len(q) >= 3:
            parts.append("t.key LIKE ? ESCAPE '\\'")
            args.append(pat)
        conds.append("(" + " OR ".join(parts) + ")")
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    rows = db.query(
        _base_query() + where + " ORDER BY COALESCE(u.id, t.user_id), t.id",
        args,
    )
    items = _token_payloads(db, rows)
    employees, models = _token_meta(db)
    return {"items": items, "employees": employees, "models": models, "total": len(items)}


@router.post("/tokens", status_code=201)
def create_token(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    body = body_dict(payload)
    now = now_ts()
    user_id = parse_id(body.get("user_id"), "所属员工")
    user = db.query_one("SELECT * FROM users WHERE id=?", (user_id,))
    if user is None:
        raise ApiError(404, "所属员工不存在", "not_found")
    name = ensure_str(body.get("name"), "令牌名称", 1, 64)
    allow_ips = validate_allow_ips(body.get("allow_ips", ""))
    models = _enabled_model_names(db)
    default_limits = ",".join(models)
    limits_enabled = parse_bool(body.get("model_limits_enabled"), bool(default_limits))
    raw_limits = body.get("model_limits")
    # Omitted -> inherit the catalogue; explicitly provided (even empty) is respected.
    limits = split_csv_list(default_limits) if raw_limits is None else split_csv_list(raw_limits)
    limits_text = ",".join(limits)
    if limits_enabled and not limits_text:
        raise ApiError(400, "启用模型限制时至少需要指定一个模型", "invalid_model_limits")
    expires_at = _parse_expiry(body.get("expires_at"))
    # group_name is not an API field anymore. Legacy clients may still send it,
    # but it is ignored: new tokens always get DB group_name='default' (column
    # retained only for legacy gateway import / internal compatibility).
    key = _new_unique_key(db)
    cur = db.execute(
        "INSERT INTO tokens(user_id, key, name, status, allow_ips, model_limits_enabled, model_limits, group_name, "
        "unlimited_quota, remain_quota, used_quota, expires_at, auto_disabled, created_at, updated_at) "
        "VALUES(?, ?, ?, 1, ?, ?, ?, 'default', 1, 0, 0, ?, 0, ?, ?)",
        (
            user_id, key, name, allow_ips, 1 if limits_enabled else 0, limits_text,
            expires_at, now, now,
        ),
    )
    audit(db, admin, "token.create", "token", cur, "为员工 %s 创建令牌 %s" % (user.get("display_name") or user.get("username"), name),
          {"user_id": user_id, "model_limits": limits_text}, ip=request_ip(request))
    token = get_token_payload(db, cur) or {}
    token["key"] = key
    return {"token": token, "key": key, "message": "令牌已创建，请妥善保存完整密钥"}


@router.patch("/tokens/{token_id}")
def update_token(
    token_id: int,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    token_id = parse_id(token_id, "令牌 ID")
    db: Database = request.app.state.db
    body = body_dict(payload)
    row = db.query_one("SELECT * FROM tokens WHERE id=?", (token_id,))
    if row is None:
        raise ApiError(404, "令牌不存在", "not_found")
    now = now_ts()
    sets: List[str] = []
    args: List[Any] = []
    changed: List[str] = []

    if "name" in body:
        sets.append("name=?"); args.append(ensure_str(body.get("name"), "令牌名称", 1, 64)); changed.append("name")
    if "allow_ips" in body:
        sets.append("allow_ips=?"); args.append(validate_allow_ips(body.get("allow_ips"))); changed.append("allow_ips")
    if "model_limits" in body or "model_limits_enabled" in body:
        enabled = parse_bool(body.get("model_limits_enabled"), bool(int(row.get("model_limits_enabled") or 0)))
        if "model_limits" in body:
            limits_text = ",".join(split_csv_list(body.get("model_limits")))
        else:
            limits_text = row.get("model_limits") or ""
        if enabled and not limits_text.strip():
            raise ApiError(400, "启用模型限制时至少需要指定一个模型", "invalid_model_limits")
        sets.append("model_limits_enabled=?"); args.append(1 if enabled else 0)
        sets.append("model_limits=?"); args.append(limits_text)
        changed.extend(["model_limits_enabled", "model_limits"])
    if "expires_at" in body:
        sets.append("expires_at=?"); args.append(_parse_expiry(body.get("expires_at"))); changed.append("expires_at")
    # Legacy group_name input is deliberately ignored: the DB column is retained only
    # for legacy gateway import compatibility, and existing (imported) values must stay intact.
    if "status" in body:
        status = parse_int(body.get("status"), "状态", 1, 2)
        sets.append("status=?"); args.append(status)
        if status == 1:
            sets.append("auto_disabled=0")
        changed.append("status")

    if sets:
        db.execute(
            "UPDATE tokens SET " + ", ".join(sets) + ", updated_at=? WHERE id=?",
            args + [now, token_id],
        )
        audit(db, admin, "token.update", "token", token_id, "更新令牌 %s" % (row.get("name") or token_id),
              {"fields": changed}, ip=request_ip(request))
    return {"token": get_token_payload(db, token_id) or {}}


@router.post("/tokens/{token_id}/rotate")
def rotate_token(
    token_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    token_id = parse_id(token_id, "令牌 ID")
    db: Database = request.app.state.db
    row = db.query_one("SELECT * FROM tokens WHERE id=?", (token_id,))
    if row is None:
        raise ApiError(404, "令牌不存在", "not_found")
    key = _new_unique_key(db)
    now = now_ts()
    was_auto = int(row.get("auto_disabled") or 0) == 1
    sets = ["key=?", "auto_disabled=0", "updated_at=?"]
    args: List[Any] = [key, now]
    if was_auto and int(row.get("status") or 0) == 2:
        sets.append("status=1")
    db.execute("UPDATE tokens SET " + ", ".join(sets) + " WHERE id=?", args + [token_id])
    audit(db, admin, "token.rotate", "token", token_id, "轮换令牌 %s 的密钥" % (row.get("name") or token_id),
          ip=request_ip(request))
    token = get_token_payload(db, token_id) or {}
    token["key"] = key
    return {"token": token, "key": key, "message": "令牌已轮换，旧密钥立即失效"}


@router.get("/tokens/{token_id}/reveal")
def reveal_token(
    token_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    token_id = parse_id(token_id, "令牌 ID")
    db: Database = request.app.state.db
    row = db.query_one("SELECT * FROM tokens WHERE id=?", (token_id,))
    if row is None:
        raise ApiError(404, "令牌不存在", "not_found")
    audit(db, admin, "token.reveal", "token", token_id, "查看令牌 %s 的完整密钥" % (row.get("name") or token_id),
          ip=request_ip(request))
    return {"key": row.get("key") or ""}


@router.delete("/tokens/{token_id}")
def delete_token(
    token_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    token_id = parse_id(token_id, "令牌 ID")
    db: Database = request.app.state.db
    now = now_ts()
    with db.transaction() as conn:
        row = db.query_one("SELECT * FROM tokens WHERE id=?", (token_id,))
        if row is None:
            raise ApiError(404, "令牌不存在", "not_found")
        # Hard delete stays: the key stops working immediately and its name/key
        # are freed.  Keep a display tombstone so historical usage logs and
        # dashboard breakdowns can still show "名称（已删除）".
        tombstones.record_token(conn, row, now=now, actor=admin["id"])
        conn.execute("DELETE FROM tokens WHERE id=?", (token_id,))
    audit(db, admin, "token.delete", "token", token_id,
          "删除令牌 %s（历史用量记录保留，显示为已删除）" % (row.get("name") or token_id),
          ip=request_ip(request))
    return {
        "ok": True,
        "message": "令牌已删除；使用该密钥的客户端将立即失效，历史用量记录仍会保留并标记为（已删除）",
    }
