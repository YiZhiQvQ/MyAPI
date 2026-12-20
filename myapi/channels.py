"""Channel routing: compatibility filtering, weighted ordering and circuit breaker.

Public surface used by :mod:`myapi.relay` and the admin layer:

* :func:`select_candidates` -- all eligible channels for a model/endpoint in
  attempt order (forced channel first, priority desc, weighted within equal
  priority).
* :func:`record_channel_failure` / :func:`record_channel_success` -- maintain
  ``failure_count`` / ``last_error`` / ``auto_banned_until`` / ``last_used_at``.
* :func:`get_channel_for_id`, :func:`resolve_channel_ref`,
  :func:`resolve_upstream_model`, and the ``parse_*`` helpers.
"""

from __future__ import annotations

import json
import logging
import random
import re
from collections.abc import Mapping
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from . import defaults
from .db import get_int_option
from .providers import ProviderError, get_provider, normalize_endpoint
from .timeutil import now_ts

logger = logging.getLogger("myapi.channels")


# ---------------------------------------------------------------------------
# Parsing helpers (tolerant of raw DB text or already-decoded dicts)
# ---------------------------------------------------------------------------

def _field(channel: Any, name: str, default: Any = None) -> Any:
    if isinstance(channel, Mapping):
        value = channel.get(name, default)
        return default if value is None else value
    return default


def parse_channel_models(channel_or_raw: Any) -> List[str]:
    """Return the channel's public model list (supports ``"*"``)."""
    raw = channel_or_raw.get("models") if isinstance(channel_or_raw, Mapping) else channel_or_raw
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        parts = [str(item).strip() for item in raw]
    else:
        text = str(raw).strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    parts = [str(item).strip() for item in parsed]
                else:
                    parts = [text]
            except (ValueError, TypeError):
                parts = re.split(r"[,\n]+", text)
        else:
            parts = re.split(r"[,\n]+", text)
    out: List[str] = []
    for part in parts:
        item = str(part).strip()
        if item and item not in out:
            out.append(item)
    return out


def parse_model_mapping(channel_or_raw: Any) -> Dict[str, str]:
    """Return ``{public_model: upstream_model}`` from a channel row or mapping."""
    raw = channel_or_raw.get("model_mapping") if isinstance(channel_or_raw, Mapping) else channel_or_raw
    data: Any = {}
    if isinstance(raw, Mapping):
        data = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = {}
        if isinstance(parsed, dict):
            data = parsed
    out: Dict[str, str] = {}
    if isinstance(data, Mapping):
        for key, value in data.items():
            name = str(key).strip()
            if not name or value is None:
                continue
            mapped = str(value).strip()
            if mapped:
                out[name] = mapped
    return out


def parse_channel_config(channel_or_raw: Any) -> Dict[str, Any]:
    raw = channel_or_raw.get("config") if isinstance(channel_or_raw, Mapping) else channel_or_raw
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _to_priority(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


# ---------------------------------------------------------------------------
# Channel lookups
# ---------------------------------------------------------------------------

def get_channel_for_id(db: Any, channel_id: Any) -> Optional[Dict[str, Any]]:
    """Fetch one channel row by id (``None`` when absent/invalid)."""
    try:
        cid = int(channel_id)
    except (TypeError, ValueError, OverflowError):
        return None
    return db.query_one("SELECT * FROM channels WHERE id=?", (cid,))


def get_channel_by_id(db: Any, channel_id: Any) -> Optional[Dict[str, Any]]:
    return get_channel_for_id(db, channel_id)


def get_channel_by_name(db: Any, name: Any) -> Optional[Dict[str, Any]]:
    text = str(name or "").strip()
    if not text:
        return None
    row = db.query_one("SELECT * FROM channels WHERE name=?", (text,))
    if row is None:
        row = db.query_one("SELECT * FROM channels WHERE name=? COLLATE NOCASE LIMIT 1", (text,))
    return row


def _split_ref(ref: Any) -> Tuple[Optional[int], Optional[str]]:
    """Split a channel reference into ``(id, name)`` candidates."""
    if ref is None or isinstance(ref, bool):
        return None, None
    if isinstance(ref, Mapping):
        for key in ("channel", "id", "name", "channel_id", "channel_name"):
            if key in ref and ref[key] is not None:
                inner_id, inner_name = _split_ref(ref[key])
                if inner_id is not None or inner_name is not None:
                    return inner_id, inner_name
        return None, None
    if isinstance(ref, int):
        return ref, None
    if isinstance(ref, float):
        if ref.is_integer():
            return int(ref), None
        return None, str(ref)
    text = str(ref).strip()
    if not text:
        return None, None
    if re.fullmatch(r"\d+", text):
        return int(text), text
    return None, text


def resolve_channel_ref(db: Any, ref: Any) -> Optional[Dict[str, Any]]:
    """Resolve a channel name / id / dict reference to a DB row."""
    if isinstance(ref, Mapping) and "provider" in ref and "models" in ref and "id" in ref:
        return dict(ref)
    channel_id, name = _split_ref(ref)
    if channel_id is not None:
        row = get_channel_for_id(db, channel_id)
        if row is not None:
            return row
    if name is not None:
        row = get_channel_by_name(db, name)
        if row is not None:
            return row
        if re.fullmatch(r"\d+", name):
            return get_channel_for_id(db, int(name))
    return None


# ---------------------------------------------------------------------------
# Compatibility checks
# ---------------------------------------------------------------------------

def channel_supports_model(channel: Any, model: Any) -> bool:
    if not isinstance(model, str) or not model:
        return False
    models = parse_channel_models(channel)
    return "*" in models or model in models


def channel_supports_endpoint(channel: Any, endpoint: Any) -> bool:
    try:
        provider = get_provider(_field(channel, "provider", ""))
    except ProviderError:
        return False
    return provider.supports_endpoint(endpoint)


def get_channel_provider(channel: Any) -> Any:
    """Return the Provider instance for a channel row (raises ProviderError)."""
    return get_provider(_field(channel, "provider", ""))


def is_channel_eligible(channel: Any, now: Optional[int] = None) -> bool:
    """Enabled and not serving an auto-ban cooldown."""
    if not isinstance(channel, Mapping):
        return False
    if _to_priority(channel.get("status"), 0) != 1:
        return False
    current = int(now) if now is not None else now_ts()
    until = _to_priority(channel.get("auto_banned_until"), 0)
    return not (until > current)


def resolve_upstream_model(channel: Any, model: str) -> str:
    """Map a public model through ``channel.model_mapping`` via the provider."""
    mapping = parse_model_mapping(channel)
    try:
        provider = get_channel_provider(channel)
    except ProviderError:
        return mapping.get(model, model) or model
    try:
        mapped = provider.map_model(model, mapping)
    except Exception:
        mapped = mapping.get(model, model)
    return mapped or model


# ---------------------------------------------------------------------------
# Route directives written by mods into ctx["route"]
# ---------------------------------------------------------------------------

def _route(ctx: Any) -> Mapping[str, Any]:
    if isinstance(ctx, Mapping):
        route = ctx.get("route")
        if isinstance(route, Mapping):
            return route
    return {}


def get_force_channel(ctx: Any) -> Any:
    route = _route(ctx)
    ref = route.get("force_channel")
    if isinstance(ref, Mapping):
        ref = ref.get("channel", ref.get("id", ref.get("name")))
    if ref is None or ref == "":
        return None
    return ref


def get_priority_replace(ctx: Any) -> Any:
    return _route(ctx).get("priority_replace")


def get_retry_with(ctx: Any) -> Any:
    """Return the ``on_error.retry_with`` target from any tolerated location."""
    route = _route(ctx)
    candidates: List[Any] = []
    for key in ("retry_with", "on_error_retry_with", "on_error_retry_with_channel"):
        if route.get(key) is not None:
            candidates.append(route.get(key))
    on_error = route.get("on_error")
    if isinstance(on_error, Mapping):
        candidates.append(on_error.get("retry_with"))
    elif on_error is not None and not isinstance(on_error, Mapping):
        candidates.append(on_error)
    if isinstance(ctx, Mapping):
        for key in ("retry_with", "on_error_retry_with"):
            if ctx.get(key) is not None:
                candidates.append(ctx.get(key))
        ctx_on_error = ctx.get("on_error")
        if isinstance(ctx_on_error, Mapping):
            candidates.append(ctx_on_error.get("retry_with"))
    for ref in candidates:
        if isinstance(ref, Mapping):
            ref = ref.get("channel", ref.get("id", ref.get("name")))
        if ref is not None and ref != "":
            return ref
    return None


def parse_priority_replace(raw: Any) -> Dict[str, int]:
    """Normalize the various ``priority_replace`` shapes to ``{ref: priority}``.

    Accepted: ``{"MiniMax": 5}``, ``{"MiniMax": 5, "3": 5}``,
    ``[{"channel": "MiniMax", "priority": 5}]``, ``{"channel": ..., "priority": ...}``
    and ``[["MiniMax", 5]]``.
    """
    result: Dict[str, int] = {}
    if raw is None:
        return result

    def add(ref: Any, priority: Any) -> None:
        if ref is None or isinstance(ref, bool) or priority is None or isinstance(priority, bool):
            return
        try:
            value = int(priority)
        except (TypeError, ValueError, OverflowError):
            return
        if isinstance(ref, Mapping):
            ref = ref.get("channel", ref.get("id", ref.get("name")))
        key = str(ref).strip() if ref is not None else ""
        if key:
            result[key] = value

    if isinstance(raw, Mapping):
        if "priority" in raw and any(key in raw for key in ("channel", "id", "name", "channel_id", "channel_name")):
            add(raw.get("channel", raw.get("channel_id", raw.get("channel_name", raw.get("id", raw.get("name"))))), raw.get("priority"))
            return result
        for ref, value in raw.items():
            if isinstance(value, Mapping):
                add(ref, value.get("priority"))
            elif isinstance(value, (list, tuple)) and len(value) == 1:
                add(ref, value[0])
            else:
                add(ref, value)
        return result
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, Mapping):
                if "priority" in item:
                    add(item.get("channel", item.get("channel_id", item.get("id", item.get("name")))), item.get("priority"))
                elif len(item) == 1:
                    ref, value = next(iter(item.items()))
                    add(ref, value)
            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                add(item[0], item[1])
        return result
    return result


def _effective_priority(channel: Mapping[str, Any], priority_map: Mapping[str, int]) -> int:
    base = _to_priority(channel.get("priority"), 0)
    if not priority_map:
        return base
    cid = channel.get("id")
    name = channel.get("name")
    key_id = str(cid) if cid is not None else ""
    if key_id and key_id in priority_map:
        return priority_map[key_id]
    if isinstance(name, str) and name in priority_map:
        return priority_map[name]
    return base


# ---------------------------------------------------------------------------
# Weighted ordering
# ---------------------------------------------------------------------------

def _weighted_order(group: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Weighted sampling without replacement within one priority group.

    When every weight is 0 the deterministic order (id ascending) is kept.
    Channels with weight 0 are only placed after weighted ones.
    """
    if len(group) <= 1:
        return list(group)
    weights: List[int] = []
    for channel in group:
        weight = _to_priority(channel.get("weight"), 0)
        weights.append(weight if weight > 0 else 0)
    if sum(weights) <= 0:
        return sorted(group, key=lambda item: _to_priority(item.get("id"), 0))
    remaining = list(zip(group, weights))
    ordered: List[Dict[str, Any]] = []
    while remaining:
        total = sum(weight for _, weight in remaining)
        if total <= 0:
            ordered.extend(channel for channel, _ in remaining)
            break
        target = random.random() * total
        cumulative = 0.0
        chosen = len(remaining) - 1
        for index, (_, weight) in enumerate(remaining):
            cumulative += weight
            if target < cumulative:
                chosen = index
                break
        channel, _ = remaining.pop(chosen)
        ordered.append(channel)
    return ordered


# ---------------------------------------------------------------------------
# Candidate selection
# ---------------------------------------------------------------------------

def _ctx_now(ctx: Any) -> int:
    if isinstance(ctx, Mapping):
        raw = ctx.get("now")
        if raw is not None and not isinstance(raw, bool):
            try:
                return int(raw)
            except (TypeError, ValueError, OverflowError):
                pass
    return now_ts()


def select_candidates(
    db: Any,
    settings: Any,
    model: str,
    endpoint: Any,
    ctx: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Return every compatible, enabled, non-banned channel in attempt order.

    Filtering:

    * ``channels.status == 1``;
    * model listed in ``channels.models`` (or ``*``);
    * provider supports the endpoint (``/v1/messages`` / ``anthropic`` or
      ``/v1/chat/completions`` / ``openai``);
    * ``auto_banned_until <= now`` (an expired cooldown makes it eligible again).

    Ordering:

    * ``ctx["route"]["force_channel"]`` (name or id) is moved to the very front
      as long as it is eligible and compatible -- even if its priority is low;
    * otherwise effective priority (``priority_replace`` overrides
      ``channels.priority``) descending;
    * within the same effective priority, weighted random sampling without
      replacement (``weight == 0`` everywhere keeps id order);
    * id ascending as the deterministic tie-break.
    """
    try:
        endpoint_kind = normalize_endpoint(endpoint)
    except ProviderError:
        return []
    if not isinstance(model, str) or not model:
        return []
    context: Mapping[str, Any] = ctx if isinstance(ctx, Mapping) else {}
    current = _ctx_now(context)

    rows = db.query("SELECT * FROM channels WHERE status=1 ORDER BY priority DESC, id ASC")
    compatible: List[Dict[str, Any]] = []
    for row in rows:
        try:
            if not channel_supports_model(row, model):
                continue
            if not channel_supports_endpoint(row, endpoint_kind):
                continue
            if not is_channel_eligible(row, current):
                continue
        except Exception:
            logger.exception("skip channel id=%s during selection", row.get("id"))
            continue
        compatible.append(row)
    if not compatible:
        return []

    priority_map = parse_priority_replace(get_priority_replace(context))
    compatible.sort(
        key=lambda item: (
            -_effective_priority(item, priority_map),
            _to_priority(item.get("id"), 0),
        )
    )

    ordered: List[Dict[str, Any]] = []
    index = 0
    while index < len(compatible):
        priority = _effective_priority(compatible[index], priority_map)
        end = index + 1
        while end < len(compatible) and _effective_priority(compatible[end], priority_map) == priority:
            end += 1
        ordered.extend(_weighted_order(compatible[index:end]))
        index = end

    force_ref = get_force_channel(context)
    if force_ref is not None:
        forced = None
        target_id, target_name = _split_ref(force_ref)
        for channel in ordered:
            cid = _to_priority(channel.get("id"), -1)
            cname = str(channel.get("name") or "")
            if target_id is not None and cid == target_id:
                forced = channel
                break
            if target_name is not None and cname == target_name:
                forced = channel
                break
        if forced is None and target_name is not None:
            # Case-insensitive name fallback (still only within compatible rows).
            for channel in ordered:
                if str(channel.get("name") or "").lower() == target_name.lower():
                    forced = channel
                    break
        if forced is not None:
            forced_id = _to_priority(forced.get("id"), -1)
            ordered = [forced] + [
                channel for channel in ordered if _to_priority(channel.get("id"), -2) != forced_id
            ]

    return ordered


def promote_retry_with(
    candidates: Sequence[Dict[str, Any]],
    retry_with: Any,
    tried_ids: Optional[Iterable[Any]] = None,
) -> List[Dict[str, Any]]:
    """Move the ``retry_with`` target to the front of the remaining candidates."""
    items = list(candidates)
    if retry_with is None or not items:
        return items
    target_id, target_name = _split_ref(retry_with)
    target = None
    if target_id is not None:
        for channel in items:
            if _to_priority(channel.get("id"), -1) == target_id:
                target = channel
                break
    if target is None and target_name is not None:
        for channel in items:
            if str(channel.get("name") or "").lower() == target_name.lower():
                target = channel
                break
    if target is None:
        return items
    target_id_int = _to_priority(target.get("id"), -1)
    if tried_ids is not None:
        tried = set()
        for item in tried_ids:
            try:
                tried.add(int(item))
            except (TypeError, ValueError):
                continue
        if target_id_int in tried:
            return items
    return [target] + [
        channel for channel in items if _to_priority(channel.get("id"), -2) != target_id_int
    ]


# ---------------------------------------------------------------------------
# Circuit breaker
# ---------------------------------------------------------------------------

def _setting_int(settings: Any, attr: str, default: int) -> int:
    if settings is not None:
        raw = getattr(settings, attr, None)
        if raw is not None and not isinstance(raw, bool):
            try:
                return int(raw)
            except (TypeError, ValueError, OverflowError):
                pass
    return int(default)


def get_auto_ban_config(db: Any, settings: Any = None) -> Tuple[int, int]:
    """Return ``(threshold, cooldown_seconds)`` (DB options first)."""
    threshold_default = _setting_int(settings, "auto_ban_threshold", defaults.DEFAULT_AUTO_BAN_THRESHOLD)
    cooldown_default = _setting_int(settings, "auto_ban_cooldown", defaults.DEFAULT_AUTO_BAN_COOLDOWN)
    threshold = get_int_option(db, "routing.auto_ban_threshold", threshold_default)
    cooldown = get_int_option(db, "routing.auto_ban_cooldown_sec", cooldown_default)
    return max(0, threshold), max(0, cooldown)


def _failure_text(error: Any) -> str:
    if isinstance(error, BaseException):
        text = str(error).strip()
        text = ("%s: %s" % (type(error).__name__, text)) if text else type(error).__name__
    else:
        text = str(error or "").strip()
    return text[:500]


def record_channel_failure(
    db: Any,
    settings: Any,
    channel: Any,
    error: Any,
    now: Optional[int] = None,
) -> Dict[str, Any]:
    """Increment a channel's consecutive failure count and maybe auto-ban it.

    ``failure_count`` always increments; ``auto_banned_until`` is set to
    ``now + cooldown`` once ``failure_count >= threshold`` **and** the channel
    has ``auto_ban`` enabled.  Returns the resulting state.
    """
    current = int(now) if now is not None else now_ts()
    channel_id: Optional[int] = None
    if isinstance(channel, Mapping):
        raw_id = channel.get("id")
    else:
        raw_id = channel
    try:
        channel_id = int(raw_id)
    except (TypeError, ValueError, OverflowError):
        channel_id = None
    threshold, cooldown = get_auto_ban_config(db, settings)
    error_text = _failure_text(error)
    result: Dict[str, Any] = {
        "channel_id": channel_id,
        "failure_count": 0,
        "auto_banned_until": 0,
        "auto_banned": False,
        "threshold": threshold,
        "cooldown": cooldown,
        "last_error": error_text,
        "banned_now": False,
    }
    if channel_id is None:
        return result
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT id, auto_ban, failure_count, auto_banned_until FROM channels WHERE id=?",
            (channel_id,),
        ).fetchone()
        if row is None:
            return result
        count = int(row["failure_count"] or 0) + 1
        until = int(row["auto_banned_until"] or 0)
        auto_ban = bool(row["auto_ban"])
        if auto_ban and threshold > 0 and count >= threshold:
            until = current + cooldown
        conn.execute(
            "UPDATE channels SET failure_count=?, last_error=?, auto_banned_until=? WHERE id=?",
            (count, error_text, until, channel_id),
        )
    banned = until > current
    result.update(
        {
            "failure_count": count,
            "auto_banned_until": until,
            "auto_banned": banned,
            "banned_now": bool(banned and until == current + cooldown and auto_ban),
        }
    )
    return result


def record_channel_success(db: Any, channel_id: Any, now: Optional[int] = None) -> Dict[str, Any]:
    """Reset consecutive failures / ban state and record ``last_used_at``."""
    current = int(now) if now is not None else now_ts()
    try:
        cid = int(channel_id)
    except (TypeError, ValueError, OverflowError):
        return {
            "channel_id": channel_id,
            "failure_count": 0,
            "auto_banned_until": 0,
            "last_used_at": current,
            "updated": False,
        }
    updated = db.execute_rowcount(
        "UPDATE channels SET failure_count=0, auto_banned_until=0, last_error='', last_used_at=? WHERE id=?",
        (current, cid),
    )
    return {
        "channel_id": cid,
        "failure_count": 0,
        "auto_banned_until": 0,
        "last_used_at": current,
        "updated": bool(updated),
    }


__all__ = [
    "parse_channel_models",
    "parse_model_mapping",
    "parse_channel_config",
    "get_channel_for_id",
    "get_channel_by_id",
    "get_channel_by_name",
    "resolve_channel_ref",
    "channel_supports_model",
    "channel_supports_endpoint",
    "get_channel_provider",
    "is_channel_eligible",
    "resolve_upstream_model",
    "get_force_channel",
    "get_priority_replace",
    "get_retry_with",
    "parse_priority_replace",
    "select_candidates",
    "promote_retry_with",
    "get_auto_ban_config",
    "record_channel_failure",
    "record_channel_success",
]
