"""Login / logout / current user / password change."""

from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, Request, Response

from ..auth import (
    clear_session_cookie,
    create_session_token,
    get_current_admin,
    get_session_secret,
    get_session_user,
    hash_password,
    set_session_cookie,
    validate_password,
    verify_password,
)
from ..db import Database
from ..errors import ApiError
from ..timeutil import now_ts
from .common import LoginLimiter, audit, body_dict, login_limiter, request_ip

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _public_user(user: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": int(user["id"]),
        "username": user.get("username") or "",
        "display_name": user.get("display_name") or user.get("username") or "",
        "role": int(user.get("role") or 0),
        "email": user.get("email") or "",
    }


@router.post("/login")
def login(
    request: Request,
    response: Response,
    payload: Dict[str, Any] = Body(...),
) -> Dict[str, Any]:
    body = body_dict(payload)
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    ip = request_ip(request)
    if login_limiter.blocked(ip):
        raise ApiError(429, "登录尝试过于频繁，请 5 分钟后再试", "rate_limited")
    if not username or not password:
        raise ApiError(400, "请输入用户名和密码", "invalid_request")
    db: Database = request.app.state.db
    settings = request.app.state.settings
    user = db.query_one("SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username,))
    ok = bool(user) and verify_password(password, user.get("password_hash") or "")
    if not ok:
        login_limiter.failure(ip)
        raise ApiError(401, "用户名或密码错误", "invalid_credentials")
    if int(user.get("role") or 0) < 100:
        raise ApiError(403, "仅管理员可登录用量中心", "admin_required")
    if int(user.get("status") or 0) != 1:
        raise ApiError(403, "账号已被停用，请联系管理员", "user_disabled")
    login_limiter.success(ip)
    now = now_ts()
    db.execute("UPDATE users SET last_login_at=?, updated_at=? WHERE id=?", (now, now, int(user["id"])))
    user["last_login_at"] = now
    secret = get_session_secret(db, settings)
    token = create_session_token(user, secret, int(getattr(settings, "session_ttl", 7 * 24 * 3600)))
    set_session_cookie(response, token, settings)
    audit(db, user, "auth.login", "user", user["id"], "管理员登录", ip=ip)
    return {"user": _public_user(user)}


@router.post("/logout")
def logout(request: Request, response: Response) -> Dict[str, Any]:
    try:
        user = get_session_user(request)
        if user is not None:
            audit(request.app.state.db, user, "auth.logout", "user", user["id"], "管理员退出登录", ip=request_ip(request))
    except Exception:
        pass
    clear_session_cookie(response)
    return {"ok": True}


@router.get("/me")
def me(admin: Dict[str, Any] = Depends(get_current_admin)) -> Dict[str, Any]:
    return {"user": _public_user(admin)}


@router.post("/change-password")
def change_password(
    request: Request,
    response: Response,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    body = body_dict(payload)
    current = str(body.get("current_password") or "")
    new_password = str(body.get("new_password") or "")
    if not verify_password(current, admin.get("password_hash") or ""):
        raise ApiError(400, "当前密码不正确", "invalid_password")
    try:
        validate_password(new_password)
    except ValueError as exc:
        raise ApiError(400, str(exc), "weak_password")
    if verify_password(new_password, admin.get("password_hash") or ""):
        raise ApiError(400, "新密码不能与当前密码相同", "same_password")
    db: Database = request.app.state.db
    new_hash = hash_password(new_password)
    now = now_ts()
    db.execute(
        "UPDATE users SET password_hash=?, updated_at=? WHERE id=?",
        (new_hash, now, int(admin["id"])),
    )
    audit(db, admin, "auth.change_password", "user", admin["id"], "修改登录密码")
    clear_session_cookie(response)
    return {"ok": True, "message": "密码已更新，请重新登录"}
