"""ModEngine — request hooks, scheduled runs and manual runs for MyAPI mods.

Public contract (ARCHITECTURE §5.3)::

    class ModEngine:
        def __init__(self, db, settings, http_client=None): ...
        async def prepare_request(self, ctx: dict) -> dict
        async def filter_channels(self, ctx: dict, candidates: list) -> list
        async def on_response(self, ctx: dict, response_info: dict) -> None
        async def on_usage(self, ctx: dict) -> None
        async def run_mod_now(self, mod_id, trigger="manual") -> dict

All request-path methods are defensive: exceptions raised by a mod, by the JS
sandbox, by the DB or by our own code are swallowed and recorded (``mod_runs``
+ ``mods.last_*``), never propagated to the relay.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from typing import Any, Dict, List, Optional, Tuple

from .. import defaults
from ..db import Database, get_quota_per_unit, get_timezone_offset
from ..timeutil import local_hour, local_weekday, now_ts, period_start_ts
from . import builtin, declarative, jssandbox
from .declarative import DeclarativeError

logger = logging.getLogger("myapi.mods.engine")

MAX_MOD_RUNS = 2000
MAX_SUMMARY_CHARS = 500
MAX_DETAIL_BYTES = 65536
USAGE_KEYS = ("prompt_tokens", "completion_tokens", "cache_read_tokens", "cache_creation_tokens")
MUTABLE_CTX_KEYS = ("body", "route", "upstream_headers", "usage", "usage_multiplier", "reject")

# Monotonic in-process revision of the mods table.  The per-request mod list
# cached on ``ctx`` (to avoid re-selecting ``mods`` in every hook) records the
# revision it was loaded at; any CRUD/toggle/seed through ``myapi.mods.service``
# bumps it so an edit made between two hooks of the same request is picked up
# immediately instead of serving a stale cached rule list.
_MODS_REVISION = 0


def get_mods_revision() -> int:
    """Current in-process revision of the mods table (see ``bump_mods_revision``)."""
    return _MODS_REVISION


def bump_mods_revision() -> int:
    """Invalidate per-request mod-list caches after a mods-table mutation."""
    global _MODS_REVISION
    _MODS_REVISION += 1
    return _MODS_REVISION


# ---------------------------------------------------------------------------
# Small generic helpers
# ---------------------------------------------------------------------------

def _truncate(value: Any, limit: int = 500) -> str:
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _short(value: Any, limit: int = 300) -> str:
    if isinstance(value, str):
        return _truncate(value.strip(), limit)
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = str(value)
    return _truncate(text, limit)


def _elapsed_ms(started: float) -> int:
    try:
        return max(0, int(round((time.perf_counter() - started) * 1000.0)))
    except Exception:
        return 0


def _json_obj(value: Any, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    fallback = {} if default is None else default
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, dict):
                return parsed
        except (ValueError, TypeError):
            pass
    return fallback


def _json_arr(value: Any, default: Optional[List[Any]] = None) -> List[Any]:
    fallback = [] if default is None else default
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return parsed
        except (ValueError, TypeError):
            pass
    return fallback


def _safe_json(value: Any, default: Any = None) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:
        return default


def _dumps_detail(detail: Any) -> str:
    data = detail if isinstance(detail, dict) else {"value": detail}
    try:
        text = json.dumps(data, ensure_ascii=False, default=str)
    except Exception:
        text = json.dumps({"error": "detail 无法序列化"})
    if len(text) > MAX_DETAIL_BYTES:
        preview = text[: MAX_DETAIL_BYTES - 120]
        text = json.dumps({"truncated": True, "preview": preview}, ensure_ascii=False)
    return text


def _to_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, float):
            if not math.isfinite(value) or value != int(value):
                return None
            return int(value)
        text = str(value).strip()
        if not text:
            return None
        num = float(text)
        if not math.isfinite(num) or num != int(num):
            return None
        return int(num)
    except (TypeError, ValueError, OverflowError):
        return None


def _row_to_mod(row: Any) -> Dict[str, Any]:
    if not isinstance(row, dict):
        row = dict(row)
    last_run = row.get("last_run_at")
    try:
        last_run_i = int(last_run) if last_run is not None else None
    except (TypeError, ValueError, OverflowError):
        last_run_i = None
    return {
        "id": int(row.get("id") or 0),
        "name": str(row.get("name") or ""),
        "description": str(row.get("description") or ""),
        "kind": str(row.get("kind") or "declarative"),
        "enabled": int(row.get("enabled") or 0),
        "priority": int(row.get("priority") or 0),
        "trigger": str(row.get("trigger") or "request"),
        "schedule_every": int(row.get("schedule_every") or 0),
        "cron_expr": str(row.get("cron_expr") or ""),
        "scope": str(row.get("scope") or "request"),
        "when": _json_obj(row.get("when_json"), {}),
        "then": _json_arr(row.get("then_json"), []),
        "script": str(row.get("script") or ""),
        "config": _json_obj(row.get("config_json"), {}),
        "builtin_key": str(row.get("builtin_key") or ""),
        "last_run_at": last_run_i,
        "last_status": str(row.get("last_status") or ""),
        "last_message": str(row.get("last_message") or ""),
        "last_duration_ms": int(row.get("last_duration_ms") or 0),
        "created_at": int(row.get("created_at") or 0),
        "updated_at": int(row.get("updated_at") or 0),
    }


# -- redacted snapshots exposed to JS / stored in details --------------------

def safe_channel(row: Any) -> Dict[str, Any]:
    if not isinstance(row, dict):
        row = dict(row)
    data: Dict[str, Any] = {
        "id": _to_int(row.get("id")),
        "name": str(row.get("name") or ""),
        "provider": str(row.get("provider") or ""),
        "base_url": str(row.get("base_url") or ""),
        "models": [m.strip() for m in str(row.get("models") or "").split(",") if m.strip()],
        "model_mapping": _json_obj(row.get("model_mapping"), {}),
        "priority": _to_int(row.get("priority")) or 0,
        "weight": _to_int(row.get("weight")) or 0,
        "status": _to_int(row.get("status")) or 0,
        "auto_ban": _to_int(row.get("auto_ban")) or 0,
        "auto_banned_until": _to_int(row.get("auto_banned_until")) or 0,
        "failure_count": _to_int(row.get("failure_count")) or 0,
        "config": _json_obj(row.get("config"), {}),
        "last_error": str(row.get("last_error") or ""),
        "last_used_at": row.get("last_used_at"),
        "created_at": _to_int(row.get("created_at")) or 0,
        "updated_at": _to_int(row.get("updated_at")) or 0,
        "has_key": bool(str(row.get("key") or "").strip()),
    }
    return data


def safe_token(row: Any) -> Dict[str, Any]:
    if not isinstance(row, dict):
        row = dict(row)
    return {
        "id": _to_int(row.get("id")),
        "user_id": _to_int(row.get("user_id")),
        "name": str(row.get("name") or ""),
        "status": _to_int(row.get("status")) or 0,
        "group_name": str(row.get("group_name") or ""),
        "model_limits_enabled": _to_int(row.get("model_limits_enabled")) or 0,
        "model_limits": str(row.get("model_limits") or ""),
        "used_quota": _to_int(row.get("used_quota")) or 0,
        "auto_disabled": _to_int(row.get("auto_disabled")) or 0,
        "expires_at": _to_int(row.get("expires_at")) or 0,
        "created_at": _to_int(row.get("created_at")) or 0,
        "updated_at": _to_int(row.get("updated_at")) or 0,
        "accessed_at": row.get("accessed_at"),
        "has_key": bool(str(row.get("key") or "").strip()),
    }


def safe_user(row: Any) -> Dict[str, Any]:
    if not isinstance(row, dict):
        row = dict(row)
    return {
        "id": _to_int(row.get("id")),
        "username": str(row.get("username") or ""),
        "display_name": str(row.get("display_name") or ""),
        "role": _to_int(row.get("role")) or 1,
        "status": _to_int(row.get("status")) or 1,
        "group_name": str(row.get("group_name") or ""),
        "quota": _to_int(row.get("quota")) or 0,
        "used_quota": _to_int(row.get("used_quota")) or 0,
        "email": str(row.get("email") or ""),
        "created_at": _to_int(row.get("created_at")) or 0,
        "last_login_at": row.get("last_login_at"),
    }


def safe_mod_info(mod: Dict[str, Any]) -> Dict[str, Any]:
    """A mod description safe to hand to sandboxed JS / store in details."""
    return {
        "id": mod.get("id"),
        "name": mod.get("name"),
        "description": mod.get("description"),
        "kind": mod.get("kind"),
        "enabled": mod.get("enabled"),
        "priority": mod.get("priority"),
        "trigger": mod.get("trigger"),
        "scope": mod.get("scope"),
        "schedule_every": mod.get("schedule_every"),
        "cron_expr": mod.get("cron_expr"),
        "builtin_key": mod.get("builtin_key"),
        "config": _safe_json(mod.get("config"), {}) or {},
    }


# -- channel candidate helpers ----------------------------------------------

def _candidate_id(candidate: Any) -> Optional[int]:
    if isinstance(candidate, dict):
        for key in ("id", "channel_id"):
            if candidate.get(key) is not None:
                return _to_int(candidate.get(key))
        return None
    for key in ("id", "channel_id"):
        if hasattr(candidate, key):
            return _to_int(getattr(candidate, key))
    return None


def _candidate_name(candidate: Any) -> Optional[str]:
    if isinstance(candidate, dict):
        for key in ("name", "channel_name"):
            if candidate.get(key) is not None:
                return str(candidate.get(key))
        return None
    for key in ("name", "channel_name"):
        if hasattr(candidate, key):
            return str(getattr(candidate, key))
    return None


def _match_candidate(candidate: Any, spec: Any) -> bool:
    if isinstance(spec, dict):
        ref = spec.get("channel", spec.get("id", spec.get("channel_id", spec.get("name", spec.get("channel_name")))))
        if ref is None:
            return False
        return _match_candidate(candidate, ref)
    if spec is None or isinstance(spec, bool):
        return False
    if isinstance(spec, (int, float)):
        cid = _candidate_id(candidate)
        return cid is not None and cid == int(spec)
    text = str(spec).strip()
    if not text:
        return False
    cid = _candidate_id(candidate)
    if cid is not None and text.isdigit() and cid == int(text):
        return True
    cname = _candidate_name(candidate)
    return cname is not None and cname == text


def _find_candidate_index(candidates: List[Any], spec: Any) -> Optional[int]:
    for idx, candidate in enumerate(candidates):
        if _match_candidate(candidate, spec):
            return idx
    return None


def _sanitize_candidate(candidate: Any) -> Dict[str, Any]:
    """Strip credentials from a candidate before handing it to JS."""
    if isinstance(candidate, dict):
        out: Dict[str, Any] = {}
        for key, value in candidate.items():
            low = str(key).lower()
            if low in ("key", "api_key", "apikey", "secret", "token", "password", "authorization"):
                continue
            out[key] = value
        return out
    return {"id": _candidate_id(candidate), "name": _candidate_name(candidate)}


def _apply_channel_order(candidates: List[Any], returned: List[Any]) -> List[Any]:
    """Apply a JS onRoute return value; keeps every candidate (never drops)."""
    ordered: List[Any] = []
    used = set()
    for item in returned:
        idx: Optional[int] = None
        if isinstance(item, dict):
            if item.get("id") is not None or item.get("channel_id") is not None:
                idd = _to_int(item.get("id", item.get("channel_id")))
                if idd is not None:
                    for i, cand in enumerate(candidates):
                        if i not in used and _candidate_id(cand) == idd:
                            idx = i
                            break
            if idx is None and (item.get("name") is not None or item.get("channel_name") is not None):
                nm = str(item.get("name", item.get("channel_name")))
                for i, cand in enumerate(candidates):
                    if i not in used and _candidate_name(cand) == nm:
                        idx = i
                        break
        else:
            for i, cand in enumerate(candidates):
                if i in used:
                    continue
                if _match_candidate(cand, item):
                    idx = i
                    break
        if idx is not None and idx not in used:
            used.add(idx)
            ordered.append(candidates[idx])
    for i, cand in enumerate(candidates):
        if i not in used:
            ordered.append(cand)
    return ordered


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------

class ModEngine:
    """Declarative + JS + builtin mod execution engine."""

    def __init__(self, db: Database, settings: Any, http_client: Any = None) -> None:
        self.db = db
        self.settings = settings
        self.http_client = http_client
        # JS limits (overridable per engine, e.g. in tests)
        self.js_timeout_ms = jssandbox.DEFAULT_TIMEOUT_MS
        self.js_memory_limit_mb = jssandbox.DEFAULT_MEMORY_LIMIT_MB
        self.js_max_stack_kb = jssandbox.DEFAULT_MAX_STACK_KB
        self.max_runs = MAX_MOD_RUNS
        self._run_lock: Optional[asyncio.Lock] = None
        self._run_lock_loop: Any = None

    # -- infra -----------------------------------------------------------

    def _tz_offset(self) -> int:
        fallback = int(getattr(self.settings, "timezone_offset", 8) or 8)
        try:
            return get_timezone_offset(self.db, fallback)
        except Exception:
            return fallback

    def _get_run_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover
            loop = None
        if self._run_lock is None or (loop is not None and self._run_lock_loop is not loop):
            self._run_lock = asyncio.Lock()
            self._run_lock_loop = loop
        return self._run_lock

    def _load_request_mods(self) -> List[Dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM mods WHERE enabled=1 AND trigger IN ('request','both') "
            "AND kind IN ('declarative','javascript') ORDER BY priority ASC, id ASC"
        )
        mods: List[Dict[str, Any]] = []
        for row in rows:
            mod = _row_to_mod(row)
            if mod["kind"] == "declarative" and mod["scope"] != "request":
                continue  # scheduled-scope declarative rules never run in request hooks
            mods.append(mod)
        return mods

    def _request_mods(self, ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Load the request-stage mod list once per request.

        ``prepare_request``, ``filter_channels``, ``on_response`` and
        ``on_usage`` are all called for the same ``ctx`` during one relay
        request.  The first hook loads the rows and stores them on the request
        context; the other three reuse the list instead of running the same
        ``SELECT * FROM mods`` again.  The cache is scoped to this single ctx
        (not process-wide) and is tagged with the mods revision: any
        create/update/toggle/delete/seed bumps the revision, so a rule edited
        between two hooks of the same request is re-loaded instead of using a
        stale cached list.  Changes are therefore effective immediately, not
        only on the next request.
        """
        if isinstance(ctx, dict):
            cached = ctx.get("_request_mods")
            if isinstance(cached, list) and ctx.get("_request_mods_rev") == _MODS_REVISION:
                return cached
        mods = self._load_request_mods()
        if isinstance(ctx, dict):
            ctx["_request_mods"] = mods
            ctx["_request_mods_rev"] = _MODS_REVISION
        return mods

    def _budget_state(self, user_id: int, now: int, tz_offset: int) -> Dict[str, Any]:
        """Effective subscription budget without DB side effects."""
        empty = {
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
        }
        row = self.db.query_one(
            "SELECT * FROM user_subscriptions WHERE user_id=? AND status=1 "
            "AND start_time<=? AND (end_time=0 OR end_time>?) ORDER BY id DESC LIMIT 1",
            (int(user_id), int(now), int(now)),
        )
        if row is None:
            return empty
        limit = max(0, int(row.get("amount_total") or 0))
        period = str(row.get("quota_reset_period") or "day").lower()
        used = max(0, int(row.get("amount_used") or 0))
        period_start = 0
        if period not in ("never", ""):
            try:
                period_start = int(period_start_ts(int(now), period, tz_offset))
                if int(row.get("last_reset_at") or 0) < period_start:
                    used = 0  # due for reset; report effective state
            except Exception:
                period_start = 0
        remaining = max(0, limit - used)
        percent = round(float(used) * 100.0 / float(limit), 2) if limit > 0 else 0.0
        return {
            "has_subscription": True,
            "subscription_id": int(row["id"]),
            "limit": limit,
            "used": used,
            "remaining": remaining,
            "used_percent": percent,
            "reset_period": period,
            "period_start": period_start,
            "next_reset_at": int(row.get("next_reset_at") or 0),
            "last_reset_at": int(row.get("last_reset_at") or 0),
        }

    # -- records ---------------------------------------------------------

    def _record_run(
        self,
        mod_id: int,
        trigger: str,
        status: str,
        summary: str,
        detail: Any,
        duration_ms: int,
        now: int,
    ) -> int:
        """Insert mod_runs, update mods.last_*, prune to ``max_runs`` (default 2000)."""
        now_i = int(now)
        summary_t = _truncate(summary or "", MAX_SUMMARY_CHARS)
        detail_json = _dumps_detail(detail)
        try:
            max_runs = int(getattr(self, "max_runs", MAX_MOD_RUNS) or MAX_MOD_RUNS)
        except Exception:
            max_runs = MAX_MOD_RUNS
        max_runs = max(1, max_runs)
        try:
            with self.db.transaction() as conn:
                cur = conn.execute(
                    "INSERT INTO mod_runs(mod_id, trigger, status, summary, detail, duration_ms, created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        int(mod_id),
                        str(trigger or "manual")[:32],
                        str(status or "ok")[:16],
                        summary_t,
                        detail_json,
                        max(0, int(duration_ms or 0)),
                        now_i,
                    ),
                )
                run_id = int(cur.lastrowid or 0)
                cutoff = conn.execute(
                    "SELECT id FROM mod_runs ORDER BY id DESC LIMIT 1 OFFSET ?", (max_runs - 1,)
                ).fetchone()
                if cutoff is not None:
                    conn.execute("DELETE FROM mod_runs WHERE id < ?", (int(cutoff["id"]),))
                conn.execute(
                    "UPDATE mods SET last_run_at=?, last_status=?, last_message=?, last_duration_ms=? WHERE id=?",
                    (now_i, str(status or "ok")[:16], summary_t, max(0, int(duration_ms or 0)), int(mod_id)),
                )
            return run_id
        except Exception:
            logger.exception("failed to record mod run (mod %s)", mod_id)
            return 0

    def _update_last(self, mod_id: int, status: str, summary: str, duration_ms: int, now: int) -> None:
        try:
            self.db.execute(
                "UPDATE mods SET last_run_at=?, last_status=?, last_message=?, last_duration_ms=? WHERE id=?",
                (
                    int(now),
                    str(status or "ok")[:16],
                    _truncate(summary or "", MAX_SUMMARY_CHARS),
                    max(0, int(duration_ms or 0)),
                    int(mod_id),
                ),
            )
        except Exception:
            logger.exception("failed to update mod %s last_* fields", mod_id)

    def _append_result(self, ctx: Dict[str, Any], entry: Dict[str, Any]) -> None:
        try:
            results = ctx.get("mod_results")
            if not isinstance(results, list):
                results = []
                ctx["mod_results"] = results
            if len(results) < 50:
                results.append(entry)
        except Exception:
            pass

    def _request_error(
        self,
        ctx: Dict[str, Any],
        mod: Dict[str, Any],
        hook: str,
        message: Any,
        duration_ms: int,
        now: int,
        extra: Optional[Dict[str, Any]] = None,
    ) -> int:
        message_t = _truncate(str(message or "执行失败"), 300)
        summary = "「%s」%s 执行失败: %s" % (mod.get("name") or mod.get("id"), hook, message_t)
        detail: Dict[str, Any] = {"hook": hook, "error": message_t}
        if isinstance(extra, dict):
            for key, value in extra.items():
                if value is not None and value != [] and value != "":
                    detail[key] = value
        run_id = self._record_run(int(mod.get("id") or 0), "request", "error", summary, detail, duration_ms, now)
        self._append_result(
            ctx,
            {
                "mod_id": mod.get("id"),
                "name": mod.get("name"),
                "hook": hook,
                "status": "error",
                "summary": summary,
                "run_id": run_id,
            },
        )
        return run_id

    # -- context normalization -------------------------------------------

    def _normalize_ctx(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(ctx, dict):
            ctx = {}
        try:
            now_i = int(ctx.get("now")) if ctx.get("now") is not None else now_ts()
        except (TypeError, ValueError, OverflowError):
            now_i = now_ts()
        ctx["now"] = now_i
        tz = self._tz_offset()
        ctx.setdefault("tz_offset", tz)

        request = ctx.get("request")
        if not isinstance(request, dict):
            request = {}
            ctx["request"] = request
        body = ctx.get("body")
        if not isinstance(body, dict):
            body = {}
            ctx["body"] = body
        request.setdefault("method", "POST")
        if not request.get("path"):
            request["path"] = ctx.get("request_path") or ""
        ctx["request_path"] = request.get("path") or ctx.get("request_path") or ""
        model = request.get("model") or body.get("model") or ctx.get("model")
        if model:
            request["model"] = model
            ctx["model"] = model
        stream = request.get("stream")
        if stream is None:
            stream = ctx.get("stream")
        if stream is None:
            stream = body.get("stream")
        request["stream"] = bool(stream)
        ctx["stream"] = bool(stream)

        user = ctx.get("user")
        if not isinstance(user, dict):
            user = {}
            ctx["user"] = user
        token = ctx.get("token")
        if not isinstance(token, dict):
            token = {}
            ctx["token"] = token

        uid = ctx.get("user_id")
        if uid is None:
            uid = user.get("id")
        if uid is None:
            uid = token.get("user_id")
        ctx["user_id"] = uid
        tid = ctx.get("token_id")
        if tid is None:
            tid = token.get("id")
        ctx["token_id"] = tid
        if ctx.get("token_name") is None:
            ctx["token_name"] = token.get("name") or ""
        if ctx.get("group") is None:
            ctx["group"] = token.get("group_name") or user.get("group_name") or ""
        if ctx.get("hour") is None:
            ctx["hour"] = local_hour(now_i, tz)
        if ctx.get("weekday") is None:
            ctx["weekday"] = local_weekday(now_i, tz)
        if ctx.get("channel_name") is None:
            channel = ctx.get("channel")
            if isinstance(channel, dict) and channel.get("name") is not None:
                ctx["channel_name"] = channel.get("name")

        route = ctx.get("route")
        if not isinstance(route, dict):
            route = {"force_channel": None, "priority_replace": {}}
            ctx["route"] = route
        route.setdefault("force_channel", None)
        if not isinstance(route.get("priority_replace"), dict):
            route["priority_replace"] = {}
        if not isinstance(ctx.get("upstream_headers"), dict):
            ctx["upstream_headers"] = {}
        if not isinstance(ctx.get("usage"), dict):
            ctx["usage"] = {}
        mult = self._sanitize_multiplier(ctx.get("usage_multiplier", 1.0))
        ctx["usage_multiplier"] = mult if mult is not None else 1.0
        if "reject" not in ctx:
            ctx["reject"] = None
        if not isinstance(ctx.get("mod_results"), list):
            ctx["mod_results"] = []

        # Derive token_used_today / quota_used_percent / budget only when missing.
        need_spend = ctx.get("token_used_today") is None
        need_percent = ctx.get("quota_used_percent") is None
        need_budget = not isinstance(ctx.get("budget"), dict) or not ctx.get("budget")
        if (need_spend or need_percent or need_budget) and uid is not None:
            try:
                spend = builtin.effective_user_spend_db(self.db, int(uid), now_i, tz)
                budget = self._budget_state(int(uid), now_i, tz)
                if need_spend:
                    ctx["token_used_today"] = spend
                if need_percent:
                    ctx["quota_used_percent"] = budget.get("used_percent", 0.0)
                if need_budget:
                    ctx["budget"] = budget
            except Exception:
                logger.exception("failed to derive spend/budget context")
        if ctx.get("token_used_today") is None:
            ctx["token_used_today"] = 0
        if ctx.get("quota_used_percent") is None:
            ctx["quota_used_percent"] = 0.0
        return ctx

    def _normalize_route(self, ctx: Dict[str, Any]) -> None:
        """Normalize ``ctx['route']['priority_replace']`` to ``{name|id: int}``.

        Values are written under both the channel name and the stringified id
        (when resolvable) so the relay can look up either key.
        """
        if not isinstance(ctx, dict):
            return
        route = ctx.get("route")
        if not isinstance(route, dict):
            return
        raw = route.get("priority_replace")
        if raw is None:
            route["priority_replace"] = {}
            return
        if isinstance(raw, list):
            tmp: Dict[str, Any] = {}
            for item in raw:
                if isinstance(item, dict) and "priority" in item:
                    ref = item.get(
                        "channel", item.get("channel_id", item.get("id", item.get("name", item.get("channel_name"))))
                    )
                    if ref is not None:
                        tmp[str(ref)] = item.get("priority")
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    tmp[str(item[0])] = item[1]
            raw = tmp
        if not isinstance(raw, dict):
            route["priority_replace"] = {}
            return
        norm: Dict[str, int] = {}
        for key, val in raw.items():
            if isinstance(val, dict):
                val = val.get("priority")
            if isinstance(val, bool) or val is None:
                continue
            try:
                prio = int(val)
            except (TypeError, ValueError, OverflowError):
                continue
            key_s = str(key).strip()
            if key_s:
                norm[key_s] = prio
        if norm:
            try:
                rows = self.db.query("SELECT id, name FROM channels")
            except Exception:
                rows = []
            id_to_name = {str(r["id"]): str(r["name"]) for r in rows if r.get("id") is not None}
            name_to_id = {str(r["name"]): str(r["id"]) for r in rows if r.get("name") is not None}
            for key_s in list(norm.keys()):
                if key_s in id_to_name:
                    norm.setdefault(id_to_name[key_s], norm[key_s])
                elif key_s in name_to_id:
                    norm.setdefault(name_to_id[key_s], norm[key_s])
        route["priority_replace"] = norm

    # -- JS bridge -------------------------------------------------------

    def _js_env(self) -> Dict[str, Any]:
        env: Dict[str, Any] = {"options": {}, "channels": {}, "tokens": {}, "users": {}}
        try:
            for row in self.db.query("SELECT key, value FROM options"):
                key = str(row.get("key") or "")
                if not key or key == "system.secret_key":
                    continue
                env["options"][key] = "" if row.get("value") is None else str(row.get("value"))
        except Exception:
            logger.exception("failed to snapshot options for JS sandbox")
        try:
            for row in self.db.query("SELECT * FROM channels ORDER BY id"):
                env["channels"][str(row["id"])] = safe_channel(row)
        except Exception:
            logger.exception("failed to snapshot channels for JS sandbox")
        try:
            for row in self.db.query("SELECT * FROM tokens ORDER BY id"):
                env["tokens"][str(row["id"])] = safe_token(row)
        except Exception:
            logger.exception("failed to snapshot tokens for JS sandbox")
        try:
            for row in self.db.query("SELECT * FROM users ORDER BY id"):
                env["users"][str(row["id"])] = safe_user(row)
        except Exception:
            logger.exception("failed to snapshot users for JS sandbox")
        return env

    def _js_ctx_payload(self, ctx: Dict[str, Any], mod: Dict[str, Any]) -> Dict[str, Any]:
        # Never hand internal bookkeeping (e.g. the cached mod list, which
        # contains other rules' scripts) to the JS sandbox.
        payload = (
            {key: value for key, value in ctx.items() if not str(key).startswith("_")}
            if isinstance(ctx, dict)
            else {}
        )
        payload["mod"] = safe_mod_info(mod)
        return payload

    def _invoke_js(
        self,
        mod: Dict[str, Any],
        hook: str,
        js_ctx: Dict[str, Any],
        *,
        channels: Optional[List[Any]] = None,
        resp: Optional[Dict[str, Any]] = None,
        usage: Optional[Dict[str, Any]] = None,
        now: int,
    ) -> Dict[str, Any]:
        env = self._js_env()
        res = jssandbox.run_hook(
            mod.get("script") or "",
            hook,
            ctx=js_ctx,
            env=env,
            channels=channels,
            resp=resp,
            usage=usage,
            timeout_ms=getattr(self, "js_timeout_ms", jssandbox.DEFAULT_TIMEOUT_MS),
            memory_limit_mb=getattr(self, "js_memory_limit_mb", jssandbox.DEFAULT_MEMORY_LIMIT_MB),
            max_stack_kb=getattr(self, "js_max_stack_kb", jssandbox.DEFAULT_MAX_STACK_KB),
        )
        res["applied"] = []
        if res.get("ok") and not res.get("missing"):
            try:
                res["applied"] = self._apply_host_calls(mod, res.get("calls") or [], now)
            except Exception as exc:
                logger.exception("applying JS host calls failed for mod %s", mod.get("id"))
                res["ok"] = False
                res["error_type"] = "host"
                res["error"] = "宿主 API 执行失败: " + _truncate(str(exc) or exc.__class__.__name__, 300)
                res["applied"] = []
        for line in res.get("logs") or []:
            try:
                logger.info("[mod %s] %s", mod.get("name") or mod.get("id"), line)
            except Exception:
                pass
        return res

    def _apply_host_calls(self, mod: Dict[str, Any], calls: Any, now: int) -> List[Dict[str, Any]]:
        if not isinstance(calls, list):
            return []
        if len(calls) > jssandbox.MAX_CALLS:
            raise jssandbox.JSSandboxError("宿主 API 调用次数超过上限（%d）" % jssandbox.MAX_CALLS)
        now_i = int(now)
        mod_name = str(mod.get("name") or ("#" + str(mod.get("id"))))
        applied: List[Dict[str, Any]] = []
        for call in calls:
            if not isinstance(call, (list, tuple)) or not call:
                raise jssandbox.JSSandboxError("宿主 API 调用格式无效")
            ctype = str(call[0])
            if ctype == "setOption":
                if len(call) < 3:
                    raise jssandbox.JSSandboxError("api.setOption 调用格式无效")
                key = str(call[1]).strip()
                value = call[2]
                if not key or len(key) > 200:
                    raise jssandbox.JSSandboxError("api.setOption 的 key 无效")
                if key == "system.secret_key":
                    raise jssandbox.JSSandboxError("禁止修改 system.secret_key")
                if not isinstance(value, str):
                    value = str(value)
                self.db.execute(
                    "INSERT INTO options(key, value, updated_at) VALUES(?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (key, value[:8192], now_i),
                )
                applied.append({"type": "setOption", "key": key})
            elif ctype == "setChannelPriority":
                cid = _to_int(call[1]) if len(call) > 1 else None
                prio = _to_int(call[2]) if len(call) > 2 else None
                if cid is None or prio is None or prio < -1000 or prio > 1000:
                    raise jssandbox.JSSandboxError("api.setChannelPriority 参数无效（priority 须为 -1000–1000 的整数）")
                rows = self.db.execute_rowcount(
                    "UPDATE channels SET priority=?, updated_at=? WHERE id=?", (prio, now_i, cid)
                )
                applied.append(
                    {"type": "setChannelPriority", "channel_id": cid, "priority": prio, "changed": bool(rows)}
                )
            elif ctype == "setTokenStatus":
                tid = _to_int(call[1]) if len(call) > 1 else None
                status = _to_int(call[2]) if len(call) > 2 else None
                if tid is None or status not in (1, 2):
                    raise jssandbox.JSSandboxError("api.setTokenStatus 参数无效（status 只能为 1 或 2）")
                if status == 1:
                    rows = self.db.execute_rowcount(
                        "UPDATE tokens SET status=1, auto_disabled=0, updated_at=? WHERE id=?", (now_i, tid)
                    )
                else:
                    rows = self.db.execute_rowcount(
                        "UPDATE tokens SET status=2, updated_at=? WHERE id=?", (now_i, tid)
                    )
                applied.append(
                    {"type": "setTokenStatus", "token_id": tid, "status": status, "changed": bool(rows)}
                )
            elif ctype == "addAudit":
                rec = call[1] if len(call) > 1 and isinstance(call[1], dict) else {}
                action = str(rec.get("action") or "mod.audit")[:100]
                summary = str(rec.get("summary") or "")[:500]
                target_type = str(rec.get("target_type") or "")[:100]
                target_id = str(rec.get("target_id") or "")[:100]
                detail = json.dumps({"mod_id": mod.get("id"), "mod_name": mod_name}, ensure_ascii=False)
                self.db.execute(
                    "INSERT INTO audit_logs(actor_id, actor_name, action, target_type, target_id, summary, detail, ip, created_at) "
                    "VALUES(NULL, ?, ?, ?, ?, ?, ?, '', ?)",
                    ("mod:" + mod_name[:64], action, target_type, target_id, summary, detail, now_i),
                )
                applied.append({"type": "addAudit", "action": action})
            else:
                raise jssandbox.JSSandboxError("未知宿主 API 调用: %s" % ctype[:40])
        return applied

    # -- JS result merging / sanitizing ----------------------------------

    def _merge_usage(self, ctx: Dict[str, Any], usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        target = ctx.get("usage")
        if not isinstance(target, dict):
            target = {}
            ctx["usage"] = target
        for key in USAGE_KEYS:
            if key not in usage:
                continue
            value = usage.get(key)
            if isinstance(value, bool) or value is None:
                continue
            num: Optional[int] = None
            try:
                if isinstance(value, int):
                    num = value
                elif isinstance(value, float):
                    if math.isfinite(value):
                        num = int(round(value))
                elif isinstance(value, str) and value.strip():
                    f = float(value.strip())
                    if math.isfinite(f):
                        num = int(round(f))
            except (TypeError, ValueError, OverflowError):
                num = None
            if num is not None:
                target[key] = max(0, int(num))

    def _sanitize_multiplier(self, value: Any) -> Optional[float]:
        if isinstance(value, bool) or value is None:
            return None
        try:
            mult = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(mult) or mult < 0 or mult > 1000:
            return None
        return mult

    def _sanitize_reject(self, value: Any) -> Optional[Dict[str, Any]]:
        if value is None or value is False:
            return None
        if value is True:
            return {"status": 429, "message": "请求被规则拒绝", "code": "mod_rejected"}
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            status_any = int(value) if math.isfinite(float(value)) else 0
            if 400 <= status_any <= 599:
                return {"status": status_any, "message": "请求被规则拒绝", "code": "mod_rejected"}
            return None
        if not isinstance(value, dict):
            return None
        raw_status = value.get("status", 429)
        if isinstance(raw_status, bool):
            status = 429
        else:
            try:
                status = int(raw_status)
            except (TypeError, ValueError, OverflowError):
                status = 429
        if status < 400 or status > 599:
            status = 429
        message = value.get("message")
        if not isinstance(message, str) or not message.strip():
            message = "请求被规则拒绝"
        code = value.get("code")
        if not isinstance(code, str) or not code.strip():
            code = "mod_rejected"
        return {"status": status, "message": message.strip()[:500], "code": code.strip()[:64]}

    def _merge_js_ctx(self, ctx: Dict[str, Any], js_ctx: Any) -> bool:
        if not isinstance(js_ctx, dict):
            return False
        changed = False
        if isinstance(js_ctx.get("body"), dict):
            ctx["body"] = js_ctx["body"]
            changed = True
        if isinstance(js_ctx.get("upstream_headers"), dict):
            headers: Dict[str, str] = {}
            for key, value in js_ctx["upstream_headers"].items():
                if value is None:
                    continue
                if isinstance(value, bool):
                    text = "true" if value else "false"
                else:
                    text = str(value)
                headers[str(key)] = text[:4096]
            ctx["upstream_headers"] = headers
            changed = True
        if isinstance(js_ctx.get("route"), dict):
            route = ctx.get("route")
            if not isinstance(route, dict):
                route = {}
                ctx["route"] = route
            for key in ("force_channel", "priority_replace", "retry_with"):
                if key in js_ctx["route"]:
                    route[key] = js_ctx["route"][key]
            changed = True
        if isinstance(js_ctx.get("usage"), dict):
            self._merge_usage(ctx, js_ctx["usage"])
            changed = True
        if "usage_multiplier" in js_ctx:
            mult = self._sanitize_multiplier(js_ctx.get("usage_multiplier"))
            if mult is not None:
                ctx["usage_multiplier"] = mult
                changed = True
        if js_ctx.get("reject"):
            rej = self._sanitize_reject(js_ctx.get("reject"))
            if rej is not None:
                ctx["reject"] = rej
                changed = True
        return changed

    def _apply_onrequest_ret(self, ctx: Dict[str, Any], ret: Any) -> None:
        if not isinstance(ret, dict):
            return
        if ret.get("reject"):
            rej = self._sanitize_reject(ret.get("reject"))
            if rej is not None:
                ctx["reject"] = rej
        elif "reject" not in ret and (
            "status" in ret or ("message" in ret and "code" in ret)
        ) and not any(key in ret for key in MUTABLE_CTX_KEYS):
            rej = self._sanitize_reject(ret)
            if rej is not None:
                ctx["reject"] = rej
        if isinstance(ret.get("body"), dict):
            ctx["body"] = ret["body"]
        if isinstance(ret.get("upstream_headers"), dict):
            headers = ctx.get("upstream_headers")
            if not isinstance(headers, dict):
                headers = {}
                ctx["upstream_headers"] = headers
            for key, value in ret["upstream_headers"].items():
                if value is None:
                    continue
                text = ("true" if value else "false") if isinstance(value, bool) else str(value)
                headers[str(key)] = text[:4096]
        if isinstance(ret.get("route"), dict):
            route = ctx.get("route")
            if not isinstance(route, dict):
                route = {}
                ctx["route"] = route
            for key in ("force_channel", "priority_replace", "retry_with"):
                if key in ret["route"]:
                    route[key] = ret["route"][key]
        if isinstance(ret.get("usage"), dict):
            self._merge_usage(ctx, ret["usage"])
        if "usage_multiplier" in ret:
            mult = self._sanitize_multiplier(ret.get("usage_multiplier"))
            if mult is not None:
                ctx["usage_multiplier"] = mult

    def _apply_usage_ret(self, ctx: Dict[str, Any], ret: Any) -> None:
        if not isinstance(ret, dict):
            return
        if isinstance(ret.get("usage"), dict):
            self._merge_usage(ctx, ret["usage"])
        else:
            self._merge_usage(ctx, ret)
        if "usage_multiplier" in ret:
            mult = self._sanitize_multiplier(ret.get("usage_multiplier"))
            if mult is not None:
                ctx["usage_multiplier"] = mult

    # -- request hooks ---------------------------------------------------

    async def prepare_request(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        """Run request-stage declarative rules and JS ``onRequest`` hooks."""
        if not isinstance(ctx, dict):
            ctx = {}
        try:
            self._normalize_ctx(ctx)
        except Exception:
            logger.exception("prepare_request: ctx normalization failed")
        try:
            mods = self._request_mods(ctx)
        except Exception:
            logger.exception("prepare_request: failed to load request mods")
            return ctx
        now = int(ctx.get("now") or now_ts())
        for mod in mods:
            try:
                if mod["kind"] == "declarative":
                    started = time.perf_counter()
                    try:
                        matched = declarative.evaluate_when(mod["when"], ctx)
                    except Exception as exc:
                        self._request_error(
                            ctx, mod, "when", str(exc) or exc.__class__.__name__, _elapsed_ms(started), now
                        )
                        continue
                    if not matched:
                        self._append_result(
                            ctx,
                            {
                                "mod_id": mod["id"],
                                "name": mod["name"],
                                "hook": "onRequest",
                                "status": "skipped",
                                "summary": "条件未命中",
                            },
                        )
                        continue
                    try:
                        detail = declarative.apply_request_actions(ctx, mod["then"])
                        self._normalize_route(ctx)
                    except Exception as exc:
                        self._request_error(
                            ctx, mod, "onRequest", str(exc) or exc.__class__.__name__, _elapsed_ms(started), now
                        )
                        continue
                    duration = _elapsed_ms(started)
                    summary = "命中条件，执行 %d 个动作" % detail["count"]
                    self._update_last(mod["id"], "ok", summary, duration, now)
                    self._append_result(
                        ctx,
                        {
                            "mod_id": mod["id"],
                            "name": mod["name"],
                            "hook": "onRequest",
                            "status": "ok",
                            "summary": summary,
                        },
                    )
                elif mod["kind"] == "javascript":
                    await self._js_on_request(mod, ctx, now)
                else:
                    continue
                if isinstance(ctx.get("reject"), dict):
                    break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("prepare_request: mod %s failed unexpectedly", mod.get("id"))
                try:
                    self._request_error(ctx, mod, "onRequest", str(exc) or exc.__class__.__name__, 0, now)
                except Exception:
                    pass
        try:
            self._normalize_route(ctx)
        except Exception:
            logger.exception("prepare_request: failed to normalize route")
        return ctx

    async def _js_on_request(self, mod: Dict[str, Any], ctx: Dict[str, Any], now: int) -> None:
        started = time.perf_counter()
        js_ctx = self._js_ctx_payload(ctx, mod)
        res = self._invoke_js(mod, "onRequest", js_ctx, now=now)
        duration = _elapsed_ms(started)
        if res.get("missing"):
            self._append_result(
                ctx,
                {
                    "mod_id": mod["id"],
                    "name": mod["name"],
                    "hook": "onRequest",
                    "status": "skipped",
                    "summary": "未定义 onRequest",
                },
            )
            return
        if not res.get("ok"):
            self._request_error(
                ctx,
                mod,
                "onRequest",
                res.get("error") or "JS 执行失败",
                duration,
                now,
                extra={"error_type": res.get("error_type") or "runtime", "logs": (res.get("logs") or [])[:20]},
            )
            return
        self._merge_js_ctx(ctx, res.get("ctx"))
        if res.get("has_ret"):
            self._apply_onrequest_ret(ctx, res.get("ret"))
        self._normalize_route(ctx)
        reject = ctx.get("reject") if isinstance(ctx.get("reject"), dict) else None
        summary = "onRequest 已执行"
        if reject is not None:
            summary = "onRequest 已执行并设置拒绝（%s）" % reject.get("status")
        self._update_last(mod["id"], "ok", summary, duration, now)
        self._append_result(
            ctx,
            {
                "mod_id": mod["id"],
                "name": mod["name"],
                "hook": "onRequest",
                "status": "ok",
                "summary": summary,
                "detail": {
                    "logs": (res.get("logs") or [])[:10],
                    "applied": (res.get("applied") or [])[:20],
                },
            },
        )

    async def filter_channels(self, ctx: Dict[str, Any], candidates: List[Any]) -> List[Any]:
        """Reorder candidates per route directives + JS ``onRoute`` hooks.

        Returns objects from ``candidates`` (never introduces new channels and
        never drops candidates).  Empty input -> ``[]``; on any failure the
        original order is returned.
        """
        original: List[Any] = list(candidates) if isinstance(candidates, (list, tuple)) else []
        if not original:
            return []
        if not isinstance(ctx, dict):
            return list(original)
        try:
            now = int(ctx.get("now")) if ctx.get("now") is not None else now_ts()
            result = list(original)
            try:
                self._normalize_route(ctx)
            except Exception:
                logger.exception("filter_channels: failed to normalize route")
            route = ctx.get("route") if isinstance(ctx.get("route"), dict) else {}
            force = route.get("force_channel")
            if isinstance(force, dict):
                force = force.get("channel", force.get("id", force.get("name")))
            if force is not None and force != "":
                idx = _find_candidate_index(result, force)
                if idx is not None and idx > 0:
                    result = [result[idx]] + result[:idx] + result[idx + 1 :]
            pr = route.get("priority_replace")
            if isinstance(pr, dict) and pr:

                def _effective_prio(candidate: Any) -> int:
                    base = 0
                    raw_prio = candidate.get("priority") if isinstance(candidate, dict) else getattr(candidate, "priority", None)
                    try:
                        base = int(raw_prio or 0)
                    except (TypeError, ValueError, OverflowError):
                        base = 0
                    keys: List[str] = []
                    cid = _candidate_id(candidate)
                    cname = _candidate_name(candidate)
                    if cid is not None:
                        keys.append(str(cid))
                    if cname:
                        keys.append(cname)
                    for key in keys:
                        if key in pr:
                            try:
                                return int(pr[key])
                            except (TypeError, ValueError, OverflowError):
                                pass
                    return base

                try:
                    result = sorted(result, key=lambda c: -_effective_prio(c))
                except Exception:
                    logger.exception("filter_channels: priority_replace sorting failed")

            try:
                mods = self._request_mods(ctx)
            except Exception:
                logger.exception("filter_channels: failed to load mods")
                return result

            for mod in mods:
                if mod.get("kind") != "javascript":
                    continue
                try:
                    js_ctx = self._js_ctx_payload(ctx, mod)
                    payload_channels = [_sanitize_candidate(c) for c in result]
                    started = time.perf_counter()
                    res = self._invoke_js(mod, "onRoute", js_ctx, channels=payload_channels, now=now)
                    duration = _elapsed_ms(started)
                    if res.get("missing"):
                        continue
                    if not res.get("ok"):
                        self._request_error(
                            ctx,
                            mod,
                            "onRoute",
                            res.get("error") or "JS 执行失败",
                            duration,
                            now,
                            extra={
                                "error_type": res.get("error_type") or "runtime",
                                "logs": (res.get("logs") or [])[:20],
                            },
                        )
                        continue
                    self._merge_js_ctx(ctx, res.get("ctx"))
                    ret = res.get("ret")
                    if res.get("has_ret") and ret is not None:
                        if not isinstance(ret, list):
                            self._request_error(
                                ctx,
                                mod,
                                "onRoute",
                                "onRoute 必须返回渠道 id 数组或渠道对象数组（或 undefined 保持当前顺序）",
                                duration,
                                now,
                            )
                            continue
                        result = _apply_channel_order(result, ret)
                        summary = "onRoute 调整渠道顺序（%d 个候选）" % len(result)
                    else:
                        summary = "onRoute 保持当前顺序"
                    self._update_last(mod["id"], "ok", summary, duration, now)
                    self._append_result(
                        ctx,
                        {
                            "mod_id": mod["id"],
                            "name": mod["name"],
                            "hook": "onRoute",
                            "status": "ok",
                            "summary": summary,
                        },
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception("filter_channels: mod %s failed", mod.get("id"))
                    try:
                        self._request_error(ctx, mod, "onRoute", str(exc) or exc.__class__.__name__, 0, now)
                    except Exception:
                        pass
            return result
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("filter_channels failed; keeping original order")
            return list(original)

    async def on_response(self, ctx: Dict[str, Any], response_info: Dict[str, Any]) -> None:
        """Run JS ``onResponse`` hooks; merges usage/multiplier changes into ctx."""
        try:
            if not isinstance(ctx, dict):
                return None
            try:
                self._normalize_ctx(ctx)
            except Exception:
                logger.exception("on_response: ctx normalization failed")
            now = int(ctx.get("now") or now_ts())
            info = response_info if isinstance(response_info, dict) else {}
            if isinstance(info.get("usage"), dict):
                self._merge_usage(ctx, info["usage"])
            mods = self._request_mods(ctx)
        except Exception:
            logger.exception("on_response setup failed")
            return None
        for mod in mods:
            if mod.get("kind") != "javascript":
                continue
            try:
                js_ctx = self._js_ctx_payload(ctx, mod)
                resp_copy = {
                    "status": info.get("status"),
                    "usage": dict(ctx.get("usage") or {}),
                }
                started = time.perf_counter()
                res = self._invoke_js(mod, "onResponse", js_ctx, resp=resp_copy, now=now)
                duration = _elapsed_ms(started)
                if res.get("missing"):
                    continue
                if not res.get("ok"):
                    self._request_error(
                        ctx,
                        mod,
                        "onResponse",
                        res.get("error") or "JS 执行失败",
                        duration,
                        now,
                        extra={"error_type": res.get("error_type") or "runtime", "logs": (res.get("logs") or [])[:20]},
                    )
                    continue
                self._merge_js_ctx(ctx, res.get("ctx"))
                if res.get("has_ret"):
                    self._apply_usage_ret(ctx, res.get("ret"))
                mult = self._sanitize_multiplier(ctx.get("usage_multiplier", 1.0))
                if mult is not None:
                    ctx["usage_multiplier"] = mult
                summary = "onResponse 已执行"
                self._update_last(mod["id"], "ok", summary, duration, now)
                self._append_result(
                    ctx,
                    {
                        "mod_id": mod["id"],
                        "name": mod["name"],
                        "hook": "onResponse",
                        "status": "ok",
                        "summary": summary,
                        "detail": {
                            "logs": (res.get("logs") or [])[:10],
                            "applied": (res.get("applied") or [])[:20],
                        },
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("on_response: mod %s failed", mod.get("id"))
                try:
                    self._request_error(ctx, mod, "onResponse", str(exc) or exc.__class__.__name__, 0, now)
                except Exception:
                    pass
        return None

    async def on_usage(self, ctx: Dict[str, Any]) -> None:
        """Run JS ``onUsage`` hooks; merges usage/multiplier changes into ctx."""
        try:
            if not isinstance(ctx, dict):
                return None
            try:
                self._normalize_ctx(ctx)
            except Exception:
                logger.exception("on_usage: ctx normalization failed")
            now = int(ctx.get("now") or now_ts())
            if not isinstance(ctx.get("usage"), dict):
                ctx["usage"] = {}
            mods = self._request_mods(ctx)
        except Exception:
            logger.exception("on_usage setup failed")
            return None
        for mod in mods:
            if mod.get("kind") != "javascript":
                continue
            try:
                js_ctx = self._js_ctx_payload(ctx, mod)
                usage_copy = dict(ctx.get("usage") or {})
                started = time.perf_counter()
                res = self._invoke_js(mod, "onUsage", js_ctx, usage=usage_copy, now=now)
                duration = _elapsed_ms(started)
                if res.get("missing"):
                    continue
                if not res.get("ok"):
                    self._request_error(
                        ctx,
                        mod,
                        "onUsage",
                        res.get("error") or "JS 执行失败",
                        duration,
                        now,
                        extra={"error_type": res.get("error_type") or "runtime", "logs": (res.get("logs") or [])[:20]},
                    )
                    continue
                self._merge_js_ctx(ctx, res.get("ctx"))
                if res.get("has_ret"):
                    self._apply_usage_ret(ctx, res.get("ret"))
                mult = self._sanitize_multiplier(ctx.get("usage_multiplier", 1.0))
                ctx["usage_multiplier"] = mult if mult is not None else 1.0
                summary = "onUsage 已执行"
                self._update_last(mod["id"], "ok", summary, duration, now)
                self._append_result(
                    ctx,
                    {
                        "mod_id": mod["id"],
                        "name": mod["name"],
                        "hook": "onUsage",
                        "status": "ok",
                        "summary": summary,
                        "detail": {
                            "logs": (res.get("logs") or [])[:10],
                            "applied": (res.get("applied") or [])[:20],
                        },
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("on_usage: mod %s failed", mod.get("id"))
                try:
                    self._request_error(ctx, mod, "onUsage", str(exc) or exc.__class__.__name__, 0, now)
                except Exception:
                    pass
        # Final safety net: usage tokens are non-negative ints; multiplier sane.
        try:
            usage = ctx.get("usage")
            if isinstance(usage, dict):
                for key in USAGE_KEYS:
                    if key not in usage:
                        continue
                    value = usage.get(key)
                    if isinstance(value, bool) or value is None:
                        continue
                    try:
                        f = float(value)
                        if math.isfinite(f):
                            usage[key] = max(0, int(round(f)))
                    except (TypeError, ValueError, OverflowError):
                        pass
            mult = self._sanitize_multiplier(ctx.get("usage_multiplier", 1.0))
            ctx["usage_multiplier"] = mult if mult is not None else 1.0
        except Exception:
            logger.exception("on_usage: final sanitize failed")
        return None

    # -- sample context --------------------------------------------------

    def _build_sample_ctx(self, now: int) -> Dict[str, Any]:
        tz = self._tz_offset()
        now_i = int(now)
        hour = local_hour(now_i, tz)
        weekday = local_weekday(now_i, tz)
        model = ""
        try:
            row = self.db.query_one("SELECT model_name FROM models WHERE enabled=1 ORDER BY id LIMIT 1")
            if row is not None:
                model = str(row.get("model_name") or "")
        except Exception:
            model = ""
        if not model:
            model = defaults.DEFAULT_MODEL_NAME
        user = None
        token = None
        channel = None
        try:
            user = self.db.query_one(
                "SELECT * FROM users WHERE role<100 AND status=1 ORDER BY id LIMIT 1"
            ) or self.db.query_one("SELECT * FROM users WHERE status=1 ORDER BY id LIMIT 1")
        except Exception:
            user = None
        if user is not None:
            try:
                token = self.db.query_one(
                    "SELECT * FROM tokens WHERE user_id=? AND status=1 ORDER BY id LIMIT 1", (int(user["id"]),)
                )
            except Exception:
                token = None
        if token is None:
            try:
                token = self.db.query_one("SELECT * FROM tokens WHERE status=1 ORDER BY id LIMIT 1")
            except Exception:
                token = None
        try:
            channel = self.db.query_one("SELECT * FROM channels WHERE status=1 ORDER BY id LIMIT 1")
        except Exception:
            channel = None
        uid = int(user["id"]) if user is not None else 0
        username = str(user.get("username") or "") if user is not None else "demo"
        display = str(user.get("display_name") or "") if user is not None else "示例用户"
        user_group = str(user.get("group_name") or "default") if user is not None else "default"
        if token is not None:
            token_id = int(token["id"])
            token_name = str(token.get("name") or "")
            token_group = str(token.get("group_name") or user_group)
        else:
            token_id = 0
            token_name = "示例令牌"
            token_group = user_group
        spend = 0
        budget: Dict[str, Any] = {
            "has_subscription": False,
            "subscription_id": None,
            "limit": 0,
            "used": 0,
            "remaining": 0,
            "used_percent": 0.0,
            "reset_period": "",
            "period_start": 0,
            "next_reset_at": 0,
        }
        if uid:
            try:
                spend = builtin.effective_user_spend_db(self.db, uid, now_i, tz)
            except Exception:
                spend = 0
            try:
                budget = self._budget_state(uid, now_i, tz)
            except Exception:
                pass
        channel_name = str(channel.get("name") or "") if channel is not None else ""
        return {
            "sample": True,
            "request": {"path": "/v1/messages", "method": "POST", "model": model, "stream": False},
            "user": {
                "id": uid,
                "username": username,
                "display_name": display,
                "group_name": user_group,
                "role": int(user.get("role") or 1) if user is not None else 1,
                "status": int(user.get("status") or 1) if user is not None else 1,
            },
            "token": {"id": token_id, "user_id": uid, "name": token_name, "group_name": token_group},
            "group": token_group,
            "body": {
                "model": model,
                "messages": [{"role": "user", "content": "示例请求"}],
                "max_tokens": 128,
                "stream": False,
            },
            "budget": budget,
            "token_used_today": spend,
            "quota_used_percent": budget.get("used_percent", 0.0),
            "hour": hour,
            "weekday": weekday,
            "now": now_i,
            "tz_offset": tz,
            "route": {"force_channel": None, "priority_replace": {}},
            "upstream_headers": {},
            "usage": {},
            "usage_multiplier": 1.0,
            "reject": None,
            "mod_results": [],
            "user_id": uid,
            "token_id": token_id,
            "token_name": token_name,
            "model": model,
            "request_path": "/v1/messages",
            "stream": False,
            "channel_name": channel_name if channel is not None else None,
            "channel": safe_channel(channel) if channel is not None else None,
        }

    # -- scheduled scopes -------------------------------------------------

    def _scope_targets(self, scope: str, now: int, include_disabled: bool = False) -> List[Dict[str, Any]]:
        """Build per-target contexts for a scheduled scope.

        By default only enabled rows are evaluated (``token.disable`` /
        ``channel.disable`` act on enabled entities).  When the rule contains
        ``token.enable`` / ``channel.enable`` the caller passes
        ``include_disabled=True`` so that disabled tokens/channels are included
        as targets as well and the enable action can actually restore them.
        """
        tz = self._tz_offset()
        now_i = int(now)
        hour = local_hour(now_i, tz)
        weekday = local_weekday(now_i, tz)
        spend_cache: Dict[int, int] = {}
        targets: List[Dict[str, Any]] = []
        with self.db.read() as conn:
            if scope == "tokens":
                status_filter = "t.status IN (1,2)" if include_disabled else "t.status=1"
                rows = conn.execute(
                    "SELECT t.*, u.username AS user_username, u.display_name AS user_display, "
                    "u.group_name AS user_group, u.status AS user_status FROM tokens t "
                    "LEFT JOIN users u ON u.id=t.user_id WHERE " + status_filter + " ORDER BY t.id"
                ).fetchall()

                def _spend(uid: int) -> int:
                    if uid not in spend_cache:
                        spend_cache[uid] = builtin.effective_user_spend(conn, uid, now_i, tz)
                    return spend_cache[uid]

                for row in rows:
                    r = dict(row)
                    uid = int(r.get("user_id") or 0)
                    spend = _spend(uid)
                    budget = self._budget_state(uid, now_i, tz)
                    username = str(r.get("user_username") or "")
                    username_display = str(r.get("user_display") or "")
                    group = str(r.get("group_name") or r.get("user_group") or "")
                    token_ctx = {
                        "now": now_i,
                        "hour": hour,
                        "weekday": weekday,
                        "scope": "tokens",
                        "request_path": "",
                        "model": "",
                        "stream": False,
                        "user": username,
                        "user_id": uid,
                        "username": username,
                        "display_name": username_display,
                        "token_id": int(r["id"]),
                        "token_name": str(r.get("name") or ""),
                        "group": group,
                        "token_used_today": spend,
                        "quota_used_percent": budget.get("used_percent", 0.0),
                        "budget": budget,
                        "token": safe_token(r),
                        "tz_offset": tz,
                    }
                    targets.append(
                        {
                            "ctx": token_ctx,
                            "target": {
                                "token_id": int(r["id"]),
                                "user_id": uid,
                                "token_name": str(r.get("name") or ""),
                            },
                            "label": "令牌 #%s(%s)" % (r["id"], r.get("name") or ""),
                        }
                    )
            elif scope == "channels":
                if include_disabled:
                    rows = conn.execute("SELECT * FROM channels ORDER BY id").fetchall()
                else:
                    rows = conn.execute("SELECT * FROM channels WHERE status=1 ORDER BY id").fetchall()
                for row in rows:
                    r = dict(row)
                    cid = int(r["id"])
                    channel_ctx = {
                        "now": now_i,
                        "hour": hour,
                        "weekday": weekday,
                        "scope": "channels",
                        "request_path": "",
                        "model": "",
                        "stream": False,
                        "user": "",
                        "user_id": None,
                        "token_id": None,
                        "token_name": "",
                        "group": "",
                        "token_used_today": 0,
                        "quota_used_percent": 0.0,
                        "budget": {},
                        "channel_id": cid,
                        "channel_name": str(r.get("name") or ""),
                        "channel": safe_channel(r),
                        "tz_offset": tz,
                    }
                    targets.append(
                        {
                            "ctx": channel_ctx,
                            "target": {"channel_id": cid, "channel_name": str(r.get("name") or "")},
                            "label": "渠道 #%s(%s)" % (cid, r.get("name") or ""),
                        }
                    )
            elif scope == "subscriptions":
                rows = conn.execute(
                    "SELECT s.*, u.username AS user_username, u.display_name AS user_display, "
                    "u.group_name AS user_group FROM user_subscriptions s "
                    "LEFT JOIN users u ON u.id=s.user_id WHERE s.status=1 AND s.start_time<=? "
                    "AND (s.end_time=0 OR s.end_time>?) ORDER BY s.id",
                    (now_i, now_i),
                ).fetchall()

                def _spend_sub(uid: int) -> int:
                    if uid not in spend_cache:
                        spend_cache[uid] = builtin.effective_user_spend(conn, uid, now_i, tz)
                    return spend_cache[uid]

                for row in rows:
                    r = dict(row)
                    sid = int(r["id"])
                    uid = int(r.get("user_id") or 0)
                    period = str(r.get("quota_reset_period") or "day").lower()
                    limit = max(0, int(r.get("amount_total") or 0))
                    used = max(0, int(r.get("amount_used") or 0))
                    if period not in ("never", ""):
                        try:
                            pstart = int(period_start_ts(now_i, period, tz))
                            if int(r.get("last_reset_at") or 0) < pstart:
                                used = 0
                        except Exception:
                            pass
                    percent = round(float(used) * 100.0 / float(limit), 2) if limit > 0 else 0.0
                    spend = _spend_sub(uid)
                    username = str(r.get("user_username") or "")
                    group = str(r.get("user_group") or "")
                    budget = {
                        "has_subscription": True,
                        "subscription_id": sid,
                        "limit": limit,
                        "used": used,
                        "remaining": max(0, limit - used),
                        "used_percent": percent,
                        "reset_period": period,
                    }
                    sub_ctx = {
                        "now": now_i,
                        "hour": hour,
                        "weekday": weekday,
                        "scope": "subscriptions",
                        "request_path": "",
                        "model": "",
                        "stream": False,
                        "user": username,
                        "user_id": uid,
                        "username": username,
                        "display_name": str(r.get("user_display") or ""),
                        "group": group,
                        "token_id": None,
                        "token_name": "",
                        "token_used_today": spend,
                        "quota_used_percent": percent,
                        "budget": budget,
                        "subscription_id": sid,
                        "subscription": {
                            "id": sid,
                            "user_id": uid,
                            "amount_total": limit,
                            "amount_used": used,
                            "quota_reset_period": period,
                            "status": 1,
                            "last_reset_at": int(r.get("last_reset_at") or 0),
                            "next_reset_at": int(r.get("next_reset_at") or 0),
                        },
                        "tz_offset": tz,
                    }
                    targets.append(
                        {
                            "ctx": sub_ctx,
                            "target": {"subscription_id": sid, "user_id": uid},
                            "label": "订阅 #%s(%s)" % (sid, username or ("用户 #%s" % uid)),
                        }
                    )
        return targets

    # -- execution (run_mod_now internals) --------------------------------

    async def _execute_mod(self, mod: Dict[str, Any], trigger: str, now: int) -> Tuple[str, str, Dict[str, Any]]:
        kind = str(mod.get("kind") or "")
        if kind == "builtin":
            status, summary, detail = await builtin.run_builtin(
                mod,
                self.db,
                self.settings,
                http_client=self.http_client,
                now=now,
                tz_offset=self._tz_offset(),
            )
            return str(status or "ok"), str(summary or ""), detail if isinstance(detail, dict) else {}
        if kind == "declarative":
            return self._execute_declarative(mod, trigger, now)
        if kind == "javascript":
            return await self._execute_javascript(mod, trigger, now)
        return "error", "未知规则类型: %s" % (kind or "(空)"), {"kind": kind}

    def _execute_declarative(
        self, mod: Dict[str, Any], trigger: str, now: int
    ) -> Tuple[str, str, Dict[str, Any]]:
        scope = str(mod.get("scope") or "request")
        if scope == "request":
            ctx = self._build_sample_ctx(now)
            try:
                matched = declarative.evaluate_when(mod.get("when"), ctx)
            except Exception as exc:
                return "error", "when 条件执行失败: %s" % _short(exc), {"error": str(exc) or exc.__class__.__name__}
            sample_info = {
                "model": ctx["request"].get("model"),
                "user": ctx["user"].get("username"),
                "token": ctx["token"].get("name"),
                "hour": ctx.get("hour"),
                "weekday": ctx.get("weekday"),
                "request_path": ctx.get("request_path"),
                "channel_name": ctx.get("channel_name"),
                "token_used_today": ctx.get("token_used_today"),
                "quota_used_percent": ctx.get("quota_used_percent"),
            }
            if not matched:
                return "ok", "示例请求未命中条件", {"matched": False, "sample": True, "context": sample_info}
            try:
                detail = declarative.apply_request_actions(ctx, mod.get("then") or [])
                self._normalize_route(ctx)
            except Exception as exc:
                return "error", "动作执行失败: %s" % _short(exc), {"matched": True, "sample": True, "error": str(exc)}
            reject = ctx.get("reject") if isinstance(ctx.get("reject"), dict) else None
            if reject is not None:
                summary = "示例请求被拒绝（%s %s）" % (reject.get("status"), reject.get("code"))
            elif detail["count"]:
                summary = "示例请求命中，执行 %d 个动作" % detail["count"]
            else:
                summary = "示例请求命中条件（未定义动作）"
            out = {
                "matched": True,
                "sample": True,
                "context": sample_info,
                "applied": detail["applied"],
                "reject": reject,
                "route": _safe_json(ctx.get("route"), {}),
                "upstream_headers": _safe_json(ctx.get("upstream_headers"), {}),
                "model": ctx["body"].get("model"),
                "usage_multiplier": ctx.get("usage_multiplier"),
            }
            return "ok", summary, out

        then_actions = mod.get("then") or []
        enable_action = {"tokens": "token.enable", "channels": "channel.enable"}.get(scope)
        include_disabled = bool(enable_action) and any(
            isinstance(action, dict) and action.get("type") == enable_action for action in then_actions
        )
        try:
            targets = self._scope_targets(scope, now, include_disabled=include_disabled)
        except Exception as exc:
            logger.exception("failed to build scope targets (%s)", scope)
            return "error", "构建 %s 评估上下文失败: %s" % (scope, _short(exc)), {"error": str(exc), "scope": scope}
        tz = self._tz_offset()
        evaluated = 0
        matched_count = 0
        actions_applied: List[Dict[str, Any]] = []
        errors: List[Dict[str, Any]] = []
        hits: List[str] = []
        for target_entry in targets:
            evaluated += 1
            tctx = target_entry["ctx"]
            target = target_entry["target"]
            label = target_entry.get("label") or ""
            try:
                hit = declarative.evaluate_when(mod.get("when"), tctx)
            except Exception as exc:
                errors.append({"target": label, "error": _short(exc), "stage": "when"})
                continue
            if not hit:
                continue
            matched_count += 1
            try:
                applied = declarative.apply_scheduled_actions(
                    self.db, mod.get("then") or [], target, int(now), tz
                )
            except Exception as exc:
                logger.exception("scheduled action failed for mod %s target %s", mod.get("id"), label)
                errors.append({"target": label, "error": _short(exc), "stage": "action"})
                continue
            hits.append(label)
            for item in applied:
                rec = dict(item)
                rec["target"] = label
                actions_applied.append(rec)
        if include_disabled:
            unit = {"tokens": "个令牌", "channels": "个渠道"}.get(scope, "个对象")
        else:
            unit = {"tokens": "个启用令牌", "channels": "个启用渠道", "subscriptions": "个有效订阅"}.get(
                scope, "个对象"
            )
        if errors:
            status = "error"
            summary = "评估 %d %s，命中 %d 个，%d 个目标执行失败: %s" % (
                evaluated, unit, matched_count, len(errors), errors[0].get("error") or ""
            )
        else:
            status = "ok"
            summary = "评估 %d %s，命中 %d 个，执行 %d 个动作" % (
                evaluated, unit, matched_count, len(actions_applied)
            )
        detail = {
            "scope": scope,
            "evaluated": evaluated,
            "matched": matched_count,
            "actions": actions_applied,
            "errors": errors,
            "targets": hits,
        }
        return status, summary, detail

    async def _execute_javascript(
        self, mod: Dict[str, Any], trigger: str, now: int
    ) -> Tuple[str, str, Dict[str, Any]]:
        mode = "manual"
        trig = str(trigger or "manual").lower()
        if trig == "schedule":
            mode = "schedule"
        elif trig == "request":
            mode = "request"
        mod_trigger = str(mod.get("trigger") or "request").lower()
        if mode == "schedule":
            return await self._js_schedule(mod, now)
        if mode == "request":
            return await self._js_sample_request(mod, now)
        # manual: follow the mod's own trigger semantics for a trial run
        schedule_part: Optional[Tuple[str, str, Dict[str, Any]]] = None
        request_part: Optional[Tuple[str, str, Dict[str, Any]]] = None
        if mod_trigger in ("schedule", "both"):
            schedule_part = await self._js_schedule(mod, now)
        if mod_trigger in ("request", "both"):
            request_part = await self._js_sample_request(mod, now)
        if schedule_part is None and request_part is None:
            return "skipped", "规则未定义可试运行的钩子", {"missing": True}
        if schedule_part is None:
            return request_part  # type: ignore[return-value]
        if request_part is None:
            return schedule_part
        s_status, s_summary, s_detail = schedule_part
        r_status, r_summary, r_detail = request_part
        s_missing = bool(s_detail.get("missing"))
        r_missing = bool(r_detail.get("missing"))
        if s_status == "error":
            return "error", s_summary, {"schedule": s_detail, "request": r_detail}
        if r_status == "error":
            return "error", r_summary, {"schedule": s_detail, "request": r_detail}
        if s_missing and r_missing:
            return "skipped", "JS 脚本未定义 onSchedule 或请求钩子", {"schedule": s_detail, "request": r_detail}
        if s_missing:
            return "ok", r_summary, {"schedule": s_detail, "request": r_detail}
        if r_missing:
            return "ok", s_summary, {"schedule": s_detail, "request": r_detail}
        summaries = [s for s in (s_summary, r_summary) if s]
        return "ok", _truncate("；".join(summaries), 500), {"schedule": s_detail, "request": r_detail}

    async def _js_schedule(self, mod: Dict[str, Any], now: int) -> Tuple[str, str, Dict[str, Any]]:
        now_i = int(now)
        js_ctx = {"now": now_i, "mod": safe_mod_info(mod)}
        started = time.perf_counter()
        res = self._invoke_js(mod, "onSchedule", js_ctx, now=now_i)
        duration = _elapsed_ms(started)
        if res.get("missing"):
            return (
                "skipped",
                "JS 脚本未定义 onSchedule 钩子",
                {"hook": "onSchedule", "missing": True, "duration_ms": duration},
            )
        if not res.get("ok"):
            msg = res.get("error") or "JS 执行失败"
            return (
                "error",
                "onSchedule 执行失败: %s" % _truncate(msg, 300),
                {
                    "hook": "onSchedule",
                    "error": msg,
                    "error_type": res.get("error_type") or "runtime",
                    "logs": (res.get("logs") or [])[:20],
                    "applied": res.get("applied") or [],
                    "duration_ms": duration,
                },
            )
        ret = res.get("ret")
        detail: Dict[str, Any] = {
            "hook": "onSchedule",
            "logs": (res.get("logs") or [])[:50],
            "applied": res.get("applied") or [],
            "duration_ms": duration,
        }
        summary = "onSchedule 执行完成"
        if res.get("has_ret") and ret is not None:
            if isinstance(ret, dict):
                raw_summary = ret.get("summary")
                if isinstance(raw_summary, str) and raw_summary.strip():
                    summary = raw_summary.strip()
                elif raw_summary is not None:
                    summary = _short(raw_summary)
                else:
                    summary = _short(ret)
                if isinstance(ret.get("detail"), dict):
                    detail["result"] = _safe_json(ret["detail"], {})
                else:
                    detail["result"] = _safe_json(ret, {})
            else:
                summary = _short(ret)
        return "ok", _truncate(summary, 500) or "onSchedule 执行完成", detail

    def _merge_usage_multiplier_ctx(self, ctx: Dict[str, Any]) -> None:
        mult = self._sanitize_multiplier(ctx.get("usage_multiplier", 1.0))
        ctx["usage_multiplier"] = mult if mult is not None else 1.0

    async def _js_sample_request(self, mod: Dict[str, Any], now: int) -> Tuple[str, str, Dict[str, Any]]:
        """Trial-run JS request hooks on a synthetic sample context."""
        now_i = int(now)
        ctx = self._build_sample_ctx(now_i)
        steps: List[Dict[str, Any]] = []
        logs: List[str] = []
        applied: List[Dict[str, Any]] = []
        started = time.perf_counter()

        def _collect(res: Dict[str, Any]) -> None:
            logs.extend(res.get("logs") or [])
            applied.extend(res.get("applied") or [])

        def _fail(hook: str, res: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
            msg = res.get("error") or "JS 执行失败"
            return (
                "error",
                "%s 执行失败: %s" % (hook, _truncate(msg, 300)),
                {
                    "sample": True,
                    "steps": steps,
                    "failed_hook": hook,
                    "error": msg,
                    "error_type": res.get("error_type") or "runtime",
                    "logs": logs[:50],
                    "applied": applied,
                    "duration_ms": _elapsed_ms(started),
                },
            )

        # onRequest
        res = self._invoke_js(mod, "onRequest", self._js_ctx_payload(ctx, mod), now=now_i)
        _collect(res)
        if res.get("missing"):
            steps.append({"hook": "onRequest", "status": "missing"})
        elif not res.get("ok"):
            return _fail("onRequest", res)
        else:
            self._merge_js_ctx(ctx, res.get("ctx"))
            if res.get("has_ret"):
                self._apply_onrequest_ret(ctx, res.get("ret"))
            self._normalize_route(ctx)
            steps.append({"hook": "onRequest", "status": "ok"})

        if isinstance(ctx.get("reject"), dict):
            rej = ctx["reject"]
            return (
                "ok",
                "示例请求被拒绝（%s %s）" % (rej.get("status"), rej.get("code")),
                {
                    "sample": True,
                    "steps": steps,
                    "logs": logs[:50],
                    "applied": applied,
                    "reject": rej,
                    "route": _safe_json(ctx.get("route"), {}),
                    "model": ctx["body"].get("model"),
                    "usage_multiplier": ctx.get("usage_multiplier"),
                    "duration_ms": _elapsed_ms(started),
                },
            )

        # onRoute
        try:
            channel_rows = self.db.query("SELECT * FROM channels WHERE status=1 ORDER BY id")
        except Exception:
            channel_rows = []
        candidates = [safe_channel(r) for r in channel_rows]
        route_order = [_candidate_id(c) for c in candidates]
        res = self._invoke_js(
            mod,
            "onRoute",
            self._js_ctx_payload(ctx, mod),
            channels=[_sanitize_candidate(c) for c in candidates],
            now=now_i,
        )
        _collect(res)
        if res.get("missing"):
            steps.append({"hook": "onRoute", "status": "missing"})
        elif not res.get("ok"):
            return _fail("onRoute", res)
        else:
            self._merge_js_ctx(ctx, res.get("ctx"))
            ret = res.get("ret")
            if res.get("has_ret") and ret is not None:
                if not isinstance(ret, list):
                    return (
                        "error",
                        "onRoute 返回值无效: 必须返回渠道 id 数组或渠道对象数组（或 undefined 保持当前顺序）",
                        {
                            "sample": True,
                            "steps": steps,
                            "failed_hook": "onRoute",
                            "error": "invalid onRoute return value",
                            "logs": logs[:50],
                            "applied": applied,
                            "duration_ms": _elapsed_ms(started),
                        },
                    )
                ordered = _apply_channel_order(candidates, ret)
                route_order = [_candidate_id(c) for c in ordered]
            steps.append({"hook": "onRoute", "status": "ok", "route_order": route_order})

        # onResponse (sample usage)
        sample_usage = {
            "prompt_tokens": 1000,
            "completion_tokens": 200,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        }
        ctx["usage"] = dict(sample_usage)
        res = self._invoke_js(
            mod,
            "onResponse",
            self._js_ctx_payload(ctx, mod),
            resp={"status": 200, "usage": dict(sample_usage)},
            now=now_i,
        )
        _collect(res)
        if res.get("missing"):
            steps.append({"hook": "onResponse", "status": "missing"})
        elif not res.get("ok"):
            return _fail("onResponse", res)
        else:
            self._merge_js_ctx(ctx, res.get("ctx"))
            if res.get("has_ret"):
                self._apply_usage_ret(ctx, res.get("ret"))
            steps.append({"hook": "onResponse", "status": "ok"})

        # onUsage
        res = self._invoke_js(
            mod,
            "onUsage",
            self._js_ctx_payload(ctx, mod),
            usage=dict(ctx.get("usage") or {}),
            now=now_i,
        )
        _collect(res)
        if res.get("missing"):
            steps.append({"hook": "onUsage", "status": "missing"})
        elif not res.get("ok"):
            return _fail("onUsage", res)
        else:
            self._merge_js_ctx(ctx, res.get("ctx"))
            if res.get("has_ret"):
                self._apply_usage_ret(ctx, res.get("ret"))
            steps.append({"hook": "onUsage", "status": "ok"})

        try:
            usage = ctx.get("usage")
            if isinstance(usage, dict):
                for key in USAGE_KEYS:
                    if key in usage and not isinstance(usage.get(key), bool) and usage.get(key) is not None:
                        try:
                            f = float(usage.get(key))
                            if math.isfinite(f):
                                usage[key] = max(0, int(round(f)))
                        except (TypeError, ValueError, OverflowError):
                            pass
        except Exception:
            pass
        self._merge_usage_multiplier_ctx(ctx)

        ran = [s["hook"] for s in steps if s.get("status") == "ok"]
        duration = _elapsed_ms(started)
        if not ran:
            return (
                "skipped",
                "JS 脚本未定义请求钩子（onRequest/onRoute/onResponse/onUsage）",
                {"sample": True, "missing": True, "steps": steps, "duration_ms": duration},
            )
        detail = {
            "sample": True,
            "steps": steps,
            "logs": logs[:50],
            "applied": applied,
            "reject": ctx.get("reject"),
            "route": _safe_json(ctx.get("route"), {}),
            "route_order": route_order,
            "model": ctx["body"].get("model"),
            "usage": _safe_json(ctx.get("usage"), {}),
            "usage_multiplier": ctx.get("usage_multiplier"),
            "duration_ms": duration,
        }
        return "ok", "示例请求试运行完成（%s）" % "、".join(ran), detail

    # -- public: run now -------------------------------------------------

    async def run_mod_now(self, mod_id: int, trigger: str = "manual", now: Optional[int] = None) -> Dict[str, Any]:
        """Execute a mod immediately (manual / schedule share this path).

        Never raises: returns ``{"status": "ok|skipped|error", "summary": str,
        "detail": dict, "duration_ms": int, "run_id": int, "mod_id": int}`` and
        always records a ``mod_runs`` row for existing mods.
        """
        started = time.perf_counter()
        now_i = int(now) if now is not None else now_ts()
        trigger_s = str(trigger or "manual")[:32]
        try:
            mid = int(mod_id)
        except (TypeError, ValueError, OverflowError):
            return {
                "status": "error",
                "summary": "规则 id 无效",
                "detail": {"mod_id": mod_id},
                "duration_ms": 0,
                "run_id": 0,
                "mod_id": 0,
            }
        try:
            async with self._get_run_lock():
                return await self._run_mod_locked(mid, trigger_s, now_i, started)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("run_mod_now failed for mod %s", mid)
            duration = _elapsed_ms(started)
            msg = str(exc) or exc.__class__.__name__
            summary = _truncate("规则执行失败: %s" % msg, 300)
            run_id = self._record_run(mid, trigger_s, "error", summary, {"error": msg}, duration, now_i)
            return {
                "status": "error",
                "summary": summary,
                "detail": {"error": msg},
                "duration_ms": duration,
                "run_id": run_id,
                "mod_id": mid,
            }

    async def _run_mod_locked(
        self, mid: int, trigger_s: str, now_i: int, started: float
    ) -> Dict[str, Any]:
        row = self.db.query_one("SELECT * FROM mods WHERE id=?", (mid,))
        if row is None:
            return {
                "status": "error",
                "summary": "规则不存在",
                "detail": {"mod_id": mid},
                "duration_ms": _elapsed_ms(started),
                "run_id": 0,
                "mod_id": mid,
            }
        mod = _row_to_mod(row)
        if not int(mod.get("enabled") or 0):
            duration = _elapsed_ms(started)
            summary = "规则已停用，跳过执行"
            run_id = self._record_run(mid, trigger_s, "skipped", summary, {"reason": "disabled"}, duration, now_i)
            return {
                "status": "skipped",
                "summary": summary,
                "detail": {"reason": "disabled"},
                "duration_ms": duration,
                "run_id": run_id,
                "mod_id": mid,
            }
        try:
            status, summary, detail = await self._execute_mod(mod, trigger_s, now_i)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("mod %s (%s) execution failed", mid, mod.get("builtin_key") or mod.get("kind"))
            msg = str(exc) or exc.__class__.__name__
            status = "error"
            summary = "规则执行失败: %s" % msg
            detail = {"error": msg, "error_type": exc.__class__.__name__}
        if status not in ("ok", "skipped", "error"):
            status = "error"
        summary_t = _truncate(str(summary or ""), 500) or ("执行完成" if status == "ok" else status)
        detail_d = _safe_json(detail if isinstance(detail, dict) else {"value": detail}, {})
        if not isinstance(detail_d, dict):
            detail_d = {"value": detail_d}
        duration = _elapsed_ms(started)
        run_id = self._record_run(mid, trigger_s, status, summary_t, detail_d, duration, now_i)
        return {
            "status": status,
            "summary": summary_t,
            "detail": detail_d,
            "duration_ms": duration,
            "run_id": run_id,
            "mod_id": mid,
        }
