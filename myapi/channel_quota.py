"""Upstream channel quota probes for the dashboard & channel cards (v1.4.5).

Supported providers:

* ``deepseek`` — ``GET {base}/user/balance`` -> remaining CNY account balance.
* ``minimax``  — weekly token-plan **remaining** percent (100 minus
  ``current_weekly_used_percent``) via the same quota endpoint the MiniMax
  demotion rule uses.
* everything else (custom/generic providers) is not queryable -> ``暂无``.

The admin UI must never block on upstream probes: ``get_channel_quotas`` runs
all eligible probes concurrently with a short timeout, caches results briefly
(``CACHE_TTL_SECONDS``), and converts every failure into an ``available=False``
item whose ``display`` is ``暂无`` (the error detail is a short, sanitized
string — keys and upstream bodies are never returned).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from .db import Database, get_option
from .mods.builtin import (
    DEFAULT_MINIMAX_CONFIG,
    MINIMAX_REMAINS_PATH,
    _extract_used_percent,
    _resolve_quota_url,
)

logger = logging.getLogger("myapi.channel_quota")

CACHE_TTL_SECONDS = 60
PROBE_TIMEOUT_SECONDS = 6.0
DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_BALANCE_PATH = "/user/balance"
UNAVAILABLE_DISPLAY = "暂无"
SUPPORTED_PROVIDERS = ("deepseek", "minimax")

_cache: Dict[str, Dict[str, Any]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    """Drop all cached probe results (used by tests and manual refresh)."""
    with _cache_lock:
        _cache.clear()


def _valid_http_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url))
    except Exception:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _parse_json_obj(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except (ValueError, TypeError):
            return {}
    return {}


def _channel_config(channel: Dict[str, Any]) -> Dict[str, Any]:
    return _parse_json_obj(channel.get("config") or "{}")


def _minimax_config(db: Database) -> Dict[str, Any]:
    try:
        row = db.query_one(
            "SELECT config_json FROM mods WHERE builtin_key='minimax_priority' ORDER BY id LIMIT 1"
        )
        if row is not None:
            cfg = _parse_json_obj(row.get("config_json") or "{}")
            if cfg:
                return cfg
    except Exception:
        pass
    return {}


def resolve_target(
    channel: Dict[str, Any], minimax_config: Optional[Dict[str, Any]] = None
) -> Optional[Dict[str, str]]:
    """Return ``{kind, url}`` for a queryable channel, else ``None``."""
    provider = str(channel.get("provider") or "").strip().lower()
    cfg = _channel_config(channel)
    if provider == "deepseek":
        url = (
            str(cfg.get("balance_url") or cfg.get("quota_url") or "").strip()
            or ""
        )
        if not url:
            base = (
                str(cfg.get("quota_base_url") or channel.get("base_url") or "").strip()
                or DEFAULT_DEEPSEEK_BASE_URL
            )
            base = base.rstrip("/")
            if base.endswith("/v1"):
                base = base[:-3]
            url = base + DEEPSEEK_BALANCE_PATH
        return {"kind": "balance", "url": url}
    if provider == "minimax":
        merged = dict(DEFAULT_MINIMAX_CONFIG)
        merged.update(minimax_config or {})
        # Channel-level override wins over the rule-center config.
        for k in ("quota_url", "quota_base_url"):
            if cfg.get(k):
                merged[k] = cfg[k]
        return {"kind": "weekly_percent", "url": _resolve_quota_url(merged)}
    return None


def _fmt_number(value: float) -> str:
    text = ("%.2f" % float(value)).rstrip("0").rstrip(".")
    return text or "0"


def parse_deepseek_balance(payload: Any) -> Optional[Dict[str, Any]]:
    """Extract the remaining balance from a DeepSeek ``/user/balance`` payload."""
    if not isinstance(payload, dict):
        return None
    infos = payload.get("balance_infos")
    if not isinstance(infos, list) or not infos:
        return None
    chosen: Optional[Dict[str, Any]] = None
    for item in infos:
        if isinstance(item, dict) and str(item.get("currency") or "").upper() == "CNY":
            chosen = item
            break
    if chosen is None:
        chosen = next((x for x in infos if isinstance(x, dict)), None)
    if chosen is None:
        return None
    raw = chosen.get("total_balance")
    try:
        balance = float(str(raw).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if balance != balance or balance in (float("inf"), float("-inf")):
        return None
    currency = str(chosen.get("currency") or "CNY").upper()
    return {
        "balance": round(balance, 2),
        "currency": currency,
        "is_available": bool(payload.get("is_available", True)),
    }


def format_balance(balance: float, currency: str = "CNY") -> str:
    symbol = {"CNY": "¥", "USD": "$"}.get(str(currency or "").upper(), "")
    if symbol:
        return "%s%s" % (symbol, format(float(balance), ",.2f"))
    return "%s %s" % (format(float(balance), ",.2f"), currency)


def parse_minimax_weekly(payload: Any) -> Optional[Dict[str, Any]]:
    """Extract weekly quota usage percent from a MiniMax quota payload."""
    used = _extract_used_percent(payload)
    if used is None:
        return None
    try:
        used_f = max(0.0, min(100.0, float(used)))
    except (TypeError, ValueError):
        return None
    return {
        "used_percent": round(used_f, 2),
        "remaining_percent": round(max(0.0, 100.0 - used_f), 2),
    }


async def _http_get(url: str, headers: Dict[str, str], http_client: Any) -> Any:
    if http_client is not None:
        try:
            return await http_client.get(url, headers=headers, timeout=PROBE_TIMEOUT_SECONDS)
        except TypeError:
            return await http_client.get(url, headers=headers)
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS, trust_env=False) as client:
        return await client.get(url, headers=headers)


def _unavailable(
    *, kind: str = "none", reason: str = "", detail: str = ""
) -> Dict[str, Any]:
    return {
        "available": False,
        "kind": kind if kind in ("balance", "weekly_percent") else "none",
        "display": UNAVAILABLE_DISPLAY,
        "reason": reason or "unavailable",
        "detail": detail or "暂无额度数据",
        "error": "",
        "value": None,
        "unit": None,
        "balance": None,
        "currency": None,
        "used_percent": None,
        "remaining_percent": None,
    }


def _probe_key(
    db: Database, channel: Dict[str, Any], target: Dict[str, str]
) -> str:
    key = str(channel.get("key") or "")
    key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    path = getattr(db, "path", None) or ""
    return "|".join(
        [
            str(path),
            str(channel.get("id") or ""),
            str(channel.get("provider") or ""),
            str(channel.get("base_url") or ""),
            target.get("kind") or "",
            target.get("url") or "",
            key_hash,
        ]
    )


async def _probe_channel(
    channel: Dict[str, Any],
    target: Dict[str, str],
    http_client: Any,
    now: int,
) -> Dict[str, Any]:
    """Run one upstream probe; never raises."""
    provider = str(channel.get("provider") or "").strip().lower()
    kind = target["kind"]
    url = target["url"]
    key = str(channel.get("key") or "").strip()
    if not key:
        return _unavailable(kind=kind, reason="no_key", detail="渠道未配置 Key，无法查询")
    if key.lower() == "demo" or key.lower().startswith("demo-"):
        return _unavailable(kind=kind, reason="demo_key", detail="演示 Key 不查询额度")
    if not _valid_http_url(url):
        return _unavailable(kind=kind, reason="invalid_url", detail="额度查询地址无效")
    headers = {"Authorization": "Bearer " + key, "Accept": "application/json"}
    try:
        resp = await _http_get(url, headers, http_client)
    except Exception as exc:
        name = exc.__class__.__name__
        if "Timeout" in name:
            return _unavailable(kind=kind, reason="timeout", detail="查询超时，请稍后重试")
        return _unavailable(kind=kind, reason="request_failed", detail="上游连接失败：%s" % name)
    status_code = int(getattr(resp, "status_code", 0) or 0)
    if status_code < 200 or status_code >= 300:
        return _unavailable(kind=kind, reason="http_status", detail="上游返回 HTTP %s" % status_code)
    try:
        payload = resp.json()
    except Exception:
        return _unavailable(kind=kind, reason="invalid_json", detail="上游响应不是有效 JSON")
    if provider == "deepseek":
        parsed = parse_deepseek_balance(payload)
        if parsed is None:
            return _unavailable(kind=kind, reason="parse_error", detail="无法解析 DeepSeek 余额响应")
        balance = parsed["balance"]
        currency = parsed["currency"]
        return {
            "available": True,
            "kind": "balance",
            "display": format_balance(balance, currency),
            "reason": "",
            "detail": "DeepSeek 账户剩余余额",
            "error": "",
            "value": balance,
            "unit": currency,
            "balance": balance,
            "currency": currency,
            "used_percent": None,
            "remaining_percent": None,
        }
    parsed = parse_minimax_weekly(payload)
    if parsed is None:
        return _unavailable(kind=kind, reason="parse_error", detail="无法解析 MiniMax 周额度百分比")
    used = parsed["used_percent"]
    remaining = parsed["remaining_percent"]
    return {
        "available": True,
        "kind": "weekly_percent",
        "display": "周剩余额度 %s%%" % _fmt_number(remaining),
        "reason": "",
        "detail": "MiniMax 周额度剩余 %s%%，已用 %s%%" % (_fmt_number(remaining), _fmt_number(used)),
        "error": "",
        "value": remaining,
        "unit": "percent",
        "balance": None,
        "currency": None,
        "used_percent": used,
        "remaining_percent": remaining,
    }


def _cached_result(cache_key: str, now: int) -> Optional[Dict[str, Any]]:
    with _cache_lock:
        entry = _cache.get(cache_key)
        if not entry:
            return None
        if now - int(entry.get("at") or 0) >= CACHE_TTL_SECONDS:
            return None
        return dict(entry.get("result") or {})


def _store_result(cache_key: str, now: int, result: Dict[str, Any]) -> None:
    with _cache_lock:
        if len(_cache) > 200:
            stale = [k for k, v in _cache.items() if now - int(v.get("at") or 0) >= CACHE_TTL_SECONDS]
            for k in stale:
                _cache.pop(k, None)
        _cache[cache_key] = {"at": now, "result": dict(result)}


async def probe_channel_now(
    channel: Dict[str, Any], minimax_config: Optional[Dict[str, Any]] = None,
    http_client: Any = None, now: Optional[int] = None,
) -> Dict[str, Any]:
    """Uncached probe for one channel (used by tests / single-channel probes)."""
    current = int(now) if now is not None else int(time.time())
    row = dict(channel)
    target = resolve_target(row, minimax_config)
    if target is None:
        provider = str(row.get("provider") or "").strip().lower() or "custom"
        return _unavailable(
            kind="none",
            reason="unsupported_provider",
            detail="自定义/暂不支持的渠道类型（%s），暂无额度数据" % provider,
        )
    result = await _probe_channel(row, target, http_client, current)
    result["fetched_at"] = current
    return result


async def get_channel_quotas(
    db: Database,
    *,
    http_client: Any = None,
    force_refresh: bool = False,
    now: Optional[int] = None,
) -> Dict[str, Any]:
    """Return quota/balance info for all channels, ordered by routing priority.

    ``items`` are sorted by ``priority DESC, weight DESC, id ASC`` — the first
    two **enabled** items are the dashboard's primary / secondary channels.
    Results are cached per channel for ``CACHE_TTL_SECONDS`` seconds.
    """
    current = int(now) if now is not None else int(time.time())
    try:
        channels = [
            dict(r)
            for r in db.query(
                "SELECT id, name, provider, base_url, key, priority, weight, status, config "
                "FROM channels ORDER BY priority DESC, weight DESC, id ASC"
            )
        ]
    except Exception:
        logger.exception("failed to load channels for quota probing")
        channels = []
    minimax_config = _minimax_config(db)
    plans: List[Dict[str, Any]] = []
    cache_keys: List[Optional[str]] = []
    any_fresh = False
    for ch in channels:
        target = resolve_target(ch, minimax_config)
        if target is None:
            plans.append({"channel": ch, "target": None, "cached": None})
            cache_keys.append(None)
            continue
        ck = _probe_key(db, ch, target)
        cache_keys.append(ck)
        cached = None if force_refresh else _cached_result(ck, current)
        plans.append({"channel": ch, "target": target, "cached": cached})
        if cached is not None:
            continue
        any_fresh = True

    # Probe all eligible channels concurrently; failures are handled per item.
    async def _run(idx: int) -> None:
        plan = plans[idx]
        ch = plan["channel"]
        target = plan["target"]
        if target is None:
            return
        try:
            probe = await _probe_channel(ch, target, http_client, current)
        except Exception as exc:  # defensive: _probe_channel should not raise
            logger.exception("channel quota probe crashed for channel %s", ch.get("id"))
            probe = _unavailable(kind=target.get("kind"), reason="probe_crashed", detail="额度查询异常")
        probe = dict(probe)
        probe["fetched_at"] = current
        _store_result(cache_keys[idx], current, probe)
        plan["cached"] = probe

    pending = [i for i, p in enumerate(plans) if p["target"] is not None and p["cached"] is None]
    if pending:
        await asyncio.gather(*[_run(i) for i in pending], return_exceptions=True)

    items: List[Dict[str, Any]] = []
    for idx, plan in enumerate(plans):
        ch = plan["channel"]
        target = plan["target"]
        probe = plan.get("cached") or {}
        if target is None:
            probe = _unavailable(
                kind="none",
                reason="unsupported_provider",
                detail="自定义/暂不支持的渠道类型，暂无额度数据",
            )
        cache_hit = bool(target is not None and not any_fresh)
        # finer per-item cache flag: use whether this item was served from a pre-existing cache entry
        if target is not None:
            cache_hit = idx not in pending
        item = {
            "channel_id": int(ch.get("id") or 0),
            "name": str(ch.get("name") or ""),
            "provider": str(ch.get("provider") or ""),
            "priority": int(ch.get("priority") or 0),
            "weight": int(ch.get("weight") or 0),
            "status": int(ch.get("status") or 0),
            "kind": probe.get("kind") or "none",
            "available": bool(probe.get("available")),
            "display": probe.get("display") or UNAVAILABLE_DISPLAY,
            "reason": probe.get("reason") or "",
            "detail": probe.get("detail") or "",
            "error": probe.get("error") or "",
            "value": probe.get("value"),
            "unit": probe.get("unit"),
            "balance": probe.get("balance"),
            "currency": probe.get("currency"),
            "used_percent": probe.get("used_percent"),
            "remaining_percent": probe.get("remaining_percent"),
            "fetched_at": probe.get("fetched_at") or current,
            "cached": bool(cache_hit),
        }
        items.append(item)
    return {
        "items": items,
        "generated_at": current,
        "cache_ttl_seconds": CACHE_TTL_SECONDS,
        "cached": not any_fresh,
    }


__all__ = [
    "CACHE_TTL_SECONDS", "PROBE_TIMEOUT_SECONDS", "UNAVAILABLE_DISPLAY",
    "SUPPORTED_PROVIDERS", "clear_cache", "resolve_target",
    "parse_deepseek_balance", "parse_minimax_weekly", "format_balance",
    "probe_channel_now", "get_channel_quotas",
]
