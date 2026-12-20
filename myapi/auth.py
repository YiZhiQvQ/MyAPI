"""Authentication primitives: admin sessions, passwords and API keys."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import time
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

import bcrypt
from fastapi import HTTPException, Request

from .db import Database, get_option, get_timezone_offset, set_option
from .timeutil import next_period_start_ts, now_ts, period_start_ts

SESSION_COOKIE = "myapi_session"
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------

def validate_password(password: str) -> None:
    if not isinstance(password, str):
        raise ValueError("密码格式无效")
    if len(password) < 8:
        raise ValueError("密码至少需要 8 位")
    if len(password.encode("utf-8")) > 72:
        raise ValueError("密码过长（UTF-8 编码后最多 72 字节）")


def hash_password(password: str) -> str:
    validate_password(password)
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    if not password or not password_hash:
        return False
    try:
        raw = password.encode("utf-8")
        if len(raw) > 72:
            return False
        return bcrypt.checkpw(raw, password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def _password_version(password_hash: str) -> str:
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Session tokens (HMAC-SHA256, stateless; invalidated by password changes)
# ---------------------------------------------------------------------------

def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode((text + padding).encode("ascii"))


def _sign(secret: str, payload_b64: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64e(mac)


def get_session_secret(db: Database, settings: Any = None) -> str:
    env_secret = getattr(settings, "secret_key", "") if settings is not None else ""
    if env_secret:
        return env_secret
    stored = get_option(db, "system.secret_key")
    if stored:
        return stored
    generated = secrets.token_urlsafe(48)
    set_option(db, "system.secret_key", generated)
    return generated


def create_session_token(user: Dict[str, Any], secret: str, ttl: int) -> str:
    now = now_ts()
    payload = {
        "uid": int(user["id"]),
        "role": int(user.get("role") or 1),
        "iat": now,
        "exp": now + int(ttl),
        "pv": _password_version(user.get("password_hash") or ""),
    }
    payload_b64 = _b64e(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return payload_b64 + "." + _sign(secret, payload_b64)


def verify_session_token(token: str, secret: str) -> Optional[Dict[str, Any]]:
    if not token or "." not in token:
        return None
    parts = token.split(".")
    if len(parts) != 2:
        return None
    payload_b64, signature = parts
    expected = _sign(secret, payload_b64)
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        payload = json.loads(_b64d(payload_b64).decode("utf-8"))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    now = now_ts()
    try:
        if int(payload.get("exp", 0)) <= now or int(payload.get("iat", 0)) > now + 300:
            return None
    except (TypeError, ValueError):
        return None
    return payload


def resolve_session_user(db: Database, token: str, secret: str) -> Optional[Dict[str, Any]]:
    payload = verify_session_token(token, secret)
    if not payload:
        return None
    uid = payload.get("uid")
    if not isinstance(uid, int):
        return None
    user = db.query_one("SELECT * FROM users WHERE id=?", (uid,))
    if not user or int(user.get("status") or 0) != 1:
        return None
    if _password_version(user.get("password_hash") or "") != payload.get("pv"):
        return None
    return user


def get_session_user(request: Request) -> Optional[Dict[str, Any]]:
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return None
    db: Database = request.app.state.db
    secret = get_session_secret(db, request.app.state.settings)
    return resolve_session_user(db, token, secret)


def get_current_admin(request: Request) -> Dict[str, Any]:
    """FastAPI dependency: require an authenticated administrator."""
    user = get_session_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录或会话已过期")
    if int(user.get("role") or 0) < 100:
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


def set_session_cookie(response: Any, token: str, settings: Any) -> None:
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=int(getattr(settings, "session_ttl", 7 * 24 * 3600)),
        httponly=True,
        samesite="lax",
        secure=bool(getattr(settings, "cookie_secure", False)),
        path="/",
    )


def clear_session_cookie(response: Any) -> None:
    response.delete_cookie(key=SESSION_COOKIE, path="/")


def bootstrap_admin(db: Database, settings: Any) -> Dict[str, Any]:
    """Create the first administrator only when none exists.

    Returns {"created": bool, "username": str, "generated_password": Optional[str]}.
    """
    existing = db.query_one("SELECT id FROM users WHERE role>=100 LIMIT 1")
    if existing:
        return {"created": False, "username": "", "generated_password": None}
    username = (getattr(settings, "admin_username", "") or "admin").strip() or "admin"
    password = getattr(settings, "admin_password", "") or ""
    generated = None
    if not password:
        generated = secrets.token_urlsafe(12)
        password = generated
        # Make sure a generated password is valid for bcrypt.
        if len(password.encode("utf-8")) > 72:
            password = password[:64]
    password_hash = hash_password(password)
    now = now_ts()
    try:
        db.execute(
            "INSERT INTO users(username, display_name, password_hash, role, status, group_name, quota, used_quota, email, note, created_at, updated_at) "
            "VALUES(?, ?, ?, 100, 1, 'admin', 0, 0, '', '系统初始化管理员', ?, ?)",
            (username, "管理员", password_hash, now, now),
        )
    except Exception:
        # Someone else may have created an admin concurrently.
        if db.query_one("SELECT id FROM users WHERE role>=100 LIMIT 1"):
            return {"created": False, "username": "", "generated_password": None}
        raise
    if generated:
        try:
            target = getattr(settings, "data_dir", None)
            if target is not None:
                target.mkdir(parents=True, exist_ok=True)
                path = target / "initial_admin.txt"
                path.write_text(
                    "MyAPI 初始管理员账号\n用户名: %s\n密码: %s\n\n登录后请立即在「系统设置 → 账户安全」修改密码，然后删除本文件。\n"
                    % (username, generated),
                    encoding="utf-8",
                )
                try:
                    path.chmod(0o600)
                except OSError:
                    pass
        except OSError:
            pass
    return {"created": True, "username": username, "generated_password": generated}


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------

def generate_api_key() -> str:
    return "sk-" + secrets.token_hex(24)


def mask_key(key: str) -> str:
    if not key:
        return ""
    length = len(key)
    if length <= 4:
        return "••••"
    if length <= 10:
        return key[:2] + "••••"
    if length <= 12:
        # prefix[:8] + suffix[-4:] would cover an 11–12 char key completely;
        # reveal only the first/last two characters for these short keys.
        return key[:2] + "••••" + key[-2:]
    return key[:8] + "••••" + key[-4:]


def key_candidates(raw_key: str) -> List[str]:
    key = (raw_key or "").strip()
    if not key:
        return []
    out: List[str] = []
    for candidate in (key, key[3:] if key.startswith("sk-") else "sk-" + key):
        if candidate and candidate not in out:
            out.append(candidate)
    return out


def extract_api_key(headers: Any) -> str:
    """Accept x-api-key or Authorization: Bearer for relay requests."""
    x_key = headers.get("x-api-key", "") if headers is not None else ""
    if x_key:
        return x_key.strip()
    auth_header = headers.get("authorization", "") if headers is not None else ""
    if auth_header:
        parts = auth_header.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    return ""


def authenticate_api_key(db: Database, raw_key: str) -> Optional[Dict[str, Dict[str, Any]]]:
    candidates = key_candidates(raw_key)
    if not candidates:
        return None
    placeholders = ",".join("?" for _ in candidates)
    token = db.query_one("SELECT * FROM tokens WHERE key IN (%s) LIMIT 1" % placeholders, candidates)
    if token is None:
        return None
    user = db.query_one("SELECT * FROM users WHERE id=?", (token["user_id"],))
    if user is None:
        return None
    return {"user": user, "token": token}


def _split_list(raw: Any) -> List[str]:
    """Split legacy gateway-style comma / whitespace / newline separated lists."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw]
        return [x for x in items if x]
    text = str(raw).strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except (ValueError, TypeError):
            pass
    return [part.strip() for part in re.split(r"[\s,]+", text) if part.strip()]


def parse_model_limits(raw: Any) -> List[str]:
    return _split_list(raw)


def normalize_ip(ip_text: str) -> Optional[ipaddress._BaseAddress]:
    text = (ip_text or "").strip()
    if not text:
        return None
    # Strip an optional port for IPv4 (":1234") or [IPv6]:port.
    if text.startswith("["):
        end = text.find("]")
        if end > 0:
            text = text[1:end]
    elif text.count(":") == 1 and "." in text:
        text = text.split(":", 1)[0]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def check_ip_allowed(client_ip: str, allow_ips: Any) -> bool:
    entries = _split_list(allow_ips)
    if not entries:
        return True
    addr = normalize_ip(client_ip)
    if addr is None:
        return False
    valid_found = False
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        valid_found = True
        if network.version == addr.version and addr in network:
            return True
    if not valid_found:
        return False
    return False


def _valid_ip_text(value: Any) -> str:
    addr = normalize_ip(str(value or "").strip())
    return str(addr) if addr is not None else ""


def get_client_ip(request: Request, trust_proxy: bool = False) -> str:
    if trust_proxy:
        forwarded = request.headers.get("x-forwarded-for") or ""
        # Trust the right-most valid hop. Reverse proxies append the peer they
        # actually saw (e.g. nginx $proxy_add_x_forwarded_for), so entries to the
        # left are client-supplied and must not choose allow_ips/rate-limit buckets.
        for part in reversed(forwarded.split(",")):
            ip = _valid_ip_text(part)
            if ip:
                return ip
        real_ip = _valid_ip_text(request.headers.get("x-real-ip") or "")
        if real_ip:
            return real_ip
    if request.client and request.client.host:
        return request.client.host
    return ""


def validate_api_request(
    db: Database,
    auth: Dict[str, Dict[str, Any]],
    model: str,
    client_ip: str,
    now: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Return None when the request is allowed, otherwise an error descriptor."""
    now = int(now) if now else now_ts()
    user = auth.get("user") or {}
    token = auth.get("token") or {}
    access_error = check_token_access(user, token, now=now)
    if access_error:
        return access_error
    if not model or not isinstance(model, str):
        return {"status": 400, "code": "invalid_model", "message": "请求缺少 model 字段"}
    if not model_allowed(token, model):
        return {
            "status": 403,
            "code": "model_not_allowed",
            "message": "当前 API Key 无权使用模型 %s" % model,
        }
    if not check_ip_allowed(client_ip, token.get("allow_ips")):
        return {
            "status": 403,
            "code": "ip_not_allowed",
            "message": "来源 IP %s 不在当前 API Key 的允许列表中" % (client_ip or "unknown"),
        }
    return None


# ---------------------------------------------------------------------------
# Shared token/model access rules (relay preflight, /v1/models, post-mod check)
# ---------------------------------------------------------------------------

def check_token_access(
    user: Mapping[str, Any], token: Mapping[str, Any], now: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    """Check account/token status and expiry; return an error descriptor or None.

    Pure and DB-free: callers pass the already-authenticated user/token rows.
    Kept as the single source of truth for the 401/403 semantics shared by
    ``/v1/messages``, ``/v1/chat/completions`` and ``/v1/models``.
    """
    now = int(now) if now else now_ts()
    if int(user.get("status") or 0) != 1:
        return {"status": 403, "code": "user_disabled", "message": "账号已被停用，请联系管理员"}
    if int(token.get("status") or 0) != 1:
        if int(token.get("auto_disabled") or 0) == 1:
            return {
                "status": 403,
                "code": "token_auto_disabled",
                "message": "当前 API Key 因今日预算达到上限已自动停用",
            }
        return {"status": 403, "code": "token_disabled", "message": "当前 API Key 已停用"}
    expires_at = int(token.get("expires_at") or 0)
    if expires_at > 0 and expires_at <= now:
        return {"status": 401, "code": "token_expired", "message": "当前 API Key 已过期"}
    return None


def allowed_model_names(token: Mapping[str, Any]) -> Optional[Set[str]]:
    """Return the model whitelist for a token, or None when unrestricted.

    Existing product semantics (do not change casually): the whitelist applies
    only when ``model_limits_enabled=1`` AND the list is non-empty without
    ``*``.  ``enabled=1`` with an empty list means unrestricted.
    """
    if int(token.get("model_limits_enabled") or 0) != 1:
        return None
    limits = parse_model_limits(token.get("model_limits"))
    if not limits or "*" in limits:
        return None
    return set(limits)


def model_allowed(token: Mapping[str, Any], model: str) -> bool:
    """Whether *model* may be called with this token (no DB lookup)."""
    allowed = allowed_model_names(token)
    return allowed is None or model in allowed


def model_is_enabled(db: Database, model: str) -> Optional[bool]:
    """Return the catalogue ``enabled`` flag, or None for legacy pass-through.

    Models without a catalogue row keep the legacy behaviour (callable; e.g.
    ``"*"`` channels).  DB errors propagate so callers can return a safe 500.
    """
    row = db.query_one("SELECT enabled FROM models WHERE model_name=?", (model,))
    if row is None:
        return None
    return int(row.get("enabled") or 0) == 1


# ---------------------------------------------------------------------------
# Subscription budgets
# ---------------------------------------------------------------------------

def get_active_subscription(db: Database, user_id: int, now: Optional[int] = None) -> Optional[Dict[str, Any]]:
    now = int(now) if now else now_ts()
    return db.query_one(
        "SELECT * FROM user_subscriptions WHERE user_id=? AND status=1 "
        "AND start_time<=? AND (end_time=0 OR end_time>?) ORDER BY id DESC LIMIT 1",
        (user_id, now, now),
    )


def reset_subscription_if_due(
    db: Database, sub: Dict[str, Any], now: Optional[int] = None, tz_offset: Optional[int] = None
) -> Dict[str, Any]:
    """Reset a subscription's usage when a local period has rolled over.

    The returned dict reflects the effective state even if the DB write failed
    (should not happen in normal operation). Safe to call repeatedly.
    """
    now = int(now) if now else now_ts()
    if tz_offset is None:
        tz_offset = get_timezone_offset(db)
    period = str(sub.get("quota_reset_period") or "day").lower()
    if period in ("never", ""):
        return sub
    start = period_start_ts(now, period, tz_offset)
    last_reset = int(sub.get("last_reset_at") or 0)
    if last_reset >= start:
        return sub
    next_reset = next_period_start_ts(now, period, tz_offset)
    try:
        db.execute(
            "UPDATE user_subscriptions SET amount_used=0, last_reset_at=?, next_reset_at=?, updated_at=? WHERE id=?",
            (start, next_reset, now, int(sub["id"])),
        )
    except Exception:
        pass
    updated = dict(sub)
    updated["amount_used"] = 0
    updated["last_reset_at"] = start
    updated["next_reset_at"] = next_reset
    return updated


def get_budget_state(
    db: Database,
    user_id: int,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
) -> Dict[str, Any]:
    now = int(now) if now else now_ts()
    if tz_offset is None:
        tz_offset = get_timezone_offset(db)
    sub = get_active_subscription(db, user_id, now)
    if sub is None:
        return {
            "has_subscription": False,
            "subscription_id": None,
            "limit": 0,
            "used": 0,
            "remaining": 0,
            "used_percent": 0.0,
            "reset_period": "",
            "period_start": 0,
            "next_reset_at": 0,
            "last_reset_at": 0,
            "start_time": 0,
            "end_time": 0,
            "amount_total": 0,
            "amount_used": 0,
        }
    sub = reset_subscription_if_due(db, sub, now=now, tz_offset=tz_offset)
    limit = max(0, int(sub.get("amount_total") or 0))
    used = max(0, int(sub.get("amount_used") or 0))
    remaining = max(0, limit - used)
    percent = (float(used) / float(limit) * 100.0) if limit > 0 else 0.0
    period = str(sub.get("quota_reset_period") or "day")
    return {
        "has_subscription": True,
        "subscription_id": int(sub["id"]),
        "limit": limit,
        "used": used,
        "remaining": remaining,
        "used_percent": round(percent, 2),
        "reset_period": period,
        "period_start": period_start_ts(now, period, tz_offset) if period != "never" else 0,
        "next_reset_at": int(sub.get("next_reset_at") or 0),
        "last_reset_at": int(sub.get("last_reset_at") or 0),
        "start_time": int(sub.get("start_time") or 0),
        "end_time": int(sub.get("end_time") or 0),
        "amount_total": limit,
        "amount_used": used,
    }


def validate_username(username: str) -> str:
    name = (username or "").strip()
    if not USERNAME_RE.match(name):
        raise ValueError("用户名需为 2–32 位字母、数字、下划线、点或短横线")
    return name


__all__ = [
    "SESSION_COOKIE",
    "validate_password",
    "hash_password",
    "verify_password",
    "get_session_secret",
    "create_session_token",
    "verify_session_token",
    "resolve_session_user",
    "get_session_user",
    "get_current_admin",
    "set_session_cookie",
    "clear_session_cookie",
    "bootstrap_admin",
    "generate_api_key",
    "mask_key",
    "key_candidates",
    "extract_api_key",
    "authenticate_api_key",
    "parse_model_limits",
    "normalize_ip",
    "check_ip_allowed",
    "get_client_ip",
    "validate_api_request",
    "get_active_subscription",
    "reset_subscription_if_due",
    "get_budget_state",
    "validate_username",
]
