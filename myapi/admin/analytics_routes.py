"""Dashboard, employee usage, logs, CSV exports and audit trail."""

from __future__ import annotations

from typing import Any, Dict
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from .. import analytics
from ..auth import get_current_admin
from ..db import Database
from ..errors import ApiError
from .common import body_dict, parse_id  # noqa: F401 (body_dict re-exported for convenience elsewhere)

router = APIRouter(prefix="/api/admin", tags=["analytics"])


def _query(request: Request) -> Dict[str, Any]:
    params: Dict[str, Any] = dict(request.query_params)
    # Validate SQLite row-id filters before analytics binds them (huge Python ints
    # would otherwise raise OverflowError -> 500). Unknown/malformed values get a
    # clean 400; "all"/empty keep their existing meaning.
    for key, label in (
        ("employee_id", "成员筛选参数"),
        ("token_id", "令牌筛选参数"),
        ("channel_id", "渠道筛选参数"),
    ):
        raw = params.get(key)
        if raw is None:
            continue
        text = str(raw).strip()
        if text == "" or text.lower() == "all":
            continue
        params[key] = str(parse_id(text, label))
    return params


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except analytics.NotFoundError as exc:
        raise ApiError(404, str(exc), "not_found")
    except analytics.AnalyticsError as exc:
        raise ApiError(400, str(exc), "invalid_request")


@router.get("/dashboard")
def dashboard(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    return _run(analytics.get_dashboard, db, _query(request))


@router.get("/dashboard/export")
def dashboard_export(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Response:
    db: Database = request.app.state.db
    content, filename = _run(analytics.export_dashboard_csv, db, _query(request))
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="%s"' % filename,
            "Cache-Control": "no-store",
        },
    )


@router.get("/dashboard/member-usage/export")
def member_usage_export(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Any:
    db: Database = request.app.state.db
    fmt = str(request.query_params.get("format") or "").strip().lower()
    if fmt == "json":
        # Same summary payload the .xlsx workbook is built from (used by PNG export
        # so Excel and PNG always have identical row order, numbers and totals).
        data = _run(analytics.build_member_usage_summary, db, _query(request))
        return JSONResponse(content=data, headers={"Cache-Control": "no-store"})
    if fmt not in ("", "xlsx"):
        raise ApiError(400, "不支持的导出格式（仅支持 xlsx）", "invalid_request")
    content, ascii_name = _run(analytics.export_member_usage_xlsx, db, _query(request))
    date_part = ascii_name[len("myapi-member-usage-"):]
    utf8_name = "成员用量-%s" % date_part
    disposition = "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
        ascii_name, quote(utf8_name),
    )
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "no-store",
        },
    )


@router.get("/employees/{employee_id}/usage")
def employee_usage(
    employee_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    employee_id = parse_id(employee_id, "成员 ID")
    db: Database = request.app.state.db
    return _run(analytics.get_employee_usage, db, employee_id, _query(request))


@router.get("/logs")
def logs(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    return _run(analytics.get_logs, db, _query(request))


@router.get("/logs/export")
def logs_export(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Response:
    db: Database = request.app.state.db
    content, filename = _run(analytics.export_logs_csv, db, _query(request))
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="%s"' % filename,
            "Cache-Control": "no-store",
        },
    )


@router.get("/audit")
def audit_list(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    try:
        limit = int(request.query_params.get("limit") or 50)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(200, limit))
    rows = db.query(
        "SELECT id, actor_name, action, target_type, target_id, summary, detail, created_at "
        "FROM audit_logs ORDER BY id DESC LIMIT ?",
        (limit,),
    )
    for row in rows:
        try:
            import json

            row["detail"] = json.loads(row.get("detail") or "{}")
        except Exception:
            row["detail"] = {}
    return {"items": rows}
