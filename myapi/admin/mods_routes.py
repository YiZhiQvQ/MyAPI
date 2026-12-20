"""Rule center (mods) API — thin wrappers around myapi.mods.service and the engine."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, Request

from ..auth import get_current_admin
from ..db import Database
from ..errors import ApiError
from .common import audit, body_dict, parse_id, request_ip

router = APIRouter(prefix="/api/admin", tags=["mods"])


def _svc():
    from ..mods import service

    return service


def _mod_help() -> Dict[str, Any]:
    condition_help = [
        {"key": "all / any / not", "label": "组合条件：全部满足 / 任一满足 / 取反",
         "example": '{"all":[{"model":"my-model"},{"hour_range":[9,12]}]}'},
        {"key": "model", "label": "模型等于指定值", "example": '{"model":"my-model"}'},
        {"key": "model_startsWith", "label": "模型以指定前缀开头", "example": '{"model_startsWith":"my-"}'},
        {"key": "user / user_in", "label": "按员工用户名匹配", "example": '{"user_in":["user04","user05"]}'},
        {"key": "token_name", "label": "按 API Key 名称匹配", "example": '{"token_name":"user04"}'},
        {"key": "hour_in / hour_range", "label": "按本地小时匹配；range 为左闭右开", "example": '{"hour_range":[9,12]}'},
        {"key": "weekday_range", "label": "按星期匹配（周一=1，周日=7）", "example": '{"weekday_range":[1,5]}'},
        {"key": "token_used_today_gte", "label": "当日已用额度 ≥ 阈值（quota）", "example": '{"token_used_today_gte":50000000}'},
        {"key": "quota_used_percent_gte", "label": "当前预算使用率 ≥ 百分比", "example": '{"quota_used_percent_gte":95}'},
        {"key": "request_path", "label": "请求接口路径匹配", "example": '{"request_path":"/v1/messages"}'},
        {"key": "field / op / value", "label": "通用写法：field 可为 model、user、user_id、token_name、token_id、hour、weekday、request_path、channel_name、token_used_today、quota_used_percent、stream；op 支持 eq、ne、gt、gte、lt、lte、in、contains、startswith、endswith、regex",
         "example": '{"field":"model","op":"eq","value":"my-model"}'},
    ]
    action_help = [
        {"type": "request.set_model", "label": "改写请求模型", "example": '{"type":"request.set_model","value":"my-model"}'},
        {"type": "request.set_param", "label": "改写请求参数（支持点路径）", "example": '{"type":"request.set_param","path":"temperature","value":0.2}'},
        {"type": "request.set_header", "label": "追加发往上游的请求头", "example": '{"type":"request.set_header","name":"x-trace-source","value":"myapi"}'},
        {"type": "route.force_channel", "label": "强制优先使用某渠道（名称或 id）", "example": '{"type":"route.force_channel","channel":"Deepseek"}'},
        {"type": "route.priority_replace", "label": "仅本次请求临时改写渠道优先级", "example": '{"type":"route.priority_replace","channel":"MiniMax","priority":5}'},
        {"type": "reject", "label": "直接拒绝请求（返回指定状态码）", "example": '{"type":"reject","status":429,"message":"当前时段暂停使用，请稍后再试","code":"time_window_blocked"}'},
        {"type": "usage.multiply", "label": "叠加计费倍率（如 2 表示双倍计费）", "example": '{"type":"usage.multiply","value":2}'},
        {"type": "on_error.retry_with", "label": "失败时优先改用指定渠道重试", "example": '{"type":"on_error.retry_with","channel":"Deepseek"}'},
        {"type": "token.disable / token.enable", "label": "定时启用/停用令牌（scope=tokens）", "example": '{"type":"token.disable"}'},
        {"type": "subscription.reset", "label": "定时重置订阅用量（scope=subscriptions）", "example": '{"type":"subscription.reset"}'},
        {"type": "channel.set_priority", "label": "定时调整渠道优先级（scope=channels）", "example": '{"type":"channel.set_priority","priority":1}'},
    ]
    js_template = (
        "// 可用钩子：onRequest(ctx) / onRoute(ctx, channels) / onResponse(ctx, resp) / onUsage(ctx, usage) / onSchedule(ctx)\n"
        "// 宿主 API：api.log(msg)、api.getOption(key)、api.setOption(key, value)、\n"
        "//          api.getChannel(id)、api.setChannelPriority(id, priority)、\n"
        "//          api.getToken(id)、api.setTokenStatus(id, status)、api.getUser(id)\n"
        "function onRequest(ctx) {\n"
        "  // 示例：对 test-user 员工在 22:00–07:00 拒绝请求\n"
        "  // if (ctx.user.username === 'test-user' && (ctx.hour >= 22 || ctx.hour < 7)) {\n"
        "  //   ctx.reject = { status: 403, message: '当前时段不可用' };\n"
        "  // }\n"
        "  api.log('checked ' + ctx.user.username);\n"
        "}\n"
    )
    return {
        "condition_help": condition_help,
        "action_help": action_help,
        "js_template": js_template,
    }


def _scheduler_status(request: Request) -> Dict[str, Any]:
    scheduler = getattr(request.app.state, "mod_scheduler", None)
    if scheduler is not None and hasattr(scheduler, "status"):
        try:
            return scheduler.status()
        except Exception:
            pass
    return {"running": False, "last_tick_at": None, "tick_count": 0, "last_error": ""}


def _run_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        detail = json.loads(row.get("detail") or "{}")
    except (ValueError, TypeError):
        detail = {}
    return {
        "id": int(row["id"]),
        "mod_id": int(row["mod_id"]),
        "mod_name": row.get("mod_name") or "",
        "trigger": row.get("trigger") or "",
        "status": row.get("status") or "",
        "summary": row.get("summary") or "",
        "detail": detail,
        "duration_ms": int(row.get("duration_ms") or 0),
        "created_at": int(row.get("created_at") or 0),
    }


def _query_runs(db: Database, mod_id: Optional[int] = None, limit: int = 30) -> List[Dict[str, Any]]:
    limit = max(1, min(100, int(limit)))
    if mod_id is None:
        rows = db.query(
            "SELECT r.*, COALESCE(m.name, '(已删除规则)') AS mod_name FROM mod_runs r "
            "LEFT JOIN mods m ON m.id = r.mod_id ORDER BY r.id DESC LIMIT ?",
            (limit,),
        )
    else:
        rows = db.query(
            "SELECT r.*, COALESCE(m.name, '(已删除规则)') AS mod_name FROM mod_runs r "
            "LEFT JOIN mods m ON m.id = r.mod_id WHERE r.mod_id=? ORDER BY r.id DESC LIMIT ?",
            (mod_id, limit),
        )
    return [_run_dict(r) for r in rows]


def _validation_error(exc: Exception) -> ApiError:
    message = getattr(exc, "message", None) or str(exc) or "规则配置无效"
    return ApiError(400, message, "invalid_mod")


@router.get("/mods")
def list_mods(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    try:
        runs_limit = int(request.query_params.get("runs") or 30)
    except (TypeError, ValueError):
        runs_limit = 30
    runs_limit = max(1, min(100, runs_limit))
    svc = _svc()
    try:
        payload = svc.list_mods(db, runs_limit=runs_limit)
    except Exception as exc:
        raise _validation_error(exc)
    meta = payload.setdefault("meta", {}) if isinstance(payload, dict) else {}
    if not isinstance(meta, dict):
        meta = {}
        payload["meta"] = meta
    meta["scheduler"] = _scheduler_status(request)
    help_data = _mod_help()
    for key, value in help_data.items():
        meta.setdefault(key, value)
    return payload


@router.get("/mods/{mod_id}/runs")
def mod_runs(
    mod_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    mod_id = parse_id(mod_id, "规则 ID")
    db: Database = request.app.state.db
    if db.query_one("SELECT id FROM mods WHERE id=?", (mod_id,)) is None:
        raise ApiError(404, "规则不存在", "not_found")
    try:
        limit = int(request.query_params.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    return {"runs": _query_runs(db, mod_id=mod_id, limit=limit)}


@router.post("/mods", status_code=201)
def create_mod(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    body = body_dict(payload)
    svc = _svc()
    try:
        mod = svc.create_mod(db, body)
    except Exception as exc:
        if isinstance(exc, ApiError):
            raise
        raise _validation_error(exc)
    mod_id = mod.get("id") if isinstance(mod, dict) else None
    audit(db, admin, "mod.create", "mod", mod_id, "新增规则 %s" % (mod.get("name") if isinstance(mod, dict) else ""),
          {"kind": (mod or {}).get("kind") if isinstance(mod, dict) else ""}, ip=request_ip(request))
    return {"mod": mod, "message": "规则已创建"}


@router.patch("/mods/{mod_id}")
def update_mod(
    mod_id: int,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    mod_id = parse_id(mod_id, "规则 ID")
    db: Database = request.app.state.db
    body = body_dict(payload)
    svc = _svc()
    try:
        mod = svc.update_mod(db, mod_id, body)
    except Exception as exc:
        if isinstance(exc, ApiError):
            raise
        if isinstance(exc, LookupError):
            raise ApiError(404, "规则不存在", "not_found")
        raise _validation_error(exc)
    audit(db, admin, "mod.update", "mod", mod_id, "更新规则 %s" % ((mod or {}).get("name") or mod_id),
          {"fields": sorted(body.keys())}, ip=request_ip(request))
    return {"mod": mod}


@router.post("/mods/{mod_id}/toggle")
def toggle_mod(
    mod_id: int,
    request: Request,
    payload: Optional[Dict[str, Any]] = Body(default=None),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    mod_id = parse_id(mod_id, "规则 ID")
    db: Database = request.app.state.db
    body = body_dict(payload) if payload is not None else {}
    svc = _svc()
    row = db.query_one("SELECT * FROM mods WHERE id=?", (mod_id,))
    if row is None:
        raise ApiError(404, "规则不存在", "not_found")
    # Pass the raw JSON value to the service: it accepts bool / 0 / 1 and
    # "true"/"false"/"yes"/"no"/"on"/"off" strings, and rejects everything else
    # (2, null, [], ...) with a validation error (HTTP 400).  Coercing with
    # bool() here would turn "false"/"0" into True.
    if "enabled" in body:
        enabled = body.get("enabled")
    else:
        enabled = not bool(int(row.get("enabled") or 0))
    try:
        mod = svc.toggle_mod(db, mod_id, enabled)
    except Exception as exc:
        raise _validation_error(exc)
    new_enabled = bool(int((mod or {}).get("enabled") or 0))
    audit(db, admin, "mod.toggle", "mod", mod_id,
          "%s规则 %s" % ("启用" if new_enabled else "停用", row.get("name") or mod_id),
          {"enabled": new_enabled}, ip=request_ip(request))
    return {"mod": mod}


@router.post("/mods/{mod_id}/run")
async def run_mod(
    mod_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    mod_id = parse_id(mod_id, "规则 ID")
    db: Database = request.app.state.db
    row = db.query_one("SELECT * FROM mods WHERE id=?", (mod_id,))
    if row is None:
        raise ApiError(404, "规则不存在", "not_found")
    engine = getattr(request.app.state, "mod_engine", None)
    if engine is None:
        raise ApiError(503, "规则引擎尚未启动", "engine_unavailable")
    try:
        result = await engine.run_mod_now(mod_id, trigger="manual")
    except Exception as exc:
        raise ApiError(500, "规则执行失败：%s" % str(exc), "mod_run_failed")
    audit(db, admin, "mod.run", "mod", mod_id,
          "手动执行规则 %s（%s）" % (row.get("name") or mod_id, (result or {}).get("status") or "unknown"),
          {"status": (result or {}).get("status")}, ip=request_ip(request))
    return {"result": result}


@router.delete("/mods/{mod_id}")
def delete_mod(
    mod_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    mod_id = parse_id(mod_id, "规则 ID")
    db: Database = request.app.state.db
    row = db.query_one("SELECT * FROM mods WHERE id=?", (mod_id,))
    if row is None:
        raise ApiError(404, "规则不存在", "not_found")
    svc = _svc()
    try:
        svc.delete_mod(db, mod_id)
    except Exception as exc:
        raise _validation_error(exc)
    audit(db, admin, "mod.delete", "mod", mod_id, "删除规则 %s" % (row.get("name") or mod_id),
          ip=request_ip(request))
    return {"ok": True}
