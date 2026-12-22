"""Relay endpoints: ``POST /v1/messages``, ``POST /v1/chat/completions``,
``GET /v1/models``.

The router is created by :func:`create_relay_router` and expects the FastAPI
application to expose ``app.state.db`` (a :class:`myapi.db.Database`),
``app.state.http_client`` (an ``httpx.AsyncClient``) and optionally
``app.state.mod_engine`` (a ``myapi.mods.ModEngine``-compatible object) and
``app.state.settings``.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import math
import threading
import time
import uuid
from collections.abc import Mapping
from datetime import timedelta
from http import HTTPStatus
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import auth, budgets, channels, defaults, token_budgets, usage
from .db import get_timezone_offset, get_quota_per_unit
from .endpoints import ANTHROPIC_PATH, OPENAI_PATH
from .protocol_errors import (
    budget_error_response as _budget_error_response,
    budget_rule_error_response as _budget_rule_error_response,
    budget_unavailable_response as _budget_unavailable_response,
    concurrency_error_response as _concurrency_error_response,
    error_response as _error_response,
    token_monthly_budget_error_response as _token_monthly_budget_error_response,
)
from .providers import ENDPOINT_ANTHROPIC, ENDPOINT_OPENAI, ProviderError, get_provider
from .providers.base import merge_header_sets, normalize_endpoint
from .redaction import (
    collect_secrets as _collect_secrets,
    redact_obj as _redact_obj,
    redact_text as _redact_text,
)
from .timeutil import (
    local_hour,
    local_weekday,
    next_period_start_ts,
    now_ts,
    period_start_ts,
    today_bounds,
    ts_to_local_datetime,
)

try:  # module-level handle so tests / callers can patch ``relay.billing``
    from . import billing as billing
except Exception:  # pragma: no cover - billing is a required runtime module
    billing = None  # type: ignore

try:  # Starlette's disconnect exception; location is stable across versions.
    from starlette.requests import ClientDisconnect as _ClientDisconnect
except Exception:  # pragma: no cover - very old/new starlette fallback
    _ClientDisconnect = None  # type: ignore

logger = logging.getLogger("myapi.relay")

DEFAULT_MAX_BODY_BYTES = 20 * 1024 * 1024
RETRYABLE_STATUS_CODES = frozenset((408, 429))
CHANNEL_FAILURE_STATUS_CODES = frozenset((401, 403, 404, 408, 429))

_HOP_BY_HOP_HEADERS = frozenset(
    (
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-length",
        "content-encoding",
        "set-cookie",
        "set-cookie2",
        "www-authenticate",
        "location",
    )
)
_SAFE_RESPONSE_HEADERS = frozenset(
    (
        "content-type",
        "request-id",
        "x-request-id",
        "retry-after",
        "cache-control",
        "openai-processing-ms",
        "openai-version",
    )
)
_SAFE_RESPONSE_PREFIXES = (
    "anthropic-ratelimit-",
    "x-ratelimit-",
    "ratelimit-",
    "anthropic-",
)

# Redaction helpers live in ``myapi.redaction`` (shared with protocol errors).
_ESTIMATE_METHOD = (
    "char_heuristic_v1: prompt = ceil(ascii_chars/4 + non_ascii_chars) + 4*len(messages) + 8; "
    "completion = ceil(ascii_chars/4 + non_ascii_chars) over returned text/thinking/tool arguments"
)


# ---------------------------------------------------------------------------
# Usage estimation fallback (successful response without upstream usage)
# ---------------------------------------------------------------------------

def _estimate_tokens_from_text(text: Any) -> int:
    if not text:
        return 0
    s = str(text)
    ascii_chars = sum(1 for ch in s if ord(ch) < 128)
    non_ascii = len(s) - ascii_chars
    return max(1, int(math.ceil(ascii_chars / 4.0 + non_ascii)))


def _add_estimate_content(parts: List[str], content: Any) -> None:
    if isinstance(content, str):
        parts.append(content)
        return
    if isinstance(content, (list, tuple)):
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping):
                btype = block.get("type")
                if btype in ("text", "thinking"):
                    parts.append(str(block.get("text") or block.get("thinking") or ""))
                elif btype == "tool_result":
                    _add_estimate_content(parts, block.get("content"))
                    parts.append(json.dumps({k: v for k, v in block.items() if k != "content"}, ensure_ascii=False))
                else:
                    parts.append(json.dumps(block, ensure_ascii=False))


def _prompt_estimate_parts(body: Mapping[str, Any]) -> Tuple[str, int]:
    parts: List[str] = []
    _add_estimate_content(parts, body.get("system"))
    message_count = 0
    messages = body.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, Mapping):
                continue
            message_count += 1
            _add_estimate_content(parts, message.get("content"))
            for key in ("role", "name", "tool_call_id", "tool_calls"):
                value = message.get(key)
                if value is not None:
                    parts.append(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))
    if body.get("tools") is not None:
        parts.append(json.dumps(body.get("tools"), ensure_ascii=False))
    return "\n".join(p for p in parts if p), message_count


def _estimate_prompt_tokens(body: Any) -> int:
    if not isinstance(body, Mapping):
        return 8
    text, message_count = _prompt_estimate_parts(body)
    return max(1, _estimate_tokens_from_text(text) + 4 * message_count + 8)


def _completion_text_from_payload(protocol: str, payload: Any) -> str:
    if not isinstance(payload, Mapping):
        return ""
    parts: List[str] = []
    if protocol == "anthropic":
        for block in payload.get("content") or []:
            if not isinstance(block, Mapping):
                continue
            btype = block.get("type")
            if btype == "text":
                parts.append(str(block.get("text") or ""))
            elif btype == "thinking":
                parts.append(str(block.get("thinking") or ""))
            elif btype == "tool_use":
                parts.append(str(block.get("name") or ""))
                parts.append(json.dumps(block.get("input") if block.get("input") is not None else {}, ensure_ascii=False))
    else:
        for choice in payload.get("choices") or []:
            if not isinstance(choice, Mapping):
                continue
            message = choice.get("message")
            if not isinstance(message, Mapping):
                continue
            parts.append(str(message.get("content") or ""))
            parts.append(str(message.get("reasoning_content") or ""))
            for tool_call in message.get("tool_calls") or []:
                parts.append(json.dumps(tool_call, ensure_ascii=False))
    return "".join(parts)


def _estimated_usage(body: Any, completion_text: Any) -> Dict[str, int]:
    return {
        "prompt_tokens": _estimate_prompt_tokens(body),
        "completion_tokens": _estimate_tokens_from_text(completion_text),
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    }


# ---------------------------------------------------------------------------
# Budget reservations (persistent SQLite table; atomic across threads/workers)
# ---------------------------------------------------------------------------

def _int_setting(settings: Any, name: str, default: int) -> int:
    if settings is not None:
        raw = getattr(settings, name, None)
        if raw is not None and not isinstance(raw, bool):
            try:
                value = int(raw)
                if value >= 0:
                    return value
            except (TypeError, ValueError, OverflowError):
                pass
    return int(default)


_RESERVATION_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS quota_reservations ("
    "request_id TEXT PRIMARY KEY, "
    "user_id INTEGER NOT NULL, "
    "amount INTEGER NOT NULL, "
    "bound INTEGER NOT NULL DEFAULT 0, "
    "expires_at INTEGER NOT NULL, "
    "created_at INTEGER NOT NULL)"
)
_res_table_lock = threading.Lock()
_res_tables_ready: set = set()
_res_bound_cache: Dict[Tuple[Any, ...], int] = {}
_res_bound_cache_lock = threading.Lock()


def _relay_conn_tz_offset(conn: Any) -> int:
    try:
        row = conn.execute("SELECT value FROM options WHERE key='timezone_offset'").fetchone()
        if row is None or row[0] is None:
            return 8
        value = int(str(row[0]).strip())
    except Exception:
        return 8
    return value if -12 <= value <= 14 else 8


class _BudgetReservations:
    """Persistent, atomic per-user budget holds stored in ``quota_reservations``.

    ``acquire`` runs one ``BEGIN IMMEDIATE`` transaction that:
      1. prunes expired holds (``expires_at <= now``) -- TTL cleanup for leaked
         holds / crashed processes (next request always cleans up);
      2. reads the active subscription, applying a due period reset exactly like
         ``auth.get_budget_state`` (``last_reset_at = period_start``);
      3. computes ``available = max(0, limit - amount_used - SUM(active holds))``;
      4. if ``available <= 0`` -> denied (handler returns 429, no upstream call);
      5. reserves ``R = min(available, bound)`` and inserts the hold row.

    ``release`` deletes the row by ``request_id`` (idempotent).  The actual charge
    is still written only by :func:`myapi.usage.record_usage` (amount_used +=
    actual), then the hold is released; a crash between the two leaves only an
    expiring hold, never a stuck charge.  Mutex with WAL ``BEGIN IMMEDIATE``
    makes this safe across threads/event loops/workers; upstream calls are never
    serialized.
    """

    def _ensure_table(self, db: Any) -> None:
        path = getattr(db, "path", None)
        key = str(path) if path is not None else ("id:%d" % id(db))
        if key in _res_tables_ready:
            return
        with _res_table_lock:
            if key in _res_tables_ready:
                return
            db.execute(_RESERVATION_TABLE_DDL)
            try:
                db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_quota_reservations_user "
                    "ON quota_reservations(user_id, expires_at)"
                )
                db.execute(
                    "CREATE INDEX IF NOT EXISTS idx_quota_reservations_expires "
                    "ON quota_reservations(expires_at)"
                )
            except Exception:
                pass
            _res_tables_ready.add(key)

    def acquire(
        self,
        db: Any,
        user_id: int,
        request_id: str,
        bound: int,
        ttl: float,
        now_ts_value: Optional[int] = None,
        require_subscription: bool = True,
        is_admin: bool = False,
        tz_offset: Optional[int] = None,
    ) -> Dict[str, Any]:
        uid = int(user_id)
        now_epoch = int(now_ts_value) if now_ts_value is not None else int(time.time())
        bound_i = max(1, int(bound or 0))
        hold_seconds = max(1, int(math.ceil(float(ttl or 0))))
        expires_at = now_epoch + hold_seconds
        try:
            self._ensure_table(db)
            with db.transaction() as conn:
                conn.execute("DELETE FROM quota_reservations WHERE expires_at<=?", (now_epoch,))
                # v1.4.5: flexible member/global budget rules.  When any
                # applicable rule exists it becomes the primary source of truth.
                # A non-admin member with NO member rules keeps the legacy
                # subscription budget as an extra constraint; when no flexible
                # rule applies at all, the legacy gate is used alone (rollback /
                # pre-migration compatibility).
                def _legacy_budget(req_sub: bool) -> Dict[str, Any]:
                    sub = conn.execute(
                        "SELECT id, amount_total, amount_used, quota_reset_period, last_reset_at "
                        "FROM user_subscriptions WHERE user_id=? AND status=1 "
                        "AND start_time<=? AND (end_time=0 OR end_time>?) "
                        "ORDER BY id DESC LIMIT 1",
                        (uid, now_epoch, now_epoch),
                    ).fetchone()
                    if sub is None:
                        if req_sub:
                            # Policy: non-admin employees must have an active
                            # subscription; no sub means no budget gate would apply.
                            return {
                                "allowed": False, "error": "no_active_subscription",
                                "limit": 0, "used": 0, "held": 0, "available_before": 0,
                            }
                        return {
                            "allowed": True, "reserved": 0, "partial": False, "bound": bound_i,
                            "available_before": 0, "limit": 0, "used": 0, "held": 0,
                            "applicable": False,
                        }
                    sub_id = int(sub["id"])
                    limit = max(0, int(sub["amount_total"] or 0))
                    used = max(0, int(sub["amount_used"] or 0))
                    period = str(sub["quota_reset_period"] or "day").lower()
                    if period not in ("never", ""):
                        legacy_tz = _relay_conn_tz_offset(conn)
                        start = period_start_ts(now_epoch, period, legacy_tz)
                        try:
                            last_reset = int(sub["last_reset_at"] or 0)
                        except (TypeError, ValueError):
                            last_reset = 0
                        if last_reset < start:
                            nxt = next_period_start_ts(now_epoch, period, legacy_tz)
                            conn.execute(
                                "UPDATE user_subscriptions SET amount_used=0, last_reset_at=?, "
                                "next_reset_at=?, updated_at=? WHERE id=?",
                                (start, nxt, now_epoch, sub_id),
                            )
                            used = 0
                    if limit <= 0:
                        if req_sub:
                            return {
                                "allowed": False, "error": "budget_unavailable",
                                "limit": 0, "used": used, "held": 0, "available_before": 0,
                            }
                        # Admin exemption: an active subscription with a non-positive
                        # limit does not block self-use/operations and holds nothing.
                        return {
                            "allowed": True, "reserved": 0, "partial": False, "bound": bound_i,
                            "available_before": 0, "limit": 0, "used": used, "held": 0,
                            "applicable": False,
                        }
                    held_row = conn.execute(
                        "SELECT COALESCE(SUM(amount),0) FROM quota_reservations "
                        "WHERE user_id=? AND expires_at>?",
                        (uid, now_epoch),
                    ).fetchone()
                    held = int(held_row[0] or 0) if held_row is not None else 0
                    available = max(0, limit - used - held)
                    if available <= 0:
                        return {
                            "allowed": False, "error": "budget_exhausted", "limit": limit,
                            "used": used, "held": held, "available_before": 0,
                            "applicable": True,
                        }
                    return {
                        "allowed": True, "available": available, "limit": limit,
                        "used": used, "held": held, "applicable": True,
                    }

                flexible = budgets.evaluate_request_budget_conn(
                    conn,
                    uid,
                    is_admin=bool(is_admin),
                    now=now_epoch,
                    tz_offset=(
                        int(tz_offset) if tz_offset is not None
                        else _relay_conn_tz_offset(conn)
                    ),
                )
                if flexible.get("active"):
                    if not flexible.get("allowed"):
                        rule = flexible.get("rule") or {}
                        return {
                            "allowed": False,
                            "error": flexible.get("code") or "budget_exhausted",
                            "rule": rule,
                            "limit": int(rule.get("amount_quota") or 0),
                            "used": int(rule.get("used_quota") or 0),
                            "held": int(rule.get("held_quota") or 0),
                            "available_before": 0,
                        }
                    available = int(flexible.get("available") or 0)
                    # v1.4.5 P1 fix: members without any member rule keep their
                    # legacy subscription budget as an extra constraint even
                    # when a global rule exists.  A member with member rules is
                    # governed by those rules + global only (legacy is ignored).
                    if not is_admin and not flexible.get("has_member_rules"):
                        extra = _legacy_budget(False)
                        if extra.get("error") == "budget_exhausted":
                            return {
                                k: extra[k]
                                for k in ("allowed", "error", "limit", "used", "held", "available_before")
                            }
                        if extra.get("applicable") and extra.get("available") is not None:
                            available = min(available, int(extra["available"]))
                    reserved = min(available, bound_i)
                    partial = available < bound_i
                    conn.execute(
                        "DELETE FROM quota_reservations WHERE request_id=?", (str(request_id),)
                    )
                    conn.execute(
                        "INSERT INTO quota_reservations(request_id, user_id, amount, bound, expires_at, created_at) "
                        "VALUES(?, ?, ?, ?, ?, ?)",
                        (str(request_id), uid, int(reserved), bound_i, expires_at, now_epoch),
                    )
                    return {
                        "allowed": True, "reserved": int(reserved), "partial": bool(partial),
                        "bound": bound_i, "available_before": available,
                        "limit": available, "used": 0, "held": 0,
                        "expires_at": expires_at, "budget_rule": flexible.get("rule"),
                    }
                legacy = _legacy_budget(bool(require_subscription))
                if not legacy.get("allowed"):
                    return {
                        k: legacy[k]
                        for k in ("allowed", "error", "limit", "used", "held", "available_before")
                    }
                if not legacy.get("applicable"):
                    return {k: v for k, v in legacy.items() if k != "applicable"}
                available = int(legacy["available"])
                reserved = min(available, bound_i)
                partial = available < bound_i
                # Idempotent re-acquire for the same request_id (should not happen normally).
                conn.execute("DELETE FROM quota_reservations WHERE request_id=?", (str(request_id),))
                conn.execute(
                    "INSERT INTO quota_reservations(request_id, user_id, amount, bound, expires_at, created_at) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (str(request_id), uid, int(reserved), bound_i, expires_at, now_epoch),
                )
                return {
                    "allowed": True, "reserved": int(reserved), "partial": bool(partial),
                    "bound": bound_i, "available_before": available,
                    "limit": int(legacy["limit"]), "used": int(legacy["used"]),
                    "held": int(legacy["held"]), "expires_at": expires_at,
                }
        except Exception:
            logger.exception("budget reservation acquire failed")
            return {"allowed": False, "error": "reservation_failed"}

    def release(self, db: Any, user_id: Any, request_id: Any) -> None:
        if db is None or request_id is None:
            return
        try:
            self._ensure_table(db)
            with db.transaction() as conn:
                conn.execute("DELETE FROM quota_reservations WHERE request_id=?", (str(request_id),))
        except Exception:
            # TTL cleanup on a later acquire is the safety net.
            logger.debug("budget reservation release failed for %s (will expire by TTL)", request_id, exc_info=True)

    def renew(self, db: Any, request_id: Any, ttl: float, now_ts_value: Optional[int] = None) -> bool:
        """Extend an in-flight hold's expiry (heartbeat for long-running requests).

        Without this, a request lasting longer than ``reservation_ttl_sec``
        (default 1800 s) would lose its hold while still running and a
        concurrent request could be admitted against the same remaining budget.
        """
        if db is None or request_id is None:
            return False
        current = int(now_ts_value) if now_ts_value is not None else int(time.time())
        hold = max(1, int(math.ceil(float(ttl or 0))))
        try:
            self._ensure_table(db)
            with db.transaction() as conn:
                cur = conn.execute(
                    "UPDATE quota_reservations SET expires_at=? WHERE request_id=?",
                    (current + hold, str(request_id)),
                )
                return int(cur.rowcount or 0) > 0
        except Exception:
            logger.debug("budget reservation renew failed for %s", request_id, exc_info=True)
            return False

    def snapshot(self, db: Any, user_id: Optional[int] = None) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        if db is None:
            return out
        try:
            self._ensure_table(db)
            if user_id is None:
                rows = db.query(
                    "SELECT request_id, user_id, amount, bound, expires_at FROM quota_reservations ORDER BY created_at"
                )
            else:
                rows = db.query(
                    "SELECT request_id, user_id, amount, bound, expires_at FROM quota_reservations "
                    "WHERE user_id=? ORDER BY created_at",
                    (int(user_id),),
                )
        except Exception:
            return out
        for row in rows:
            uid = str(row["user_id"])
            out.setdefault(uid, {})[str(row["request_id"])] = {
                "amount": int(row["amount"] or 0), "bound": int(row["bound"] or 0),
                "expires_at": int(row["expires_at"] or 0),
            }
        return out

    def clear(self, db: Any) -> None:
        if db is None:
            return
        try:
            self._ensure_table(db)
            db.execute("DELETE FROM quota_reservations")
        except Exception:
            pass


_budget_reservations = _BudgetReservations()


def _start_reservation_renewal(
    db: Any, reservation: Optional[Dict[str, Any]], ttl: float
) -> None:
    """Keep an in-flight budget hold alive for the whole duration of a long request.

    The heartbeat task runs only while the request is alive; it is cancelled in
    ``_release_reservation`` (completion / failure / task-done safety net).
    """
    if not reservation or not reservation.get("allowed") or not reservation.get("reserved"):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    stop = asyncio.Event()
    reservation["_renew_stop"] = stop
    interval = max(0.2, min(30.0, float(ttl or 0) / 3.0))

    async def _beat() -> None:
        try:
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=interval)
                except asyncio.TimeoutError:
                    pass
                if stop.is_set():
                    break
                try:
                    _budget_reservations.renew(db, reservation.get("request_id"), ttl)
                except Exception:
                    logger.debug("budget reservation heartbeat failed", exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("budget reservation heartbeat crashed", exc_info=True)

    task = loop.create_task(_beat())
    reservation["_renew_task"] = task

    def _consume(t: Any) -> None:
        if not t.cancelled():
            try:
                t.exception()
            except Exception:
                pass

    task.add_done_callback(_consume)


def _stop_reservation_renewal(reservation: Optional[Dict[str, Any]]) -> None:
    if not reservation:
        return
    stop = reservation.pop("_renew_stop", None)
    if stop is not None:
        try:
            stop.set()
        except Exception:
            pass
    task = reservation.pop("_renew_task", None)
    if task is not None and not task.done():
        task.cancel()


def _release_reservation(reservation: Optional[Dict[str, Any]]) -> None:
    if not reservation or reservation.get("_released"):
        return
    reservation["_released"] = True
    _stop_reservation_renewal(reservation)
    try:
        _budget_reservations.release(
            reservation.get("db"), reservation.get("user_id"), reservation.get("request_id")
        )
    except Exception:
        logger.exception("failed to release budget reservation")


def _release_untaken_reservation(reservation: Optional[Dict[str, Any]]) -> None:
    """Task-done safety net: release a hold if the handler never handed it to a completion."""
    if reservation and not reservation.get("handed_off"):
        _release_reservation(reservation)


def _reservation_ttl(settings: Any) -> float:
    raw = getattr(settings, "reservation_ttl_sec", None) if settings is not None else None
    if raw is not None and not isinstance(raw, bool):
        try:
            value = float(raw)
            if value > 0:
                return value
        except (TypeError, ValueError, OverflowError):
            pass
    read = _float_setting(settings, "upstream_read_timeout", 600.0)
    return max(1800.0, read * 2.0 + 60.0)


def _reservation_candidate_times(now: int) -> List[int]:
    """Sample now + next weekday 10:00 (peak) + next weekend 12:00 (off-peak)."""
    times: List[int] = [int(now)]
    try:
        local = ts_to_local_datetime(now, 8)
        day = local
        for _ in range(8):
            day = day + timedelta(days=1)
            if day.isoweekday() <= 5:
                times.append(int(day.replace(hour=10, minute=0, second=0, microsecond=0).timestamp()))
                break
        day = local
        for _ in range(8):
            day = day + timedelta(days=1)
            if day.isoweekday() >= 6:
                times.append(int(day.replace(hour=12, minute=0, second=0, microsecond=0).timestamp()))
                break
    except Exception:
        pass
    return times


def _body_has_multimodal(body: Mapping[str, Any]) -> bool:
    """True when messages contain non-text content blocks (bounded by model input cap)."""
    media_types = ("image", "image_url", "video", "video_url", "document", "input_audio", "audio", "file")

    def walk(value: Any, depth: int = 0) -> bool:
        if depth > 8:
            return False
        if isinstance(value, Mapping):
            vtype = value.get("type")
            if isinstance(vtype, str) and vtype in media_types:
                return True
            if any(k in value for k in ("image_url", "video_url", "input_audio")):
                return True
            if "source" in value and isinstance(value.get("source"), Mapping):
                return True
            return any(walk(v, depth + 1) for v in value.values())
        if isinstance(value, (list, tuple)):
            return any(walk(v, depth + 1) for v in value)
        return False

    return walk(body.get("messages") if isinstance(body, Mapping) else None)


def _reservation_bound(
    db: Any,
    settings: Any,
    protocol: str,
    provider_keys: Sequence[str],
    body: Mapping[str, Any],
    model: str,
    now: int,
    multiplier: Any = 1.0,
) -> int:
    """Safe upper bound (quota) for one request, derived from the configured billing expression.

    Input token upper bound ``Tmax``: text-only -> ceil(body_utf8_bytes * 1.1) + 256
    (byte-level BPE tokens never exceed UTF-8 bytes); multimodal -> model input cap
    (settings.reserve_input_token_cap, default 1,000,000).  Output cap ``cmax``:
    max_completion_tokens/max_tokens if present, else reserve_default_max_output_tokens
    (default 65536); for DeepSeek Anthropic requests with thinking not explicitly
    disabled, the DeepSeek compat layer may raise effective max_tokens above the
    requested value, so cmax is raised to reserve_deepseek_thinking_max_output_tokens
    (default 393216, the model max_output from DeepSeek /models).
    The priced worst case evaluates the configured expression at (Tmax, Tmax, cmax),
    (Tmax, 0, cmax), (0, Tmax, cmax) and (0, 0, 0) for now, next weekday 10:00 (peak)
    and next weekend 12:00 (off-peak), multiplied by max(1, usage_multiplier) and
    rounded up + 1 quota.
    """
    if not isinstance(body, Mapping):
        body = {}
    try:
        body_bytes = len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    except Exception:
        body_bytes = 0
    input_cap = max(1, _int_setting(settings, "reserve_input_token_cap", 1_000_000))
    if _body_has_multimodal(body):
        tmax = input_cap
    else:
        tmax = min(input_cap, int(math.ceil(body_bytes * 1.1)) + 256)
    tmax = max(1, tmax)

    thinking = body.get("thinking")
    thinking_disabled = (
        isinstance(thinking, Mapping) and str(thinking.get("type") or "").lower() == "disabled"
    )
    if not thinking_disabled and str(body.get("reasoning_effort") or "").lower() == "none":
        thinking_disabled = True
    raw_max_out: Optional[int] = None
    for key in ("max_completion_tokens", "max_tokens"):
        value = body.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            raw_max_out = int(value)
            break
    default_out = max(1, _int_setting(settings, "reserve_default_max_output_tokens", 65536))
    cmax = raw_max_out if raw_max_out is not None else default_out
    if protocol == "anthropic" and "deepseek" in [str(p) for p in provider_keys] and not thinking_disabled:
        deepseek_cap = max(1, _int_setting(settings, "reserve_deepseek_thinking_max_output_tokens", 393216))
        cmax = max(cmax, deepseek_cap)
    cmax = max(1, int(cmax))

    billing_module = _load_billing_module()
    expr: Optional[str] = None
    tz_offset = 8
    try:
        tz_offset = int(get_timezone_offset(db))
    except Exception:
        tz_offset = 8
    if billing_module is not None and hasattr(billing_module, "get_billing_config"):
        try:
            cfg = billing_module.get_billing_config(db) or {}
            exprs = cfg.get("expressions") if isinstance(cfg, Mapping) else None
            if isinstance(exprs, Mapping):
                expr = exprs.get(model)
            if not expr:
                expr = cfg.get("default_expr") if isinstance(cfg, Mapping) else None
        except Exception:
            expr = None
    if not expr:
        expr = defaults.DEFAULT_BILLING_FALLBACK

    try:
        mult = float(multiplier) if multiplier is not None and not isinstance(multiplier, bool) else 1.0
        if not math.isfinite(mult) or mult < 1.0:
            mult = 1.0
    except (TypeError, ValueError, OverflowError):
        mult = 1.0
    safety = _float_setting(settings, "reservation_safety_multiplier", 1.0)
    if safety < 1.0:
        safety = 1.0

    # Bounds only change when the expression/model/token caps/hour bucket change;
    # cache so concurrent identical requests do not each re-evaluate the expression
    # (evaluate_expr parses on every call and would otherwise block the event loop).
    cache_key = (
        str(getattr(db, "path", "") or id(db)), model, expr, int(tmax), int(cmax),
        int(tz_offset), int(now) // 3600, round(mult, 6), round(safety, 6),
    )
    with _res_bound_cache_lock:
        cached = _res_bound_cache.get(cache_key)
    if cached is not None:
        return cached

    corners = ((tmax, tmax, cmax), (tmax, 0, cmax), (0, tmax, cmax), (0, 0, 0))
    worst_raw = 0.0
    for at in _reservation_candidate_times(now):
        for p, cr, c in corners:
            raw: Optional[float] = None
            if billing_module is not None and hasattr(billing_module, "evaluate_expr"):
                try:
                    res = billing_module.evaluate_expr(expr, p=p, c=c, cr=cr, at=at, tz_offset=tz_offset)
                    raw = float(getattr(res, "raw", 0.0))
                except Exception:
                    raw = None
            if raw is None:
                # Invalid configured expression -> settle will use DEFAULT_BILLING_FALLBACK;
                # bound that formula at the same worst-case corner (it is monotonic).
                raw = float(p * 2 + cr * 0.04 + c * 8)
            if raw > worst_raw:
                worst_raw = raw
    bound = int(math.ceil(worst_raw * mult * safety)) + 1
    bound = max(1, bound)
    with _res_bound_cache_lock:
        if len(_res_bound_cache) > 512:
            _res_bound_cache.clear()
        _res_bound_cache[cache_key] = bound
    return bound


def _status_text(status: int) -> str:
    try:
        return HTTPStatus(int(status)).phrase
    except Exception:
        return "Upstream error"


def _clean_message(value: Any, limit: int = 1000) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        return text[:limit]
    return text


def _clean_code(value: Any, limit: int = 100) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _extract_error_from_mapping(data: Any) -> Tuple[str, str]:
    """Pull ``(message, code)`` out of Anthropic/OpenAI/generic error JSON."""
    if not isinstance(data, Mapping):
        return "", ""
    err = data.get("error")
    message = ""
    code = ""
    if isinstance(err, Mapping):
        code = err.get("code") or err.get("type") or ""
        message = err.get("message") or err.get("msg") or ""
    elif isinstance(err, str):
        message = err
        code = data.get("code") or data.get("type") or ""
    if not message:
        message = data.get("message") or data.get("detail") or data.get("msg") or ""
    if not code:
        code = data.get("code") or data.get("type") or ""
    if not message:
        base_resp = data.get("base_resp")
        if isinstance(base_resp, Mapping):
            message = base_resp.get("status_msg") or ""
            if not code:
                code = base_resp.get("status_code") or ""
    return _clean_message(message), _clean_code(code)


def _extract_error_info(raw: Any, secrets: Optional[Sequence[str]] = None) -> Tuple[str, str]:
    """Extract ``(message, code)`` from a raw upstream error body (redacted + length-limited)."""

    def finish(message: Any, code: Any) -> Tuple[str, str]:
        return (
            _redact_text(message, secrets, 1000),
            _redact_text(code, secrets, 100),
        )

    if raw is None:
        return "", ""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        text = bytes(raw).decode("utf-8", "replace").strip()
    else:
        text = str(raw).strip()
    if not text:
        return "", ""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        data = None
    if isinstance(data, Mapping):
        message, code = _extract_error_from_mapping(data)
        if message or code:
            if not message:
                message = text
            return finish(message, code)
        return finish(text, "")
    if isinstance(data, str):
        return finish(data, "")
    return finish(text, "")


def _format_exc(exc: BaseException, secrets: Optional[Sequence[str]] = None) -> str:
    text = _redact_text(str(exc), secrets, 400)
    name = type(exc).__name__
    if text:
        return _redact_text("%s: %s" % (name, text), secrets, 500)
    return name


# ---------------------------------------------------------------------------
# Response header safety
# ---------------------------------------------------------------------------

def _safe_response_headers(headers: Any, secrets: Optional[Sequence[str]] = None) -> Dict[str, str]:
    """Allow only harmless upstream response headers (no hop-by-hop, no length,
    no encoding, no cookies)."""
    out: Dict[str, str] = {}
    if headers is None:
        return out
    try:
        items = list(headers.items())
    except Exception:
        return out
    for name, value in items:
        key = str(name or "").strip().lower()
        if not key or key in _HOP_BY_HOP_HEADERS:
            continue
        if not (key in _SAFE_RESPONSE_HEADERS or key.startswith(_SAFE_RESPONSE_PREFIXES)):
            continue
        if value is None:
            continue
        text = _redact_text(value, secrets, 512)
        try:
            text = text.encode("latin-1", "replace").decode("latin-1")
        except Exception:
            continue
        out[key] = text
    return out


def _upstream_request_id(headers: Any) -> str:
    if headers is None:
        return ""
    for key in ("request-id", "x-request-id", "anthropic-request-id"):
        try:
            value = headers.get(key)
        except Exception:
            value = None
        if value:
            return _clean_code(value, 128)
    return ""


def _ensure_request_id_header(headers: Dict[str, str], request_id: Optional[str]) -> Dict[str, str]:
    if request_id and "request-id" not in headers and "x-request-id" not in headers:
        headers["x-request-id"] = request_id
    return headers


# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------

def _float_setting(settings: Any, name: str, default: float) -> float:
    if settings is not None:
        raw = getattr(settings, name, None)
        if raw is not None and not isinstance(raw, bool):
            try:
                value = float(raw)
                if math.isfinite(value) and value > 0:
                    return value
            except (TypeError, ValueError, OverflowError):
                pass
    return float(default)


def _max_body_bytes(settings: Any) -> int:
    if settings is not None:
        raw = getattr(settings, "max_body_bytes", None)
        if raw is not None and not isinstance(raw, bool):
            try:
                value = int(raw)
                if value > 0:
                    return value
            except (TypeError, ValueError, OverflowError):
                pass
    return DEFAULT_MAX_BODY_BYTES


def _upstream_timeout(settings: Any) -> httpx.Timeout:
    connect = _float_setting(settings, "upstream_connect_timeout", 10.0)
    read = _float_setting(settings, "upstream_read_timeout", 600.0)
    write = _float_setting(settings, "upstream_write_timeout", 60.0)
    return httpx.Timeout(connect=connect, read=read, write=write, pool=connect)


def _max_attempts(settings: Any, db: Any, total: int) -> int:
    """Default: try every candidate; optional cap via settings attribute
    ``max_retry_channels`` or option ``routing.max_retry_channels``."""
    raw: Any = None
    if settings is not None:
        raw = getattr(settings, "max_retry_channels", None)
        if raw is None:
            raw = getattr(settings, "relay_max_attempts", None)
    if raw is None:
        try:
            raw = db.scalar("SELECT value FROM options WHERE key='routing.max_retry_channels'", (), None)
        except Exception:
            raw = None
    try:
        cap = int(raw)
    except (TypeError, ValueError, OverflowError):
        cap = 0
    if cap <= 0:
        return total
    return max(1, min(total, cap))


class _BodyTooLarge(Exception):
    def __init__(self, limit: int):
        super().__init__("request body too large")
        self.limit = limit


class _ClientGone(Exception):
    pass


async def _read_request_body(request: Request, limit: int) -> bytes:
    """Read the body while enforcing ``limit`` bytes (Content-Length + stream)."""
    if limit <= 0:
        limit = DEFAULT_MAX_BODY_BYTES
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > limit:
                raise _BodyTooLarge(limit)
        except ValueError:
            pass
    chunks: List[bytes] = []
    total = 0
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if total > limit:
                raise _BodyTooLarge(limit)
            chunks.append(chunk)
    except _BodyTooLarge:
        raise
    except Exception as exc:
        if _ClientDisconnect is not None and isinstance(exc, _ClientDisconnect):
            raise _ClientGone()
        if "disconnect" in type(exc).__name__.lower():
            raise _ClientGone()
        raise
    return b"".join(chunks)


def _client_anthropic_headers(request: Request, protocol: str) -> Dict[str, str]:
    """Forward the Anthropic protocol negotiation headers from the client."""
    if protocol != "anthropic":
        return {}
    out: Dict[str, str] = {}
    for name in ("anthropic-version", "anthropic-beta"):
        value = request.headers.get(name)
        if value and len(value) <= 1024 and "\r" not in value and "\n" not in value:
            out[name] = value.strip()
    return out


def _ctx_upstream_headers(ctx: Mapping[str, Any]) -> Dict[str, str]:
    raw = ctx.get("upstream_headers") if isinstance(ctx, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    out: Dict[str, str] = {}
    for name, value in raw.items():
        if value is None:
            continue
        key = str(name or "").strip()
        if not key or any(ch in key for ch in "\r\n:"):
            continue
        if key.lower() in ("host", "content-length", "transfer-encoding", "connection"):
            continue
        out[key] = str(value).replace("\r", " ").replace("\n", " ")[:2048]
    return out


def _timezone_offset(db: Any, settings: Any) -> int:
    try:
        return int(get_timezone_offset(db))
    except Exception:
        raw = getattr(settings, "timezone_offset", 8) if settings is not None else 8
        try:
            value = int(raw)
        except (TypeError, ValueError, OverflowError):
            return 8
        return value if -12 <= value <= 14 else 8


def _build_ctx(
    *,
    db: Any,
    user: Mapping[str, Any],
    token: Mapping[str, Any],
    body: Mapping[str, Any],
    model: str,
    stream: bool,
    budget: Mapping[str, Any],
    path: str,
    now: int,
    tz_offset: int,
) -> Dict[str, Any]:
    hour = local_hour(now, tz_offset)
    weekday = local_weekday(now, tz_offset)
    token_used_today = 0
    try:
        day_start, day_end = today_bounds(tz_offset, now=now)
        token_used_today = int(
            db.scalar(
                "SELECT COALESCE(SUM(quota), 0) FROM logs WHERE token_id=? AND created_at>=? AND created_at<?",
                (int(token["id"]), day_start, day_end),
                0,
            )
            or 0
        )
    except Exception:
        logger.exception("failed to compute token_used_today; defaulting to 0")
        token_used_today = 0
    user_group = str(user.get("group_name") or user.get("group") or "default")
    token_group = str(token.get("group_name") or user_group or "default")
    budget_state = {
        "limit": int(budget.get("limit") or 0),
        "used": int(budget.get("used") or 0),
        "remaining": int(budget.get("remaining") or 0),
        "used_percent": float(budget.get("used_percent") or 0.0),
    }
    return {
        "request": {
            "path": path,
            "method": "POST",
            "model": model,
            "stream": bool(stream),
        },
        "user": {
            "id": int(user["id"]),
            "username": str(user.get("username") or ""),
            "display_name": str(user.get("display_name") or ""),
            "group_name": user_group,
            "role": int(user.get("role") or 1),
            "status": int(user.get("status") or 1),
        },
        "token": {
            "id": int(token["id"]),
            "user_id": int(token.get("user_id") or user["id"]),
            "name": str(token.get("name") or ""),
            "group_name": token_group,
        },
        "group": token_group,
        "body": dict(body),
        "budget": budget_state,
        "token_used_today": token_used_today,
        "quota_used_percent": budget_state["used_percent"],
        "hour": hour,
        "weekday": weekday,
        "now": int(now),
        "route": {"force_channel": None, "priority_replace": {}},
        "upstream_headers": {},
        "usage": {},
        "usage_multiplier": 1.0,
        "reject": None,
        "mod_results": [],
    }


async def _prepare_request(mod_engine: Any, ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Run ``mod_engine.prepare_request``; mod failures must never break relay."""
    if mod_engine is None:
        return ctx
    fn = getattr(mod_engine, "prepare_request", None)
    if not callable(fn):
        return ctx
    try:
        result = await fn(ctx)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("mod_engine.prepare_request failed; using original ctx")
        return ctx
    if isinstance(result, Mapping):
        merged: Dict[str, Any] = dict(result)
        # Guarantee the keys relay relies on, even if a mod engine returned a
        # partial dict.
        for key in ("request", "user", "token", "body", "budget", "route", "upstream_headers"):
            if key not in merged or merged.get(key) is None:
                merged[key] = ctx.get(key)
        if not isinstance(merged.get("route"), Mapping):
            merged["route"] = {"force_channel": None, "priority_replace": {}}
        if not isinstance(merged.get("upstream_headers"), Mapping):
            merged["upstream_headers"] = {}
        if not isinstance(merged.get("request"), Mapping):
            merged["request"] = ctx.get("request", {})
        return merged
    return ctx


def _normalize_reject(reject: Any) -> Optional[Dict[str, Any]]:
    if reject is None or reject is False:
        return None
    if isinstance(reject, Mapping):
        raw_status = reject.get("status", 403)
        try:
            status = int(raw_status)
        except (TypeError, ValueError, OverflowError):
            status = 403
        if status < 400 or status > 599:
            status = 403
        message = str(reject.get("message") or "请求被规则拒绝")
        code = str(reject.get("code") or "request_rejected")
        error_type = reject.get("error_type") or reject.get("type")
        if not isinstance(error_type, str) or not error_type.strip():
            error_type = None
        return {"status": status, "message": message, "code": code, "error_type": error_type}
    text = str(reject).strip()
    if not text:
        return None
    return {"status": 403, "message": text, "code": "request_rejected", "error_type": None}


def _apply_mod_body(
    ctx: Mapping[str, Any],
    original_body: Dict[str, Any],
    original_model: str,
) -> Tuple[Dict[str, Any], str, bool]:
    """Apply mods' ``ctx["body"]`` / model changes and return (body, model, stream)."""
    body: Dict[str, Any] = dict(original_body)
    ctx_body = ctx.get("body")
    if isinstance(ctx_body, Mapping):
        body = dict(ctx_body)
    request_info = ctx.get("request") if isinstance(ctx.get("request"), Mapping) else {}
    req_model = request_info.get("model")
    body_model = body.get("model")
    model = original_model
    if isinstance(body_model, str) and body_model.strip() and body_model.strip() != original_model:
        model = body_model.strip()
    elif isinstance(req_model, str) and req_model.strip() and req_model.strip() != original_model:
        model = req_model.strip()
    elif isinstance(ctx.get("model"), str) and ctx["model"].strip() and ctx["model"].strip() != original_model:
        model = ctx["model"].strip()
    if not isinstance(body.get("model"), str) or body.get("model") != model:
        body = dict(body)
        body["model"] = model
    raw_stream = body.get("stream")
    if isinstance(raw_stream, bool):
        stream = raw_stream
    elif raw_stream in (1, 0):
        stream = bool(raw_stream)
    elif isinstance(raw_stream, str):
        stream = raw_stream.strip().lower() in ("true", "1", "yes", "on")
    else:
        stream = bool(raw_stream)
    if "stream" in body and body.get("stream") is not stream:
        body = dict(body)
        body["stream"] = stream
    return body, model, stream


async def _filter_candidates(mod_engine: Any, ctx: Dict[str, Any], candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Ask the mod engine to reorder the candidates (never widen the set)."""
    if not candidates or mod_engine is None:
        return list(candidates)
    fn = getattr(mod_engine, "filter_channels", None)
    if not callable(fn):
        return list(candidates)
    try:
        result = await fn(ctx, candidates)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("mod_engine.filter_channels failed; keeping original order")
        return list(candidates)
    if result is None or not isinstance(result, (list, tuple)):
        return list(candidates)
    if len(result) == 0:
        return []  # explicit "no channel allowed"
    by_id: Dict[int, Dict[str, Any]] = {}
    by_name: Dict[str, Dict[str, Any]] = {}
    for channel in candidates:
        try:
            by_id[int(channel.get("id"))] = channel
        except (TypeError, ValueError, OverflowError):
            continue
        by_name[str(channel.get("name") or "")] = channel
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in result:
        matched: Optional[Dict[str, Any]] = None
        if isinstance(item, Mapping):
            try:
                matched = by_id.get(int(item.get("id")))
            except (TypeError, ValueError, OverflowError):
                matched = None
            if matched is None:
                matched = by_name.get(str(item.get("name") or ""))
        elif not isinstance(item, bool):
            try:
                matched = by_id.get(int(item))
            except (TypeError, ValueError, OverflowError):
                matched = None
            if matched is None:
                matched = by_name.get(str(item))
        if matched is None:
            continue
        try:
            cid = int(matched.get("id"))
        except (TypeError, ValueError, OverflowError):
            continue
        if cid in seen:
            continue
        seen.add(cid)
        out.append(matched)
    if not out:
        # Engine returned only unknown items -- safer to keep the original order.
        return list(candidates)
    return out


# ---------------------------------------------------------------------------
# Billing / usage finalization
# ---------------------------------------------------------------------------

def _load_billing_module() -> Any:
    """Import ``myapi.billing`` lazily so tests / partial installs can stub it."""
    if billing is not None:
        return billing
    package = __package__ or "myapi"
    try:
        return importlib.import_module(package + ".billing")
    except Exception:
        return None


def _fallback_quota(
    billing_module: Any,
    db: Any,
    *,
    p: int,
    c: int,
    cr: int,
    at: int,
) -> int:
    """Evaluate ``defaults.DEFAULT_BILLING_FALLBACK`` as safely as possible."""
    expr = defaults.DEFAULT_BILLING_FALLBACK
    if billing_module is not None and hasattr(billing_module, "evaluate_expr"):
        try:
            tz_offset = 8
            try:
                tz_offset = int(get_timezone_offset(db))
            except Exception:
                tz_offset = 8
            result = billing_module.evaluate_expr(
                expr, p=p, c=c, cr=cr, at=at, tz_offset=tz_offset
            )
            quota = int(round(float(getattr(result, "quota", result))))
            return quota if quota > 0 else 0
        except Exception:
            logger.exception("billing fallback evaluate_expr failed; using literal formula")
    # Last resort: literal value of defaults.DEFAULT_BILLING_FALLBACK = p*2 + cr*0.04 + c*8
    try:
        raw = p * 2 + cr * 0.04 + c * 8
    except Exception:
        raw = 0
    try:
        quota = int(round(float(raw)))
    except Exception:
        quota = 0
    return quota if quota > 0 else 0


def _compute_charge(
    db: Any,
    model_name: str,
    final_usage: Mapping[str, int],
    at: int,
) -> Tuple[int, str]:
    """Return ``(quota, tier)`` using billing.compute_quota with fallback."""
    p = int(final_usage.get("prompt_tokens") or 0)
    c = int(final_usage.get("completion_tokens") or 0)
    cr = int(final_usage.get("cache_read_tokens") or 0)
    cc = int(final_usage.get("cache_creation_tokens") or 0)
    billing_module = _load_billing_module()
    if billing_module is not None and hasattr(billing_module, "compute_quota"):
        try:
            result = billing_module.compute_quota(
                db,
                model_name,
                prompt_tokens=p,
                completion_tokens=c,
                cache_read_tokens=cr,
                cache_creation_tokens=cc,
                at=at,
            )
            quota = int(round(float(getattr(result, "quota", result))))
            tier = str(getattr(result, "tier", "") or "")
            return (quota if quota > 0 else 0), tier
        except Exception as exc:
            logger.warning(
                "billing.compute_quota failed for model %r (%s); falling back to DEFAULT_BILLING_FALLBACK",
                model_name,
                exc,
            )
    quota = _fallback_quota(billing_module, db, p=p, c=c, cr=cr, at=at)
    return quota, "fallback"


def _resolve_multiplier(raw: Any) -> float:
    if raw is None or isinstance(raw, bool):
        return 1.0
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return 1.0
    if not math.isfinite(value):
        return 1.0
    if value < 0:
        return 0.0
    return value


def _nonneg_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if number > 0 else 0


def _resolve_final_usage(protocol: str, base_usage: Mapping[str, int], ctx: Mapping[str, Any]) -> Dict[str, int]:
    """Merge mod-modified ``ctx["usage"]`` over the accumulated usage."""
    base = usage.coerce_usage(base_usage)
    override = ctx.get("usage") if isinstance(ctx, Mapping) else None
    if not isinstance(override, Mapping) or not override:
        return base
    if any(key in override for key in usage.USAGE_KEYS):
        merged = dict(base)
        for key in usage.USAGE_KEYS:
            if key in override:
                merged[key] = _nonneg_int(override[key])
        return merged
    raw_keys = (
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "prompt_cache_hit_tokens",
    )
    if any(key in override for key in raw_keys):
        return usage.normalize_usage(protocol, override)
    return base


class _Completion:
    """Runs response/usage mod hooks, billing and the atomic usage record once."""

    def __init__(
        self,
        *,
        db: Any,
        settings: Any,
        mod_engine: Any,
        ctx: Dict[str, Any],
        protocol: str,
        user_id: int,
        token_id: Optional[int],
        channel: Optional[Mapping[str, Any]],
        model_name: str,
        upstream_model: str,
        endpoint: str,
        stream: bool,
        request_id: str,
        start_mono: float,
        other: Optional[Mapping[str, Any]] = None,
        reservation: Optional[Dict[str, Any]] = None,
        secrets: Optional[Sequence[str]] = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.mod_engine = mod_engine
        self.ctx = ctx if isinstance(ctx, dict) else {}
        self.protocol = protocol
        self.user_id = int(user_id)
        self.token_id = int(token_id) if token_id is not None else None
        self.channel = dict(channel) if isinstance(channel, Mapping) else None
        self.model_name = model_name
        self.upstream_model = upstream_model
        self.endpoint = endpoint
        self.stream = bool(stream)
        self.request_id = request_id
        self.start_mono = start_mono
        self.other = dict(other or {})
        self.reservation = reservation
        self.secrets = list(secrets or [])
        if self.reservation is not None:
            # The completion now owns the hold; release happens in run()'s finally
            # after the log/charge has been written (or if billing raised).
            self.reservation["handed_off"] = True
        self.done = False
        self.synced = False
        self.result: Optional[Dict[str, Any]] = None

    async def run(
        self,
        *,
        accumulated_usage: Mapping[str, int],
        status: int,
        error_code: str = "",
        error_message: str = "",
        first_token_ms: Optional[int] = None,
        upstream_status: Optional[int] = None,
        channel_success: bool = False,
        channel_failure: Optional[str] = None,
        estimated_usage: Optional[Mapping[str, int]] = None,
    ) -> Optional[Dict[str, Any]]:
        if self.done:
            return self.result
        self.done = True
        base_usage = usage.coerce_usage(accumulated_usage)
        try:
            await self._run_hooks(base_usage, status, upstream_status)
        finally:
            try:
                if not self.synced:
                    self.synced = True
                    try:
                        self._finish_sync(
                            base_usage,
                            status=status,
                            error_code=error_code,
                            error_message=error_message,
                            first_token_ms=first_token_ms,
                            upstream_status=upstream_status,
                            channel_success=channel_success,
                            channel_failure=channel_failure,
                            estimated_usage=estimated_usage,
                        )
                    except Exception:
                        logger.exception("relay finalize (billing / record_usage) failed for %s", self.request_id)
            finally:
                # Release only AFTER the actual charge (record_usage) has been written.
                _release_reservation(self.reservation)
        return self.result

    async def _run_hooks(
        self,
        base_usage: Mapping[str, int],
        status: int,
        upstream_status: Optional[int],
    ) -> None:
        ctx = self.ctx
        ctx["usage"] = dict(base_usage)
        if self.mod_engine is None:
            return
        hook_status = int(upstream_status) if upstream_status is not None else (200 if status == 1 else 502)
        info: Dict[str, Any] = {"status": hook_status, "usage": dict(base_usage)}

        on_response = getattr(self.mod_engine, "on_response", None)
        if callable(on_response):
            try:
                res = await on_response(ctx, info)
                if isinstance(res, Mapping) and isinstance(res.get("usage"), Mapping):
                    if ctx.get("usage") == dict(base_usage) or ctx.get("usage") is None:
                        ctx["usage"] = dict(res["usage"])
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("mod_engine.on_response failed; continuing")
        info_usage = info.get("usage")
        if (
            isinstance(info_usage, Mapping)
            and dict(info_usage) != dict(base_usage)
            and ctx.get("usage") == dict(base_usage)
        ):
            ctx["usage"] = dict(info_usage)

        on_usage = getattr(self.mod_engine, "on_usage", None)
        if callable(on_usage):
            try:
                res = await on_usage(ctx)
                if isinstance(res, Mapping) and isinstance(res.get("usage"), Mapping):
                    merged = dict(ctx.get("usage") or base_usage)
                    merged.update(res["usage"])
                    ctx["usage"] = merged
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("mod_engine.on_usage failed; continuing")

    def _finish_sync(
        self,
        base_usage: Mapping[str, int],
        *,
        status: int,
        error_code: str,
        error_message: str,
        first_token_ms: Optional[int],
        upstream_status: Optional[int],
        channel_success: bool,
        channel_failure: Optional[str],
        estimated_usage: Optional[Mapping[str, int]] = None,
    ) -> None:
        ctx = self.ctx
        final_usage = _resolve_final_usage(self.protocol, base_usage, ctx)
        multiplier = _resolve_multiplier(ctx.get("usage_multiplier", 1.0))
        now = int(now_ts())
        elapsed = max(0.0, time.monotonic() - self.start_mono)
        use_time = round(elapsed, 3)
        status_i = 1 if status else 0
        usage_source = "upstream"
        if (
            status_i == 1
            and not usage.usage_has_tokens(final_usage)
            and estimated_usage is not None
            and usage.usage_has_tokens(estimated_usage)
        ):
            # Successful response without any upstream usage: bill a conservative
            # local estimate instead of silently charging 0 (flagged in `other`).
            final_usage = usage.coerce_usage(estimated_usage)
            usage_source = "estimated"
        if status_i == 0 and not usage.usage_has_tokens(final_usage):
            quota, tier = 0, ""
        else:
            quota, tier = _compute_charge(self.db, self.model_name, final_usage, now)
        if multiplier != 1.0:
            quota = int(round(quota * multiplier))
        if quota < 0:
            quota = 0

        channel = self.channel
        channel_id: Optional[int] = None
        channel_name = ""
        if channel is not None:
            try:
                channel_id = int(channel.get("id"))
            except (TypeError, ValueError, OverflowError):
                channel_id = None
            channel_name = str(channel.get("name") or "")
            try:
                if status_i == 1 and channel_success and channel_id is not None:
                    channels.record_channel_success(self.db, channel_id, now=now)
                elif status_i == 0 and channel_failure and channel_id is not None:
                    channels.record_channel_failure(
                        self.db, self.settings, channel,
                        _redact_text(channel_failure, self.secrets, 500), now=now,
                    )
            except Exception:
                logger.exception("failed to update channel state for channel %s", channel_id)

        code_text = _redact_text(error_code, self.secrets, 100)
        message_text = _redact_text(error_message, self.secrets, 2000) if error_message else ""
        if status_i == 0:
            if not code_text:
                code_text = "request_failed"
            if not message_text:
                message_text = "请求失败"

        other = dict(self.other or {})
        concurrency_meta = self.ctx.get("_concurrency_meta")
        if isinstance(concurrency_meta, Mapping):
            for key, value in concurrency_meta.items():
                other.setdefault(str(key), value)
        other.setdefault("channel_name", channel_name)
        other.setdefault("upstream_status", upstream_status)
        other.setdefault("usage_multiplier", multiplier)
        other.setdefault("attempts", 1)
        other.setdefault("retries", max(0, int(other.get("attempts") or 1) - 1))
        reserved: Optional[int] = None
        if self.reservation and self.reservation.get("reserved"):
            reserved = int(self.reservation.get("reserved") or 0)
            other["reserved_quota"] = reserved
            if self.reservation.get("partial"):
                other["reservation_partial"] = True
            if status_i == 1 and quota > reserved:
                other["reserve_overage"] = int(quota - reserved)
                other["budget_overage"] = True
                logger.warning(
                    "budget reservation overage request=%s model=%s reserved=%s actual=%s (overage=%s)",
                    self.request_id, self.model_name, reserved, quota, quota - reserved,
                )
        if usage_source == "estimated":
            other["usage_missing"] = True
            other["usage_estimated"] = True
            other["usage_estimate_method"] = _ESTIMATE_METHOD
            logger.warning(
                "successful request %s (model=%s, channel=%s) carried no upstream usage; "
                "using local estimate prompt=%s completion=%s (other.usage_estimated=true)",
                self.request_id, self.model_name, channel_name or "-",
                final_usage.get("prompt_tokens"), final_usage.get("completion_tokens"),
            )
        elif status_i == 1 and not usage.usage_has_tokens(final_usage):
            # Defensive: no estimate available -> never silently look like a normal zero-cost request.
            other["usage_missing"] = True
            logger.warning(
                "successful request %s (model=%s, channel=%s) carried no upstream usage; "
                "logged tokens=0, quota=0 and flagged other.usage_missing=true",
                self.request_id,
                self.model_name,
                channel_name or "-",
            )

        log_id = 0
        try:
            log_id = usage.record_usage(
                self.db,
                user_id=self.user_id,
                token_id=self.token_id,
                channel_id=channel_id,
                model_name=self.model_name,
                upstream_model=self.upstream_model,
                usage=final_usage,
                quota=quota,
                tier=tier,
                use_time=use_time,
                first_token_ms=first_token_ms,
                status=status_i,
                error_code=code_text,
                error_message=message_text,
                endpoint=self.endpoint,
                stream=self.stream,
                request_id=self.request_id,
                other=other,
                created_at=now,
            )
        except Exception:
            logger.exception("usage.record_usage failed for %s", self.request_id)

        self.result = {
            "log_id": log_id,
            "quota": quota,
            "tier": tier,
            "usage": final_usage,
            "status": status_i,
            "use_time": use_time,
            "first_token_ms": first_token_ms,
            "usage_multiplier": multiplier,
            "error_code": code_text,
            "error_message": message_text,
            "model_name": self.model_name,
            "upstream_model": self.upstream_model,
            "channel_id": channel_id,
            "usage_source": usage_source,
            "reserved": reserved,
        }


def _make_completion(
    *,
    db: Any,
    settings: Any,
    mod_engine: Any,
    ctx: Dict[str, Any],
    protocol: str,
    user: Mapping[str, Any],
    token: Mapping[str, Any],
    channel: Optional[Mapping[str, Any]],
    model: str,
    upstream_model: str,
    endpoint: str,
    stream: bool,
    request_id: str,
    start_mono: float,
    other: Optional[Mapping[str, Any]] = None,
    reservation: Optional[Dict[str, Any]] = None,
    secrets: Optional[Sequence[str]] = None,
) -> _Completion:
    """Single construction point for ``_Completion`` (billing/log finalisation).

    The four relay finish paths (non-stream, non-retryable 4xx, streaming,
    all-channels-failed) differ only in channel/model/other metadata; keeping
    the user/token identity and defaults here prevents those fields from
    drifting apart when a new one is added.
    """
    return _Completion(
        db=db,
        settings=settings,
        mod_engine=mod_engine,
        ctx=ctx,
        protocol=protocol,
        user_id=int(user["id"]),
        token_id=int(token["id"]) if token.get("id") is not None else None,
        channel=channel,
        model_name=model,
        upstream_model=upstream_model,
        endpoint=endpoint,
        stream=bool(stream),
        request_id=request_id,
        start_mono=start_mono,
        other=other,
        reservation=reservation,
        secrets=secrets,
    )


# ---------------------------------------------------------------------------
# Streaming session + response
# ---------------------------------------------------------------------------

class _StreamSession:
    """State shared between the SSE generator, the completion and the response."""

    def __init__(
        self,
        completion: _Completion,
        *,
        protocol: str,
        upstream_response: Any,
        upstream_status: int,
        start_mono: float,
        request_body: Optional[Mapping[str, Any]] = None,
        secrets: Optional[Sequence[str]] = None,
    ) -> None:
        self.completion = completion
        self.protocol = protocol
        self.upstream_response = upstream_response
        self.upstream_status = int(upstream_status)
        self.start_mono = start_mono
        self.request_body = dict(request_body) if isinstance(request_body, Mapping) else {}
        self.secrets = list(secrets or [])
        self.completion_parts: List[str] = []
        self.acc = usage.UsageAccumulator(protocol)
        self.first_token_ms: Optional[int] = None
        self.saw_terminal = False
        self.saw_error = False
        self.error_code = ""
        self.error_message = ""
        self.disconnected = False
        self.stream_failed = ""
        self.bytes_received = 0
        self._closed = False
        self._finalized = False

    # -- event processing ----------------------------------------------------

    def _mark_first_token(self) -> None:
        if self.first_token_ms is None:
            self.first_token_ms = max(0, int(round((time.monotonic() - self.start_mono) * 1000)))

    def handle_event(self, event_name: Optional[str], data_text: Optional[str]) -> None:
        text = (data_text or "").strip()
        if text == "[DONE]":
            self.saw_terminal = True
            return
        if not text:
            return
        try:
            data = json.loads(text)
        except (ValueError, TypeError):
            return
        if not isinstance(data, Mapping):
            return
        name = str(event_name or "").strip()
        dtype = data.get("type") if isinstance(data.get("type"), str) else ""
        is_ping = name == "ping" or dtype == "ping"
        if not is_ping:
            self._mark_first_token()

        err = data.get("error")
        base_resp = data.get("base_resp")
        base_resp_code = 0
        if isinstance(base_resp, Mapping):
            try:
                base_resp_code = int(base_resp.get("status_code") or 0)
            except (TypeError, ValueError, OverflowError):
                base_resp_code = 0
        is_error = (
            name == "error"
            or dtype == "error"
            or isinstance(err, Mapping)
            or (isinstance(err, str) and bool(err.strip()))
            or base_resp_code != 0
        )
        if is_error:
            etype = ""
            emsg = ""
            if isinstance(err, Mapping):
                etype = str(err.get("type") or err.get("code") or "")
                emsg = str(err.get("message") or err.get("msg") or "")
            elif isinstance(err, str):
                etype = str(data.get("code") or data.get("type") or "")
                emsg = err
            if not etype:
                raw_type = data.get("type")
                etype = str(raw_type) if raw_type and raw_type != "error" else ""
            if not emsg:
                emsg = str(data.get("message") or "")
            if base_resp_code != 0 and isinstance(base_resp, Mapping):
                if not etype:
                    etype = "base_resp_%d" % base_resp_code
                if not emsg:
                    emsg = str(base_resp.get("status_msg") or "")
            self.saw_error = True
            self.error_code = _redact_text(etype or "upstream_error", self.secrets, 100)
            self.error_message = _redact_text(emsg or "上游流式响应返回错误", self.secrets, 1000)

        # Collect streamed text/thinking/tool arguments for the no-usage estimate fallback.
        try:
            if self.protocol == "anthropic":
                if name == "content_block_delta" or dtype == "content_block_delta":
                    delta = data.get("delta")
                    if isinstance(delta, Mapping):
                        stype = delta.get("type")
                        if stype == "text_delta":
                            self.completion_parts.append(str(delta.get("text") or ""))
                        elif stype == "thinking_delta":
                            self.completion_parts.append(str(delta.get("thinking") or ""))
                        elif stype == "input_json_delta":
                            self.completion_parts.append(str(delta.get("partial_json") or ""))
            else:
                for choice in data.get("choices") or []:
                    if not isinstance(choice, Mapping):
                        continue
                    delta = choice.get("delta")
                    if not isinstance(delta, Mapping):
                        continue
                    if delta.get("content"):
                        self.completion_parts.append(str(delta.get("content")))
                    if delta.get("reasoning_content"):
                        self.completion_parts.append(str(delta.get("reasoning_content")))
                    for tool_call in delta.get("tool_calls") or []:
                        if isinstance(tool_call, Mapping):
                            fn = tool_call.get("function") if isinstance(tool_call.get("function"), Mapping) else {}
                            if fn.get("arguments"):
                                self.completion_parts.append(str(fn.get("arguments")))
        except Exception:
            logger.exception("failed to collect stream completion text for estimate")

        if self.protocol == "anthropic":
            if name == "message_stop" or dtype == "message_stop":
                self.saw_terminal = True
            elif name == "message_delta" or dtype == "message_delta":
                delta = data.get("delta")
                if isinstance(delta, Mapping) and delta.get("stop_reason") is not None:
                    self.saw_terminal = True
            elif dtype == "message" and data.get("stop_reason") is not None:
                self.saw_terminal = True
        else:
            choices = data.get("choices")
            if isinstance(choices, list):
                for choice in choices:
                    if isinstance(choice, Mapping) and choice.get("finish_reason") is not None:
                        self.saw_terminal = True
                        break

        try:
            self.acc.feed(name or None, data)
        except Exception:
            logger.exception("usage accumulator failed on stream event %r", name)

    # -- lifecycle -----------------------------------------------------------

    async def close_upstream(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self.upstream_response.aclose()
        except BaseException:
            pass

    async def finalize(self) -> Optional[Dict[str, Any]]:
        if self._finalized:
            return self.completion.result
        self._finalized = True
        accumulated = self.acc.snapshot()
        channel_failure: Optional[str] = None
        channel_success = False
        if self.stream_failed:
            status = 0
            error_code = "upstream_stream_error"
            error_message = self.stream_failed or "上游流式连接中断"
            channel_failure = error_message
        elif self.saw_error:
            status = 0
            error_code = self.error_code or "upstream_error"
            error_message = self.error_message or "上游流式响应返回错误"
            channel_failure = error_message
        elif self.disconnected:
            status = 0
            error_code = "client_disconnected"
            error_message = "客户端在流式响应过程中断开连接"
        elif not self.saw_terminal:
            status = 0
            error_code = "stream_incomplete"
            error_message = "上游流式响应提前结束（未收到结束事件）"
            channel_failure = error_message
        else:
            status = 1
            error_code = ""
            error_message = ""
            channel_success = True
        estimated_usage = _estimated_usage(self.request_body, "".join(self.completion_parts))
        try:
            return await self.completion.run(
                accumulated_usage=accumulated,
                status=status,
                error_code=error_code,
                error_message=error_message,
                first_token_ms=self.first_token_ms,
                upstream_status=self.upstream_status,
                channel_success=channel_success,
                channel_failure=channel_failure,
                estimated_usage=estimated_usage,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("stream finalize failed")
            return self.completion.result


async def _stream_generator(session: _StreamSession):
    """Yield upstream SSE bytes unchanged while incrementally parsing usage."""
    response = session.upstream_response
    buffer = usage.SSEBuffer()
    try:
        async for chunk in response.aiter_bytes():
            if not chunk:
                continue
            session.bytes_received += len(chunk)
            try:
                events = buffer.feed(chunk)
            except Exception:
                logger.exception("SSE framing failed")
                events = []
            for event_name, data_text in events:
                try:
                    session.handle_event(event_name, data_text)
                except Exception:
                    logger.exception("SSE event handling failed")
            yield chunk
        try:
            for event_name, data_text in buffer.flush():
                try:
                    session.handle_event(event_name, data_text)
                except Exception:
                    logger.exception("SSE flush handling failed")
        except Exception:
            logger.exception("SSE flush failed")
    except (asyncio.CancelledError, GeneratorExit):
        session.disconnected = True
        raise
    except Exception as exc:
        session.stream_failed = _format_exc(exc, session.secrets) or "上游流式连接中断"
    finally:
        try:
            await session.close_upstream()
        except BaseException:
            pass
        try:
            await session.finalize()
        except asyncio.CancelledError:
            # Cancellation arrived during cleanup; RelayStreamingResponse
            # retries finalize() in its own finally block.
            pass
        except Exception:
            logger.exception("stream generator finalize failed")


class RelayStreamingResponse(StreamingResponse):
    """``StreamingResponse`` that reliably finalizes usage on client disconnect.

    Stock Starlette implementations rely on cancellation semantics that differ
    between versions: a client disconnect may cancel the stream task while the
    async generator is suspended at ``yield`` (so its ``finally`` is not run
    promptly) or may only deliver ``http.disconnect`` on ``receive``.  This
    subclass races every upstream chunk against ``receive()``, cancels the
    generator and drives ``session.finalize()`` from an uncancelled ``finally``
    block, so partial usage is always recorded (status 0,
    ``error_code='client_disconnected'``).
    """

    def __init__(
        self,
        content: Any,
        *,
        status_code: int = 200,
        headers: Optional[Mapping[str, str]] = None,
        media_type: Optional[str] = None,
        session: Optional[_StreamSession] = None,
    ) -> None:
        super().__init__(content, status_code=status_code, headers=headers, media_type=media_type)
        self.session = session

    async def _watch_disconnect(self, receive: Any) -> None:
        while True:
            message = await receive()
            if not isinstance(message, Mapping):
                continue
            if message.get("type") == "http.disconnect":
                return
            # Ignore any leftover http.request chunks.

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") == "websocket":  # pragma: no cover - relay is HTTP only
            await super().__call__(scope, receive, send)
            return
        iterator = self.body_iterator
        disconnected = False
        cancelled = False
        recv_task = None
        next_task = None
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
            while True:
                next_task = asyncio.ensure_future(iterator.__anext__())
                recv_task = (
                    asyncio.ensure_future(self._watch_disconnect(receive))
                    if receive is not None
                    else None
                )
                waitables: List[Any] = [next_task]
                if recv_task is not None:
                    waitables.append(recv_task)
                done, _pending = await asyncio.wait(waitables, return_when=asyncio.FIRST_COMPLETED)
                if recv_task is not None and recv_task in done:
                    disconnected = True
                    try:
                        recv_task.result()
                    except BaseException:
                        pass
                    if not next_task.done():
                        next_task.cancel()
                        try:
                            await next_task
                        except BaseException:
                            pass
                    break
                if recv_task is not None and not recv_task.done():
                    recv_task.cancel()
                    try:
                        await recv_task
                    except BaseException:
                        pass
                try:
                    chunk = next_task.result()
                except StopAsyncIteration:
                    break
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    chunk = str(chunk).encode("utf-8")
                try:
                    await send(
                        {
                            "type": "http.response.body",
                            "body": bytes(chunk),
                            "more_body": True,
                        }
                    )
                except OSError:
                    disconnected = True
                    break
                except Exception as exc:
                    if _ClientDisconnect is not None and isinstance(exc, _ClientDisconnect):
                        disconnected = True
                        break
                    raise
            if not disconnected:
                try:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                except OSError:
                    disconnected = True
                except Exception as exc:
                    if _ClientDisconnect is not None and isinstance(exc, _ClientDisconnect):
                        disconnected = True
                    else:
                        raise
        except asyncio.CancelledError:
            cancelled = True
            disconnected = True
            raise
        finally:
            if recv_task is not None and not recv_task.done():
                recv_task.cancel()
                try:
                    await recv_task
                except BaseException:
                    pass
            if next_task is not None and not next_task.done():
                # An outer cancellation may arrive while the generator is being
                # pulled; cancel and drain that task before aclose().
                next_task.cancel()
                try:
                    await next_task
                except BaseException:
                    pass
            if self.session is not None and (disconnected or cancelled):
                self.session.disconnected = True
            if self.session is not None:
                # Covers the case where the generator never started (disconnect
                # before the first chunk): its finally block would not run.
                try:
                    await self.session.close_upstream()
                except BaseException:
                    pass
            # Closing the generator triggers its finally -> upstream close + finalize.
            try:
                aclose = getattr(iterator, "aclose", None)
                if aclose is not None:
                    await aclose()
            except asyncio.CancelledError:
                cancelled = True
            except BaseException:
                pass
            if self.session is not None:
                try:
                    await self.session.finalize()
                except asyncio.CancelledError:
                    pass
                except BaseException:
                    logger.exception("RelayStreamingResponse finalize failed")


# ---------------------------------------------------------------------------
# Upstream response helpers
# ---------------------------------------------------------------------------

def _is_retryable_status(status: int) -> bool:
    return status in RETRYABLE_STATUS_CODES or 500 <= status <= 599


def _counts_as_channel_failure(status: int) -> bool:
    return status in CHANNEL_FAILURE_STATUS_CODES or 500 <= status <= 599


async def _close_response(response: Any) -> None:
    try:
        await response.aclose()
    except BaseException:
        pass


def _is_event_stream(content_type: str) -> bool:
    text = (content_type or "").strip().lower()
    if not text:
        return True  # streaming was requested and the upstream did not say otherwise
    return "text/event-stream" in text


def _payload_error(protocol: str, payload: Any) -> Optional[Tuple[str, str]]:
    if not isinstance(payload, Mapping):
        return None
    err = payload.get("error")
    base_resp = payload.get("base_resp")
    base_resp_code = 0
    if isinstance(base_resp, Mapping):
        try:
            base_resp_code = int(base_resp.get("status_code") or 0)
        except (TypeError, ValueError, OverflowError):
            base_resp_code = 0
    if protocol == "anthropic":
        is_err = payload.get("type") == "error" or (
            err is not None
            and payload.get("type") != "message"
            and "content" not in payload
            and "choices" not in payload
        ) or base_resp_code != 0
    else:
        is_err = (err is not None and err is not False and err != "" and err != {}) or base_resp_code != 0
    if not is_err:
        return None
    message, code = _extract_error_from_mapping(payload)
    if base_resp_code != 0 and isinstance(base_resp, Mapping):
        # MiniMax legacy endpoints signal errors via HTTP 200 + base_resp.status_code != 0.
        code = "base_resp_%d" % base_resp_code
        if not message:
            message = str(base_resp.get("status_msg") or "") or (
                "上游返回错误（base_resp.status_code=%d）" % base_resp_code
            )
    return (message or "上游响应返回错误", code or "upstream_error")


def _safe_usage_from_body(protocol: str, raw: Any) -> Dict[str, int]:
    try:
        if isinstance(raw, (bytes, bytearray, memoryview)):
            text = bytes(raw).decode("utf-8", "replace")
        else:
            text = str(raw or "")
        payload = json.loads(text) if text.strip() else None
    except (ValueError, TypeError):
        payload = None
    if isinstance(payload, Mapping):
        return usage.normalize_usage(protocol, payload)
    return usage.empty_usage()


def _upstream_error_response(
    protocol: str,
    status: int,
    raw: Any,
    content_type: str,
    safe_headers: Optional[Mapping[str, str]],
    request_id: str,
    fallback_message: str = "",
    secrets: Optional[Sequence[str]] = None,
) -> Response:
    """Pass a **sanitized** native upstream error body through, or wrap it protocol-natively.

    Upstreams occasionally echo request headers / channel keys in 4xx/5xx bodies;
    every string is redacted and length-limited before reaching the client, and
    non-JSON/HTML bodies are wrapped into a bounded diagnostic message.
    """
    if isinstance(raw, (bytearray, memoryview)):
        raw_bytes = bytes(raw)
    elif isinstance(raw, bytes):
        raw_bytes = raw
    elif raw is None:
        raw_bytes = b""
    else:
        raw_bytes = str(raw).encode("utf-8", "replace")
    message, code = _extract_error_info(raw_bytes, secrets=secrets)
    message = message or _redact_text(fallback_message, secrets, 500) or ("上游服务返回错误（HTTP %d）" % status)
    headers: Dict[str, str] = {}
    for key, value in (safe_headers or {}).items():
        headers[str(key)] = _redact_text(value, secrets, 512)
    _ensure_request_id_header(headers, request_id)

    parsed: Any = None
    try:
        parsed = json.loads(raw_bytes.decode("utf-8", "replace")) if raw_bytes.strip() else None
    except (ValueError, TypeError):
        parsed = None
    native = False
    if isinstance(parsed, Mapping):
        if protocol == "anthropic":
            native = parsed.get("type") == "error" and isinstance(parsed.get("error"), Mapping)
        else:
            native = isinstance(parsed.get("error"), Mapping)
    if native and 400 <= status <= 599:
        sanitized = _redact_obj(parsed, secrets, 1000)
        try:
            body_text = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            body_text = ""
        if body_text and len(body_text.encode("utf-8")) <= 20000:
            if "content-type" not in headers:
                headers["content-type"] = content_type or "application/json"
            return Response(content=body_text.encode("utf-8"), status_code=int(status), headers=headers, media_type=None)
        # Too large even after redaction -> wrap a bounded message below.
        code = ""
    error_type: Optional[str] = None
    if status == 429:
        error_type = "rate_limit_error"
    elif status == 401:
        error_type = "authentication_error"
    elif status == 403:
        error_type = "permission_error"
    elif status == 404:
        error_type = "not_found_error"
    return _error_response(
        protocol,
        status,
        _redact_text(message, secrets, 500),
        _redact_text(code or ("upstream_http_%d" % status), secrets, 100),
        error_type=error_type,
        request_id=request_id,
    )


def _response_request_headers(protocol: str, stream: bool, request: Request) -> Dict[str, str]:
    """Anthropic protocol negotiation headers are forwarded; others are built."""
    if protocol != "anthropic":
        return {}
    out: Dict[str, str] = {}
    for name in ("anthropic-version", "anthropic-beta"):
        value = request.headers.get(name)
        if value and len(value) <= 1024 and "\r" not in value and "\n" not in value:
            out[name] = value.strip()
    return out


async def _finish_non_stream(
    *,
    db: Any,
    settings: Any,
    mod_engine: Any,
    ctx: Dict[str, Any],
    protocol: str,
    user: Mapping[str, Any],
    token: Mapping[str, Any],
    channel: Mapping[str, Any],
    model: str,
    upstream_model: str,
    endpoint: str,
    stream_flag: bool,
    raw: bytes,
    upstream_status: int,
    safe_headers: Mapping[str, str],
    content_type: str,
    request_id: str,
    start_mono: float,
    attempts_count: int,
    upstream_req_id: str,
    request_body: Optional[Mapping[str, Any]] = None,
    secrets: Optional[Sequence[str]] = None,
    reservation: Optional[Dict[str, Any]] = None,
) -> Response:
    raw_bytes = bytes(raw) if isinstance(raw, (bytes, bytearray, memoryview)) else b""
    raw_text = raw_bytes.decode("utf-8", "replace")
    parsed: Any = None
    try:
        parsed = json.loads(raw_text) if raw_text.strip() else None
    except (ValueError, TypeError, UnicodeDecodeError):
        parsed = None
    elapsed_ms = max(0, int(round((time.monotonic() - start_mono) * 1000)))
    other = {
        "attempts": max(1, attempts_count),
        "retries": max(0, attempts_count - 1),
        "upstream_request_id": upstream_req_id,
        "upstream_status": upstream_status,
    }
    concurrency_meta = (ctx or {}).get("_concurrency_meta") if isinstance(ctx, Mapping) else None
    if isinstance(concurrency_meta, Mapping):
        other.update(concurrency_meta)
    headers: Dict[str, str] = {}
    for key, value in (safe_headers or {}).items():
        headers[str(key)] = _redact_text(value, secrets, 512)
    if "content-type" not in headers:
        headers["content-type"] = content_type or "application/json"
    _ensure_request_id_header(headers, request_id)

    def _new_completion() -> _Completion:
        return _make_completion(
            db=db,
            settings=settings,
            mod_engine=mod_engine,
            ctx=ctx,
            protocol=protocol,
            user=user,
            token=token,
            channel=channel,
            model=model,
            upstream_model=upstream_model,
            endpoint=endpoint,
            stream=stream_flag,
            request_id=request_id,
            start_mono=start_mono,
            other=other,
            reservation=reservation,
            secrets=secrets,
        )

    # --- 2xx with empty / non-JSON / non-object body: upstream failure, no charge
    if not isinstance(parsed, Mapping):
        error_message = ("上游返回了无法解析的响应（HTTP %d）" % upstream_status) if raw_text.strip() else (
            "上游返回了空响应（HTTP %d）" % upstream_status
        )
        completion = _new_completion()
        await completion.run(
            accumulated_usage=usage.empty_usage(),
            status=0,
            error_code="upstream_invalid_json",
            error_message=error_message,
            first_token_ms=None,
            upstream_status=upstream_status,
            channel_success=False,
            channel_failure=error_message,
            estimated_usage=None,
        )
        return _error_response(
            protocol, 502, "上游返回了无法解析的响应，请稍后重试", "upstream_invalid_json",
            request_id=request_id,
        )

    # --- 2xx with an error payload (e.g. Anthropic type=error / legacy base_resp != 0):
    #     failure, usage in the error body is NEVER billed; response stays a sanitized
    #     2xx body (same status/shape) so legacy clients still see their error format.
    body_error = _payload_error(protocol, parsed)
    if body_error is not None:
        message, ecode = body_error
        message = _redact_text(message or "上游响应返回错误", secrets, 500)
        ecode = _redact_text(ecode or "upstream_error", secrets, 100)
        completion = _new_completion()
        await completion.run(
            accumulated_usage=usage.empty_usage(),
            status=0,
            error_code=ecode,
            error_message=message,
            first_token_ms=None,
            upstream_status=upstream_status,
            channel_success=False,
            channel_failure=message,
            estimated_usage=None,
        )
        sanitized = _redact_obj(parsed, secrets, 1000)
        try:
            body_text = json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            body_text = json.dumps({"error": {"message": message}}, ensure_ascii=False)
        return Response(content=body_text.encode("utf-8"), status_code=int(upstream_status), headers=headers, media_type=None)

    # --- success: actual upstream usage, or a local estimate when usage is absent
    usage_dict = usage.normalize_usage(protocol, parsed)
    completion_text = _completion_text_from_payload(protocol, parsed)
    estimate_body = request_body if isinstance(request_body, Mapping) else ctx.get("body")
    estimated = _estimated_usage(estimate_body, completion_text)
    completion = _new_completion()
    await completion.run(
        accumulated_usage=usage_dict,
        status=1,
        error_code="",
        error_message="",
        first_token_ms=elapsed_ms,
        upstream_status=upstream_status,
        channel_success=True,
        channel_failure=None,
        estimated_usage=estimated,
    )
    return Response(content=raw_bytes, status_code=int(upstream_status), headers=headers, media_type=None)


# ---------------------------------------------------------------------------
# /v1/models
# ---------------------------------------------------------------------------

async def _handle_models(request: Request, factory_settings: Any) -> Response:
    state = request.app.state
    app_settings = getattr(state, "settings", None) or factory_settings
    db = getattr(state, "db", None)
    try:
        request_id = str(getattr(request.state, "myapi_request_id", "") or "")
    except Exception:
        request_id = ""
    if not request_id:
        request_id = "req_" + uuid.uuid4().hex[:24]
    if db is None:
        return _error_response("openai", 500, "服务尚未初始化，请稍后重试", "internal_error", request_id=request_id)
    raw_key = auth.extract_api_key(request.headers)
    auth_info = None
    if raw_key:
        try:
            auth_info = auth.authenticate_api_key(db, raw_key)
        except Exception:
            logger.exception("authenticate_api_key failed for /v1/models")
            auth_info = None
    if not auth_info:
        return _error_response(
            "openai", 401, "无效的 API Key", "invalid_api_key",
            error_type="authentication_error", request_id=request_id,
        )
    user = auth_info["user"]
    token = auth_info["token"]
    now = int(now_ts())
    # Same account/token/expiry rules as the relay preflight (auth.py is the
    # single source of truth; do not re-implement them here).
    access_error = auth.check_token_access(user, token, now=now)
    if access_error:
        return _error_response(
            "openai",
            int(access_error.get("status") or 403),
            str(access_error.get("message") or "请求被拒绝"),
            access_error.get("code"),
            request_id=request_id,
        )
    client_ip = auth.get_client_ip(request, trust_proxy=bool(getattr(app_settings, "trust_proxy", False)))
    try:
        ip_ok = auth.check_ip_allowed(client_ip, token.get("allow_ips"))
    except Exception:
        # Fail closed: same behaviour as the relay preflight (which turns an
        # exception while checking allow_ips into a 500 and never reaches the
        # upstream).  Returning the model list here would silently bypass the
        # IP allowlist whenever the check itself errors.
        logger.exception("check_ip_allowed failed for /v1/models")
        return _error_response(
            "openai", 500, "服务器内部错误，请稍后重试", "internal_error",
            request_id=request_id,
        )
    if not ip_ok:
        return _error_response(
            "openai", 403,
            "来源 IP %s 不在当前 API Key 的允许列表中" % (client_ip or "unknown"),
            "ip_not_allowed", request_id=request_id,
        )
    rows = db.query(
        "SELECT model_name, display_name, description, created_at FROM models "
        "WHERE enabled=1 AND visible=1 ORDER BY id ASC"
    )
    # Per-token model limits: enabled + limited (non-empty, non-"*") lists only
    # expose the models allowed by this API key, in catalogue id order.
    # auth.allowed_model_names() is shared with the relay preflight.
    allowed_models = auth.allowed_model_names(token)
    data = []
    for row in rows:
        if allowed_models is not None and str(row.get("model_name") or "") not in allowed_models:
            continue
        data.append(
            {
                "id": str(row.get("model_name") or ""),
                "object": "model",
                "created": int(row.get("created_at") or 0),
                "owned_by": "myapi",
                "display_name": str(row.get("display_name") or ""),
                "description": str(row.get("description") or ""),
            }
        )
    headers = {"x-request-id": request_id}
    return JSONResponse(status_code=200, content={"object": "list", "data": data}, headers=headers)


# ---------------------------------------------------------------------------
# Main relay handler
# ---------------------------------------------------------------------------

async def _handle_relay(request: Request, protocol: str, factory_settings: Any) -> Response:
    state = request.app.state
    app_settings = getattr(state, "settings", None) or factory_settings
    db = getattr(state, "db", None)
    request_id = "req_" + uuid.uuid4().hex[:24]
    start_mono = time.monotonic()
    endpoint = ANTHROPIC_PATH if protocol == "anthropic" else OPENAI_PATH

    if db is None:
        return _error_response(protocol, 500, "服务尚未初始化，请稍后重试", "internal_error", request_id=request_id)

    # 1. API key -------------------------------------------------------------
    # The concurrency middleware authenticates first (read-only lookup) and
    # caches the identity in request.state, so normal relay traffic does not
    # query token+user twice.  Requests that bypassed the middleware (e.g. a
    # bare ASGI harness) fall back to the original lookup.
    auth_info = None
    try:
        cached_auth = getattr(request.state, "myapi_auth", None)
    except Exception:
        cached_auth = None
    if (
        isinstance(cached_auth, dict)
        and isinstance(cached_auth.get("user"), dict)
        and isinstance(cached_auth.get("token"), dict)
    ):
        auth_info = cached_auth
    else:
        raw_key = auth.extract_api_key(request.headers)
        if raw_key:
            try:
                auth_info = auth.authenticate_api_key(db, raw_key)
            except Exception:
                logger.exception("authenticate_api_key failed")
                auth_info = None
    if not auth_info:
        return _error_response(
            protocol, 401, "无效的 API Key", "invalid_api_key",
            error_type="authentication_error", request_id=request_id,
        )
    user = auth_info["user"]
    token = auth_info["token"]

    # 2. body size + JSON ----------------------------------------------------
    max_bytes = _max_body_bytes(app_settings)
    try:
        raw_body = await _read_request_body(request, max_bytes)
    except _BodyTooLarge:
        limit_mb = max(1, int(math.ceil(max_bytes / float(1024 * 1024))))
        return _error_response(
            protocol, 413, "请求体过大（最大 %d MB）" % limit_mb, "request_too_large",
            error_type=("request_too_large" if protocol == "anthropic" else None),
            request_id=request_id,
        )
    except _ClientGone:
        return _error_response(protocol, 400, "客户端已断开连接", "client_disconnected", request_id=request_id)
    if not raw_body or not raw_body.strip():
        return _error_response(protocol, 400, "请求体不能为空", "invalid_request", request_id=request_id)
    try:
        body = json.loads(raw_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return _error_response(protocol, 400, "请求体不是有效的 JSON", "invalid_json", request_id=request_id)
    if not isinstance(body, dict):
        return _error_response(protocol, 400, "请求体必须是 JSON 对象", "invalid_request", request_id=request_id)
    raw_model = body.get("model")
    if not isinstance(raw_model, str) or not raw_model.strip():
        return _error_response(protocol, 400, "请求缺少 model 字段", "invalid_model", request_id=request_id)
    model = raw_model.strip()
    if model != raw_model:
        body = dict(body)
        body["model"] = model

    # 3. validate token / user / model limits / IP ---------------------------
    now = int(now_ts())
    client_ip = auth.get_client_ip(request, trust_proxy=bool(getattr(app_settings, "trust_proxy", False)))
    try:
        validation_error = auth.validate_api_request(db, auth_info, model, client_ip, now=now)
    except Exception:
        logger.exception("validate_api_request failed")
        return _error_response(protocol, 500, "服务器内部错误，请稍后重试", "internal_error", request_id=request_id)
    if validation_error:
        try:
            status = int(validation_error.get("status") or 403)
        except (TypeError, ValueError, OverflowError):
            status = 403
        return _error_response(
            protocol,
            status,
            str(validation_error.get("message") or "请求被拒绝"),
            validation_error.get("code"),
            request_id=request_id,
        )

    # 3b. model catalogue: an explicitly disabled model is never callable. Models
    # without a catalogue row keep legacy pass-through behaviour (e.g. "*" channels).
    try:
        model_enabled = auth.model_is_enabled(db, model)
    except Exception:
        logger.exception("model catalogue lookup failed")
        return _error_response(protocol, 500, "服务器内部错误，请稍后重试", "internal_error", request_id=request_id)
    if model_enabled is False:
        return _error_response(
            protocol, 403,
            "模型「%s」已停用，请联系管理员启用或选择其他模型" % model,
            "model_disabled",
            request_id=request_id,
        )

    # 3c. per-token monthly cap (migrated legacy gateway custom budgets, e.g. 48/49).
    # Enforced from immutable quota logs from the local month start; naturally
    # resets at the month boundary without a scheduled job.  Only configured
    # tokens are queried; all other tokens are unaffected.
    try:
        monthly_budget_state = token_budgets.check_token_monthly_budget(
            db, int(token["id"]), now=now,
            tz_offset=_timezone_offset(db, app_settings),
        )
    except Exception:
        logger.exception("token monthly budget check failed")
        return _error_response(
            protocol, 500, "服务器内部错误，请稍后重试", "internal_error",
            request_id=request_id,
        )
    if monthly_budget_state is not None:
        return _token_monthly_budget_error_response(protocol, request_id)

    # 4. subscription budget / eligibility -----------------------------------
    try:
        budget = auth.get_budget_state(db, int(user["id"]), now=now)
    except Exception:
        logger.exception("get_budget_state failed")
        return _error_response(protocol, 500, "服务器内部错误，请稍后重试", "internal_error", request_id=request_id)
    is_admin = int(user.get("role") or 0) >= 100
    # v1.4.5: flexible member/global budget rules take precedence whenever any
    # applicable rule exists.  With no rules at all the legacy subscription gate
    # below still applies (old databases / rollback compatibility).
    try:
        flexible_budget = budgets.evaluate_request_budget(
            db,
            int(user["id"]),
            is_admin=is_admin,
            now=now,
            tz_offset=_timezone_offset(db, app_settings),
        )
    except Exception:
        logger.exception("flexible budget check failed")
        return _error_response(protocol, 500, "服务器内部错误，请稍后重试", "internal_error", request_id=request_id)
    if flexible_budget.get("active"):
        if not flexible_budget.get("allowed"):
            rule_code = str(flexible_budget.get("code") or budgets.ERROR_MEMBER_EXHAUSTED)
            return _budget_rule_error_response(
                protocol,
                request_id,
                rule_code,
                budgets.exhausted_message(rule_code, flexible_budget.get("rule")),
            )
        # v1.4.5 P1 fix: a non-admin member with NO member rules keeps the
        # legacy subscription budget as an extra constraint even when a global
        # total rule exists (e.g. legacy week/never subscriptions, or a member
        # whose default daily budget has not been mapped to a member rule yet).
        # Members with member rules are governed by those rules + global only.
        if (
            not is_admin
            and not flexible_budget.get("has_member_rules")
            and bool(budget.get("has_subscription"))
            and int(budget.get("limit") or 0) > 0
            and int(budget.get("remaining") or 0) <= 0
        ):
            return _budget_error_response(protocol, request_id)
    else:
        has_subscription = bool(budget.get("has_subscription"))
        budget_limit = int(budget.get("limit") or 0)
        if not is_admin:
            # Legacy policy: non-admin employees must have an active
            # subscription with a positive budget. Missing/disabled/expired
            # subscriptions and limit<=0 are rejected before mods/upstream;
            # admins are exempt (self-use/ops).
            if not has_subscription:
                return _budget_unavailable_response(protocol, request_id, "no_active_subscription")
            if budget_limit <= 0:
                return _budget_unavailable_response(protocol, request_id, "budget_unavailable")
        if has_subscription and budget_limit > 0 and int(budget.get("remaining") or 0) <= 0:
            return _budget_error_response(protocol, request_id)

    # 5. request context + mods prepare_request ------------------------------
    tz_offset = _timezone_offset(db, app_settings)
    stream = bool(body.get("stream"))
    pre_mod_model = model
    ctx = _build_ctx(
        db=db,
        user=user,
        token=token,
        body=body,
        model=model,
        stream=stream,
        budget=budget,
        path=endpoint,
        now=now,
        tz_offset=tz_offset,
    )
    mod_engine = getattr(state, "mod_engine", None)
    ctx = await _prepare_request(mod_engine, ctx)
    if not isinstance(ctx, dict):
        ctx = _build_ctx(
            db=db, user=user, token=token, body=body, model=model, stream=stream,
            budget=budget, path=endpoint, now=now, tz_offset=tz_offset,
        )
    # Per-request observability: how long admission control made this call wait.
    try:
        concurrency_wait_ms = int(getattr(request.state, "concurrency_wait_ms", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        concurrency_wait_ms = 0
    ctx["_concurrency_meta"] = {
        "concurrency_wait_ms": max(0, concurrency_wait_ms),
        "concurrency_queued": concurrency_wait_ms > 0,
    }
    reject = _normalize_reject(ctx.get("reject"))
    if reject is not None:
        return _error_response(
            protocol,
            reject["status"],
            reject["message"],
            reject["code"],
            error_type=reject["error_type"],
            request_id=request_id,
        )
    body, model, stream = _apply_mod_body(ctx, body, model)
    if not isinstance(model, str) or not model.strip():
        return _error_response(protocol, 400, "请求缺少 model 字段", "invalid_model", request_id=request_id)
    model = model.strip()
    if not isinstance(body.get("model"), str) or body.get("model") != model:
        body = dict(body)
        body["model"] = model
    # A Mods hook may rewrite the effective model (body.model / request.model /
    # ctx.model). Re-validate the final model against the token's model limits
    # and the model catalogue enabled flag before routing/upstream; otherwise a
    # mod could bypass token restrictions or call an explicitly disabled model.
    if model != pre_mod_model:
        if not auth.model_allowed(token, model):
            return _error_response(
                protocol, 403,
                "当前 API Key 无权使用模型 %s" % model,
                "model_not_allowed",
                request_id=request_id,
            )
        try:
            final_model_enabled = auth.model_is_enabled(db, model)
        except Exception:
            logger.exception("model catalogue lookup after mods failed")
            return _error_response(protocol, 500, "服务器内部错误，请稍后重试", "internal_error", request_id=request_id)
        if final_model_enabled is False:
            return _error_response(
                protocol, 403,
                "模型「%s」已停用，请联系管理员启用或选择其他模型" % model,
                "model_disabled",
                request_id=request_id,
            )
    request_info = ctx.get("request")
    if not isinstance(request_info, dict):
        request_info = {}
        ctx["request"] = request_info
    request_info["path"] = endpoint
    request_info["method"] = "POST"
    request_info["model"] = model
    request_info["stream"] = bool(stream)
    ctx["body"] = body
    ctx["upstream_headers"] = _ctx_upstream_headers(ctx)
    if not isinstance(ctx.get("route"), dict):
        ctx["route"] = {"force_channel": None, "priority_replace": {}}

    # 6. candidate selection + mods filter_channels --------------------------
    try:
        candidates = channels.select_candidates(db, app_settings, model, endpoint, ctx)
    except Exception:
        logger.exception("channels.select_candidates failed")
        candidates = []
    candidates = await _filter_candidates(mod_engine, ctx, candidates)
    if not candidates:
        return _error_response(
            protocol, 503,
            "当前模型暂无可用渠道，请稍后重试或联系管理员",
            "no_available_channel",
            request_id=request_id,
        )

    http_client = getattr(state, "http_client", None)
    if http_client is None:
        return _error_response(protocol, 500, "服务尚未初始化（缺少上游客户端）", "internal_error", request_id=request_id)

    # 6b. atomic per-user budget reservation (before any upstream I/O) ---------
    # The read-only pre-check above is only a fast path; concurrent requests are
    # serialized through the in-process hold so total admitted actual quota cannot
    # exceed the remaining budget (except a single request when remaining < bound).
    secrets = _collect_secrets(candidates)
    try:
        reservation_bound = _reservation_bound(
            db, app_settings, protocol,
            [str(c.get("provider") or "") for c in candidates],
            body, model, int(now), ctx.get("usage_multiplier", 1.0),
        )
        reservation = _budget_reservations.acquire(
            db, int(user["id"]), request_id, reservation_bound,
            _reservation_ttl(app_settings), now_ts_value=int(now),
            require_subscription=not is_admin,
            is_admin=is_admin, tz_offset=tz_offset,
        )
    except Exception:
        logger.exception("budget reservation failed; refusing request conservatively")
        return _error_response(protocol, 500, "服务器内部错误，请稍后重试", "internal_error", request_id=request_id)
    if not reservation.get("allowed"):
        reserve_error = reservation.get("error")
        if reserve_error == "budget_read_failed":
            return _error_response(protocol, 500, "服务器内部错误，请稍后重试", "internal_error", request_id=request_id)
        if reserve_error in (budgets.ERROR_MEMBER_EXHAUSTED, budgets.ERROR_GLOBAL_EXHAUSTED):
            return _budget_rule_error_response(
                protocol,
                request_id,
                reserve_error,
                budgets.exhausted_message(reserve_error, reservation.get("rule")),
            )
        if reserve_error in ("no_active_subscription", "budget_unavailable"):
            return _budget_unavailable_response(protocol, request_id, reserve_error)
        return _budget_error_response(protocol, request_id)
    reservation["user_id"] = int(user["id"])
    reservation["request_id"] = request_id
    reservation["db"] = db
    reservation["handed_off"] = False
    reservation["_released"] = False
    try:
        _current_task = asyncio.current_task()
        if _current_task is not None:
            # If the handler is cancelled/raises before a completion takes ownership,
            # release the hold as soon as this task finishes.
            _current_task.add_done_callback(
                lambda _t, _r=reservation: _release_untaken_reservation(_r)
            )
    except RuntimeError:
        pass
    # v1.4.5: renew the hold while a long request is still running so it cannot
    # expire mid-flight and let a concurrent request over-admit against the same
    # member/global budget (audit P2-4).  Cancelled in _release_reservation.
    try:
        _start_reservation_renewal(db, reservation, _reservation_ttl(app_settings))
    except Exception:
        logger.debug("failed to start reservation renewal heartbeat", exc_info=True)

    # 7. attempt candidates in order -----------------------------------------
    max_attempts = _max_attempts(app_settings, db, len(candidates))
    remaining: List[Dict[str, Any]] = list(candidates)
    tried_ids = set()
    attempts: List[Dict[str, Any]] = []
    last_failure: Optional[Dict[str, Any]] = None
    retry_with_ref = channels.get_retry_with(ctx)
    retry_with_promoted = False
    timeout = _upstream_timeout(app_settings)
    client_extra = _client_anthropic_headers(request, protocol)
    mod_headers = _ctx_upstream_headers(ctx)

    def _record_failure(channel: Mapping[str, Any], error_text: str) -> None:
        try:
            channels.record_channel_failure(
                db, app_settings, channel, _redact_text(error_text, secrets, 500), now=now
            )
        except Exception:
            logger.exception("record_channel_failure failed for channel %s", channel.get("id"))

    def _promote_after_failure() -> None:
        nonlocal remaining, retry_with_promoted
        if retry_with_ref is None or retry_with_promoted:
            return
        retry_with_promoted = True
        try:
            remaining = channels.promote_retry_with(remaining, retry_with_ref, tried_ids)
        except Exception:
            logger.exception("promote_retry_with failed")

    while remaining and len(attempts) < max_attempts:
        channel = remaining.pop(0)
        try:
            cid = int(channel.get("id"))
        except (TypeError, ValueError, OverflowError):
            cid = -1
        tried_ids.add(cid)
        channel_name = str(channel.get("name") or "")
        upstream_model = model
        prepared: Optional[Dict[str, Any]] = None
        try:
            upstream_model = channels.resolve_upstream_model(channel, model)
            provider = get_provider(str(channel.get("provider") or ""))
            url = provider.url_for(protocol, str(channel.get("base_url") or ""))
            headers = provider.build_headers(
                str(channel.get("key") or ""),
                is_anthropic=(protocol == "anthropic"),
                endpoint=protocol,
                extra=client_extra,
            )
            if mod_headers:
                headers = merge_header_sets(headers, mod_headers)
            if not any(str(key).lower() == "accept" for key in headers):
                headers["Accept"] = "text/event-stream" if stream else "application/json"
            request_body = provider.transform_request(
                body, endpoint=protocol, upstream_model=upstream_model, channel=channel
            )
            body_bytes = json.dumps(request_body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            prepared = {
                "provider": provider,
                "url": url,
                "headers": headers,
                "body_bytes": body_bytes,
            }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_text = _format_exc(exc, secrets) or "渠道配置错误"
            attempts.append({"channel_id": cid, "channel_name": channel_name, "status": None, "error": err_text})
            _record_failure(channel, err_text)
            last_failure = {
                "kind": "config",
                "channel": channel,
                "upstream_model": upstream_model,
                "status": None,
                "error": err_text,
            }
            _promote_after_failure()
            continue

        # --- send upstream request
        try:
            upstream_request = http_client.build_request(
                "POST",
                prepared["url"],
                headers=prepared["headers"],
                content=prepared["body_bytes"],
                timeout=timeout,
            )
            response = await http_client.send(upstream_request, stream=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            err_text = _format_exc(exc, secrets) or "上游连接失败"
            attempts.append({"channel_id": cid, "channel_name": channel_name, "status": None, "error": err_text})
            _record_failure(channel, err_text)
            last_failure = {
                "kind": "network",
                "channel": channel,
                "upstream_model": upstream_model,
                "status": None,
                "error": err_text,
            }
            _promote_after_failure()
            continue

        status_code = int(response.status_code)
        safe_headers = _safe_response_headers(response.headers, secrets)
        upstream_req_id = _redact_text(_upstream_request_id(response.headers), secrets, 128)

        # --- retryable HTTP status (408 / 429 / 5xx)
        if _is_retryable_status(status_code):
            try:
                err_body = await response.aread()
            except asyncio.CancelledError:
                await _close_response(response)
                raise
            except Exception:
                err_body = b""
            await _close_response(response)
            message, _ecode = _extract_error_info(err_body, secrets=secrets)
            err_text = _redact_text(
                "HTTP %d: %s" % (status_code, message or _status_text(status_code)), secrets, 500
            )
            attempts.append({"channel_id": cid, "channel_name": channel_name, "status": status_code, "error": err_text})
            _record_failure(channel, err_text)
            last_failure = {
                "kind": "status",
                "channel": channel,
                "upstream_model": upstream_model,
                "status": status_code,
                "error": err_text,
                "body": err_body,
                "content_type": str(response.headers.get("content-type") or ""),
                "safe_headers": safe_headers,
            }
            _promote_after_failure()
            continue

        # --- non-retryable non-2xx (4xx passthrough / wrapped, 3xx treated as failure)
        if not (200 <= status_code < 300):
            try:
                err_body = await response.aread()
            except asyncio.CancelledError:
                await _close_response(response)
                raise
            except Exception:
                err_body = b""
            content_type = str(response.headers.get("content-type") or "")
            await _close_response(response)
            message, ecode = _extract_error_info(err_body, secrets=secrets)
            message = _redact_text(
                message or ("上游服务返回错误（HTTP %d）" % status_code), secrets, 500
            )
            error_code = _redact_text(ecode or ("upstream_http_%d" % status_code), secrets, 100)
            if _counts_as_channel_failure(status_code):
                _record_failure(channel, "HTTP %d: %s" % (status_code, message))
            attempts.append(
                {
                    "channel_id": cid,
                    "channel_name": channel_name,
                    "status": status_code,
                    "error": "HTTP %d: %s" % (status_code, message),
                }
            )
            completion = _make_completion(
                db=db,
                settings=app_settings,
                mod_engine=mod_engine,
                ctx=ctx,
                protocol=protocol,
                user=user,
                token=token,
                channel=channel,
                model=model,
                upstream_model=upstream_model,
                endpoint=endpoint,
                stream=stream,
                request_id=request_id,
                start_mono=start_mono,
                other={
                    "attempts": len(attempts),
                    "retries": max(0, len(attempts) - 1),
                    "upstream_request_id": upstream_req_id,
                    "upstream_status": status_code,
                },
                reservation=reservation,
                secrets=secrets,
            )
            await completion.run(
                # Error bodies are NEVER billed (even if they contain a usage object).
                accumulated_usage=usage.empty_usage(),
                status=0,
                error_code=error_code,
                error_message=message,
                first_token_ms=None,
                upstream_status=status_code,
                channel_success=False,
                channel_failure=None,  # recorded above when it counts
            )
            response_status = status_code if 400 <= status_code < 600 else 502
            return _upstream_error_response(
                protocol,
                response_status,
                err_body,
                content_type,
                safe_headers,
                request_id,
                fallback_message=message,
                secrets=secrets,
            )

        # --- 2xx: non-streaming
        content_type = str(response.headers.get("content-type") or "")
        is_sse = _is_event_stream(content_type)
        if not stream or not is_sse:
            try:
                raw_response = await response.aread()
            except asyncio.CancelledError:
                await _close_response(response)
                raise
            except Exception as exc:
                await _close_response(response)
                err_text = _format_exc(exc, secrets) or "读取上游响应失败"
                attempts.append({"channel_id": cid, "channel_name": channel_name, "status": status_code, "error": err_text})
                _record_failure(channel, err_text)
                last_failure = {
                    "kind": "network",
                    "channel": channel,
                    "upstream_model": upstream_model,
                    "status": status_code,
                    "error": err_text,
                }
                _promote_after_failure()
                continue
            await _close_response(response)
            return await _finish_non_stream(
                db=db,
                settings=app_settings,
                mod_engine=mod_engine,
                ctx=ctx,
                protocol=protocol,
                user=user,
                token=token,
                channel=channel,
                model=model,
                upstream_model=upstream_model,
                endpoint=endpoint,
                stream_flag=stream,
                raw=raw_response,
                upstream_status=status_code,
                safe_headers=safe_headers,
                content_type=content_type,
                request_id=request_id,
                start_mono=start_mono,
                attempts_count=len(attempts) + 1,
                upstream_req_id=upstream_req_id,
                request_body=body,
                secrets=secrets,
                reservation=reservation,
            )

        # --- 2xx: streaming SSE
        other = {
            "attempts": len(attempts) + 1,
            "retries": len(attempts),
            "upstream_request_id": upstream_req_id,
            "upstream_status": status_code,
        }
        completion = _make_completion(
            db=db,
            settings=app_settings,
            mod_engine=mod_engine,
            ctx=ctx,
            protocol=protocol,
            user=user,
            token=token,
            channel=channel,
            model=model,
            upstream_model=upstream_model,
            endpoint=endpoint,
            stream=True,
            request_id=request_id,
            start_mono=start_mono,
            other=other,
            reservation=reservation,
            secrets=secrets,
        )
        session = _StreamSession(
            completion,
            protocol=protocol,
            upstream_response=response,
            upstream_status=status_code,
            start_mono=start_mono,
            request_body=body,
            secrets=secrets,
        )
        stream_headers = dict(safe_headers)
        if "content-type" not in stream_headers:
            stream_headers["content-type"] = "text/event-stream; charset=utf-8"
        _ensure_request_id_header(stream_headers, request_id)
        generator = _stream_generator(session)
        return RelayStreamingResponse(
            generator,
            status_code=status_code,
            headers=stream_headers,
            media_type=None,
            session=session,
        )

    # 8. every attempt failed: aggregated error + one failure log -------------
    if not attempts:
        return _error_response(
            protocol, 503, "当前模型暂无可用渠道，请稍后重试或联系管理员",
            "no_available_channel", request_id=request_id,
        )
    last = last_failure or {}
    last_channel = last.get("channel") or candidates[-1]
    last_upstream_model = str(last.get("upstream_model") or model)
    parts = []
    for item in attempts:
        label = item.get("channel_name") or ("#%s" % item.get("channel_id"))
        parts.append("%s: %s" % (label, item.get("error")))
    summary = _redact_text("所有渠道均不可用：" + "；".join(parts), secrets, 2000)
    client_message = summary[:800]
    all_429 = bool(attempts) and all(item.get("status") == 429 for item in attempts)
    response_status = 429 if all_429 else 502
    completion = _make_completion(
        db=db,
        settings=app_settings,
        mod_engine=mod_engine,
        ctx=ctx,
        protocol=protocol,
        user=user,
        token=token,
        channel=last_channel,
        model=model,
        upstream_model=last_upstream_model,
        endpoint=endpoint,
        stream=stream,
        request_id=request_id,
        start_mono=start_mono,
        other={
            "attempts": len(attempts),
            "retries": max(0, len(attempts) - 1),
            "upstream_status": last.get("status"),
            "upstream_request_id": "",
        },
        reservation=reservation,
        secrets=secrets,
    )
    await completion.run(
        accumulated_usage=usage.empty_usage(),
        status=0,
        error_code="all_channels_failed",
        error_message=summary[:2000],
        first_token_ms=None,
        upstream_status=last.get("status"),
        channel_success=False,
        channel_failure=None,  # each counted attempt was already recorded in the loop
    )
    return _error_response(
        protocol,
        response_status,
        client_message,
        "all_channels_failed",
        error_type=("rate_limit_error" if all_429 else None),
        request_id=request_id,
    )


# ---------------------------------------------------------------------------
# Router factory
# ---------------------------------------------------------------------------

def create_relay_router(settings: Any = None) -> APIRouter:
    """Create the relay ``APIRouter`` (mounted at the application root)."""
    router = APIRouter()

    @router.post("/v1/messages")
    async def relay_messages(request: Request) -> Response:
        try:
            return await _handle_relay(request, ENDPOINT_ANTHROPIC, settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("unhandled error on /v1/messages")
            return _error_response(
                ENDPOINT_ANTHROPIC, 500, "服务器内部错误，请稍后重试", "internal_error",
                request_id="req_" + uuid.uuid4().hex[:24],
            )

    @router.post("/v1/chat/completions")
    async def relay_chat_completions(request: Request) -> Response:
        try:
            return await _handle_relay(request, ENDPOINT_OPENAI, settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("unhandled error on /v1/chat/completions")
            return _error_response(
                ENDPOINT_OPENAI, 500, "服务器内部错误，请稍后重试", "internal_error",
                request_id="req_" + uuid.uuid4().hex[:24],
            )

    @router.get("/v1/models")
    async def relay_models(request: Request) -> Response:
        try:
            return await _handle_models(request, settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("unhandled error on /v1/models")
            return _error_response(
                ENDPOINT_OPENAI, 500, "服务器内部错误，请稍后重试", "internal_error",
                request_id="req_" + uuid.uuid4().hex[:24],
            )

    return router


__all__ = [
    "ANTHROPIC_PATH",
    "OPENAI_PATH",
    "RelayStreamingResponse",
    "create_relay_router",
]
