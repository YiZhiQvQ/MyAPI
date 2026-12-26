"""Admin API for database storage maintenance (v1.6.0)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse

from .. import maintenance
from ..auth import get_current_admin
from ..db import Database, get_timezone_offset
from ..errors import ApiError
from ..timeutil import now_ts
from .common import audit, request_ip

router = APIRouter(prefix="/api/admin/maintenance", tags=["maintenance"])


def _db(request: Request) -> Database:
    return request.app.state.db


def _data_dir(request: Request) -> Path:
    settings = getattr(request.app.state, "settings", None)
    return Path(getattr(settings, "data_dir", None) or _db(request).path.parent)


def _manager(request: Request) -> Any:
    return getattr(request.app.state, "maintenance", None)


def _overview(request: Request, *, stats: bool = True) -> Dict[str, Any]:
    try:
        return maintenance.collect_overview(
            _db(request), _data_dir(request), manager=_manager(request), stats=stats
        )
    except Exception as exc:  # pragma: no cover - defensive
        raise ApiError(500, "读取数据库维护信息失败：%s" % str(exc)[:120], "maintenance_overview_failed")


@router.get("")
def get_maintenance(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    """Storage footprint, cleanup candidates, settings, backups and last runs."""
    return _overview(request, stats=True)


@router.get("/status")
def get_maintenance_status(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    """Lightweight polling payload (no table scans)."""
    ov = _overview(request, stats=False)
    return {
        "ok": True,
        "now": ov["now"],
        "running": ov["running"],
        "phase": ov["phase"],
        "progress": ov["progress"],
        "started_at": ov["started_at"],
        "trigger": ov["trigger"],
        "relay_paused": ov["relay_paused"],
        "auto_task_running": ov["auto_task_running"],
        "last_run": ov["last_run"],
        "history": ov["history"],
        "next_auto_at": ov["next_auto_at"],
        "settings": ov["settings"],
    }


@router.put("/settings")
def put_maintenance_settings(
    request: Request,
    payload: Any = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    """Update the retention / auto-maintenance policy (partial update allowed)."""
    db = _db(request)
    if not isinstance(payload, dict):
        raise ApiError(400, "请求体必须是 JSON 对象", "invalid_maintenance_setting")
    # Accept either a flat object or {"settings": {...}}.
    raw = payload.get("settings") if isinstance(payload.get("settings"), dict) and len(payload) == 1 else payload
    try:
        before = maintenance.get_settings(db)
        after = maintenance.save_settings(db, raw)
    except maintenance.MaintenanceError as exc:
        raise ApiError(exc.status, exc.message, exc.code)
    audit(
        db, admin, "maintenance.settings_update", "database", "settings",
        "更新数据库维护设置",
        {"before": before, "after": after},
        ip=request_ip(request),
    )
    now = now_ts()
    tz = int(get_timezone_offset(db))
    return {
        "ok": True,
        "message": "维护设置已保存",
        "settings": after,
        "next_auto_at": maintenance.next_auto_at(after, now, tz),
    }


@router.post("/run", status_code=202)
def start_maintenance(
    request: Request,
    payload: Optional[Dict[str, Any]] = Body(default=None),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> JSONResponse:
    """Start one maintenance run in the background (prune → compact → reclaim space)."""
    db = _db(request)
    manager = _manager(request)
    if manager is None:
        raise ApiError(503, "维护服务尚未就绪，请稍后重试", "maintenance_unavailable")
    body = payload if isinstance(payload, dict) else {}
    vacuum = body.get("vacuum")
    if vacuum is not None and not isinstance(vacuum, bool):
        raise ApiError(400, "vacuum 必须为布尔值", "invalid_maintenance_setting")
    try:
        info = manager.start(trigger="manual", vacuum=vacuum, actor=admin)
    except maintenance.MaintenanceError as exc:
        raise ApiError(exc.status, exc.message, exc.code)
    return JSONResponse(
        status_code=202,
        content={
            "ok": True,
            "started": True,
            "run": info,
            "message": "维护已开始；期间新的转发请求会短暂等待",
        },
    )
