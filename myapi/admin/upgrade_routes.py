"""Admin API for the deployment host "simple upgrade" feature.

Routes (all require an administrator session):

* ``GET  /api/admin/upgrade``           upgrade state (worker heartbeat/pending/last/history)
* ``POST /api/admin/upgrade/upload``    raw zip body upload -> queue request.json
* ``POST /api/admin/upgrade/rollback``  queue a rollback to the previous version

The backend only validates and *queues*; the deployment host host worker performs the
backup/build/smoke/switch/rollback.  No Docker or host command is ever run from
inside the container.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from .. import __version__, upgrade as upgrade_lib
from ..auth import get_current_admin
from ..db import Database
from ..errors import ApiError
from .common import audit, request_ip

router = APIRouter(prefix="/api/admin/upgrade", tags=["upgrade"])

# Serialises the check-validate-commit section inside one backend process.
# Multiple backend processes are still safe: request.json is created atomically
# and the worker consumes at most one request per tick.
_UPLOAD_LOCK = threading.Lock()

_STATE_LABELS = {
    "queued": "排队中",
    "running": "执行中",
    "validating": "校验中",
    "backing_up": "备份中",
    "extracting": "解压中",
    "building": "构建镜像中",
    "smoke_testing": "冒烟测试中",
    "switching": "切换服务中",
    "verifying": "验证服务中",
    "rolling_back": "自动回滚中",
}


def _settings(request: Request) -> Any:
    return request.app.state.settings


def _read_state(request: Request) -> Dict[str, Any]:
    settings = _settings(request)
    return upgrade_lib.read_upgrade_state(
        settings.data_dir,
        __version__,
        now=int(time.time()),
        max_upload_mb_override=getattr(settings, "upgrade_max_mb", None),
    )


def _state_label(state_name: Any) -> str:
    text = str(state_name or "")
    return _STATE_LABELS.get(text, text or "执行中")


def _worker_unavailable_detail(state: Dict[str, Any]) -> str:
    worker = state.get("worker") or {}
    last_seen = worker.get("last_seen_at")
    if last_seen is None:
        return (
            "升级 worker 不可用：未检测到宿主机升级 worker 心跳。"
            "请确认部署主机已安装并启用升级 worker（未启用升级 worker 的部署不支持在线升级）。"
        )
    age = worker.get("heartbeat_age_seconds")
    return (
        "升级 worker 不可用：最近一次心跳已超过 %d 秒%s，请检查 dsh-myapi-upgrade.timer 是否运行。"
        % (upgrade_lib.WORKER_HEARTBEAT_MAX_AGE, "（%s 秒前）" % age if age is not None else "")
    )


def _ensure_upload_allowed(state: Dict[str, Any]) -> None:
    """Raise 503/409 with a clear Chinese message when upload is not allowed."""
    if not state.get("supported"):
        raise ApiError(503, _worker_unavailable_detail(state), "upgrade_worker_unavailable")
    pending = state.get("pending")
    if pending is not None:
        version = str(pending.get("version") or "")
        raise ApiError(
            409,
            "已有升级任务已排队（%s%s），请等待当前升级完成后再上传。"
            % (
                "v" + version if version else "升级包",
                "，%s" % pending.get("request_id") if pending.get("request_id") else "",
            ),
            "upgrade_busy",
        )
    if state.get("rollback_pending"):
        raise ApiError(409, "已有回滚任务正在排队或执行，请等待回滚完成后再上传。", "upgrade_busy")
    last = state.get("last") or {}
    last_state = str(last.get("state") or "")
    if upgrade_lib.is_active_state(last_state):
        raise ApiError(
            409,
            "已有升级任务正在进行（%s），请等待当前升级完成后再上传。"
            % _state_label(last_state),
            "upgrade_busy",
        )


def _safe_unlink(path: Any) -> None:
    try:
        if path is not None and os.path.exists(str(path)):
            os.unlink(str(path))
    except OSError:
        pass


def _parse_content_length(request: Request) -> Optional[int]:
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise ApiError(400, "Content-Length 请求头无效", "upgrade_bad_request")
    if value < 0:
        raise ApiError(400, "Content-Length 请求头无效", "upgrade_bad_request")
    return value


def _upload_filename(request: Request) -> str:
    """Resolve the display filename from ``X-Filename``; never trust it as a path."""
    raw = request.headers.get("x-filename")
    if raw is None or not str(raw).strip():
        return "myapi-upgrade.zip"
    cleaned = upgrade_lib.sanitize_upload_filename(raw)
    if not cleaned:
        raise ApiError(400, "文件名无效，请使用 .zip 发布包文件名", "upgrade_bad_filename")
    if not cleaned.lower().endswith(".zip"):
        raise ApiError(400, "仅支持上传 .zip 发布包（文件名需以 .zip 结尾）", "upgrade_bad_filename")
    return cleaned


@router.get("")
def get_upgrade(request: Request, admin: Dict[str, Any] = Depends(get_current_admin)) -> Dict[str, Any]:
    """Return current version, worker availability, pending request, last run, history."""
    return _read_state(request)


@router.get("/status")
def get_upgrade_status(request: Request, admin: Dict[str, Any] = Depends(get_current_admin)) -> Dict[str, Any]:
    """Alias of ``GET /api/admin/upgrade`` (kept for convenience/polling)."""
    return _read_state(request)


@router.post("/upload", status_code=202)
async def upload_upgrade(request: Request, admin: Dict[str, Any] = Depends(get_current_admin)):
    """Accept a raw zip body, validate it, and atomically queue request.json."""
    settings = _settings(request)
    db: Database = request.app.state.db
    data_dir = settings.data_dir
    limits = upgrade_lib.upgrade_limits(getattr(settings, "upgrade_max_mb", None))
    max_bytes = int(limits["max_upload_bytes"])
    max_label = int(limits["max_upload_mb"])
    current_version = str(__version__)
    filename = _upload_filename(request)
    declared = _parse_content_length(request)
    if declared is not None and declared > max_bytes:
        raise ApiError(
            413, "发布包超过大小上限（%d MB）" % max_label, "upgrade_too_large"
        )
    if declared == 0:
        raise ApiError(400, "发布包为空，请选择发布包 zip 文件", "upgrade_empty")

    # Fail fast before reading a potentially large body.
    _ensure_upload_allowed(_read_state(request))

    incoming = upgrade_lib.incoming_dir(data_dir)
    incoming.mkdir(parents=True, exist_ok=True)
    request_id = upgrade_lib.new_request_id()
    part_path = incoming / ("%s.zip.part" % request_id)
    final_path = incoming / ("%s.zip" % request_id)
    committed = False
    try:
        digest = hashlib.sha256()
        size = 0
        try:
            with open(str(part_path), "wb") as fh:
                async for chunk in request.stream():
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > max_bytes:
                        raise ApiError(
                            413, "发布包超过大小上限（%d MB）" % max_label, "upgrade_too_large"
                        )
                    digest.update(chunk)
                    fh.write(chunk)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        except ApiError:
            raise
        except OSError as exc:
            raise ApiError(500, "保存上传文件失败：%s" % exc, "upgrade_store_failed")
        if size == 0:
            raise ApiError(400, "发布包为空，请选择发布包 zip 文件", "upgrade_empty")
        if declared is not None and size != declared:
            raise ApiError(
                400,
                "上传数据不完整（Content-Length=%d，实际收到 %d 字节），请重试" % (declared, size),
                "upgrade_bad_request",
            )

        with _UPLOAD_LOCK:
            state = _read_state(request)
            _ensure_upload_allowed(state)
            try:
                info = upgrade_lib.validate_release_zip(
                    part_path,
                    current_version,
                    filename=filename,
                    max_bytes=max_bytes,
                )
            except upgrade_lib.UpgradeError as exc:
                raise ApiError(400, "升级包校验失败：%s" % exc.message, "upgrade_invalid")
            try:
                os.replace(str(part_path), str(final_path))
            except OSError as exc:
                raise ApiError(500, "保存发布包失败：%s" % exc, "upgrade_store_failed")
            uploaded_at = int(time.time())
            request_doc = {
                "request_id": request_id,
                "filename": filename,
                "size": int(info["size"]),
                "sha256": str(info["sha256"]),
                "version": str(info["version"]),
                "from_version": current_version,
                "uploaded_at": uploaded_at,
                "requested_by": str(admin.get("username") or ""),
                "requested_by_id": admin.get("id"),
                "source": "api",
            }
            try:
                upgrade_lib.atomic_write_json(upgrade_lib.request_path(data_dir), request_doc)
            except OSError as exc:
                _safe_unlink(final_path)
                raise ApiError(500, "写入升级请求失败：%s" % exc, "upgrade_enqueue_failed")
            committed = True
            pending = upgrade_lib.normalize_request(request_doc) or {}
            audit(
                db,
                admin,
                "upgrade.upload",
                "upgrade",
                request_id,
                "上传升级包 v%s（%s）" % (info["version"], filename),
                {
                    "request_id": request_id,
                    "version": info["version"],
                    "from_version": current_version,
                    "sha256": info["sha256"],
                    "size": int(info["size"]),
                    "filename": filename,
                },
                ip=request_ip(request),
            )
            return JSONResponse(status_code=202, content={"ok": True, "request": pending})
    except BaseException:
        _safe_unlink(part_path)
        if not committed:
            _safe_unlink(final_path)
        raise


@router.post("/rollback", status_code=202)
def request_rollback(request: Request, admin: Dict[str, Any] = Depends(get_current_admin)):
    """Queue a rollback to the previous version (worker consumes rollback-request.json)."""
    settings = _settings(request)
    db: Database = request.app.state.db
    data_dir = settings.data_dir
    now = int(time.time())
    state = upgrade_lib.read_upgrade_state(
        data_dir,
        __version__,
        now=now,
        max_upload_mb_override=getattr(settings, "upgrade_max_mb", None),
    )
    if not state.get("supported"):
        raise ApiError(503, _worker_unavailable_detail(state), "upgrade_worker_unavailable")
    if state.get("pending") is not None or state.get("rollback_pending"):
        raise ApiError(409, "已有升级或回滚任务正在排队/执行，请稍后再试。", "upgrade_busy")
    last = state.get("last") or {}
    if upgrade_lib.is_active_state(last.get("state")):
        raise ApiError(
            409, "已有升级任务正在进行（%s），请等待完成后再回滚。" % _state_label(last.get("state")), "upgrade_busy"
        )
    if not state.get("rollback_available"):
        raise ApiError(
            409,
            "当前没有可回滚的成功升级记录（仅支持回滚到最近一次成功升级前的版本与数据备份）。",
            "upgrade_rollback_unavailable",
        )

    processed = upgrade_lib.processed_dir(data_dir)
    processed.mkdir(parents=True, exist_ok=True)
    with _UPLOAD_LOCK:
        # Re-check under the lock so two rollback clicks cannot both queue.
        state = upgrade_lib.read_upgrade_state(
            data_dir,
            __version__,
            now=int(time.time()),
            max_upload_mb_override=getattr(settings, "upgrade_max_mb", None),
        )
        if not state.get("supported"):
            raise ApiError(503, _worker_unavailable_detail(state), "upgrade_worker_unavailable")
        if state.get("pending") is not None or state.get("rollback_pending"):
            raise ApiError(409, "已有升级或回滚任务正在排队/执行，请稍后再试。", "upgrade_busy")
        last = state.get("last") or {}
        if upgrade_lib.is_active_state(last.get("state")):
            raise ApiError(409, "已有升级任务正在进行，请等待完成后再回滚。", "upgrade_busy")
        if not state.get("rollback_available"):
            raise ApiError(
                409,
                "当前没有可回滚的成功升级记录（仅支持回滚到最近一次成功升级前的版本与数据备份）。",
                "upgrade_rollback_unavailable",
            )
        rollback_id = upgrade_lib.new_request_id(prefix="rb")
        doc = {
            "request_id": rollback_id,
            "requested_by": str(admin.get("username") or ""),
            "requested_by_id": admin.get("id"),
            "requested_at": int(time.time()),
            "from_version": str(last.get("to_version") or ""),
            "target_version": str(last.get("from_version") or ""),
            "source": "api",
        }
        try:
            upgrade_lib.atomic_write_json(upgrade_lib.rollback_request_path(data_dir), doc)
        except OSError as exc:
            raise ApiError(500, "写入回滚请求失败：%s" % exc, "upgrade_enqueue_failed")
        audit(
            db,
            admin,
            "upgrade.rollback_request",
            "upgrade",
            rollback_id,
            "请求回滚到 v%s" % (doc["target_version"] or "上一版本"),
            {
                "request_id": rollback_id,
                "from_version": doc["from_version"],
                "target_version": doc["target_version"],
            },
            ip=request_ip(request),
        )
        return JSONResponse(
            status_code=202,
            content={
                "ok": True,
                "rollback": {
                    "request_id": rollback_id,
                    "requested_at": doc["requested_at"],
                    "requested_by": doc["requested_by"],
                    "target_version": doc["target_version"],
                },
            },
        )
