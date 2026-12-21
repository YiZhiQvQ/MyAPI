"""Upstream channel management."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Body, Depends, Request

from .. import model_registry, tombstones, upstream_models
from ..auth import get_current_admin, mask_key
from ..db import Database, get_quota_per_unit, get_timezone_offset
from ..errors import ApiError
from ..providers import get_provider
from ..providers.base import ProviderError
from ..timeutil import add_days, date_to_start_ts, now_ts, ts_to_date
from .common import (
    audit,
    body_dict,
    clean_text,
    ensure_str,
    parse_bool,
    parse_int,
    parse_id,
    request_ip,
    split_csv_list,
)

router = APIRouter(prefix="/api/admin", tags=["channels"])
logger = logging.getLogger(__name__)


def _sync_model_catalogue(db: Database) -> None:
    """Auto-register channel models / extend "all models" tokens after writes."""
    try:
        model_registry.ensure_model_catalogue(db)
    except Exception:
        logger.exception("Model catalogue sync after channel change failed")


def _auto_disable_orphans(
    conn: Any,
    db: Database,
    old_rows: Sequence[Dict[str, Any]],
    new_rows: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Disable enabled models that just lost their last usable channel binding."""
    disabled: List[Dict[str, Any]] = []
    for model in db.query("SELECT * FROM models WHERE enabled=1 ORDER BY id"):
        name = str(model.get("model_name") or "")
        if not name:
            continue
        if not model_registry.has_usable_binding(old_rows, name):
            continue
        if model_registry.has_usable_binding(new_rows, name):
            continue
        conn.execute("UPDATE models SET enabled=0 WHERE id=? AND enabled=1", (int(model["id"]),))
        disabled.append({"id": int(model["id"]), "model_name": name})
    return disabled


def _audit_auto_disabled(
    db: Database,
    admin: Dict[str, Any],
    disabled: Sequence[Dict[str, Any]],
    reason: str,
    channel_id: int,
    existing: Dict[str, Any],
    request: Request,
) -> None:
    for model in disabled:
        audit(
            db, admin, "model.auto_disabled", "model", model["id"],
            "模型「%s」失去渠道绑定，已自动停用" % model["model_name"],
            {
                "reason": reason,
                "channel_id": int(channel_id),
                "channel_name": existing.get("name") or "",
            },
            ip=request_ip(request),
        )


def _providers():
    from .. import providers

    return providers


def _catalog() -> List[Dict[str, Any]]:
    try:
        return _providers().provider_catalog()
    except Exception:
        return []


def _provider_label(provider_key: str) -> str:
    for p in _catalog():
        if p.get("key") == provider_key:
            return str(p.get("label") or provider_key)
    return provider_key or "未知"


def _resolve_provider(provider_key: str) -> Any:
    try:
        return _providers().get_provider(provider_key)
    except Exception:
        raise ApiError(400, "不支持的渠道类型：%s" % provider_key, "invalid_provider")


def _json_obj(value: Any, field: str, default: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if value is None:
        return dict(default or {})
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return dict(default or {})
        try:
            parsed = json.loads(text)
        except ValueError:
            raise ApiError(400, "%s 不是合法的 JSON" % field)
        if not isinstance(parsed, dict):
            raise ApiError(400, "%s 必须是 JSON 对象" % field)
        return parsed
    raise ApiError(400, "%s 必须是 JSON 对象" % field)


def _parse_mapping(value: Any) -> Dict[str, str]:
    obj = _json_obj(value, "模型映射")
    out: Dict[str, str] = {}
    for k, v in obj.items():
        if not isinstance(k, str) or not k.strip():
            raise ApiError(400, "模型映射的键必须是非空字符串")
        if not isinstance(v, str) or not v.strip():
            raise ApiError(400, "模型映射的值必须是非空字符串（模型名）")
        out[k.strip()] = v.strip()
    return out


def _parse_models(value: Any) -> List[str]:
    if isinstance(value, (list, tuple)):
        raw_items = [str(x).strip() for x in value]
    elif isinstance(value, str):
        raw_items = [x.strip() for x in value.replace("\n", ",").split(",")]
    else:
        raise ApiError(400, "模型列表格式无效")
    out: List[str] = []
    for item in raw_items:
        if not item:
            continue
        if len(item) > 128 or any(ch.isspace() for ch in item):
            raise ApiError(400, "模型名称格式无效：%s" % item[:40])
        if item not in out:
            out.append(item)
    if not out:
        raise ApiError(400, "至少需要配置一个模型（例如 my-model，或 * 表示全部）")
    return out


def _parse_config(value: Any) -> Dict[str, Any]:
    obj = _json_obj(value, "高级配置")
    try:
        raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        raise ApiError(400, "高级配置无法序列化为 JSON")
    if len(raw) > 20000:
        raise ApiError(400, "高级配置过大（最多 20KB）")
    return obj


def _base_payload(row: Dict[str, Any], provider_labels: Dict[str, str]) -> Dict[str, Any]:
    try:
        mapping = json.loads(row.get("model_mapping") or "{}")
        if not isinstance(mapping, dict):
            mapping = {}
    except (ValueError, TypeError):
        mapping = {}
    try:
        config = json.loads(row.get("config") or "{}")
        if not isinstance(config, dict):
            config = {}
    except (ValueError, TypeError):
        config = {}
    return {
        "id": int(row["id"]),
        "name": row.get("name") or "",
        "provider": row.get("provider") or "",
        "provider_label": provider_labels.get(row.get("provider") or "", row.get("provider") or ""),
        "base_url": row.get("base_url") or "",
        "masked_key": mask_key(row.get("key") or ""),
        "has_key": bool(row.get("key")),
        "models": split_csv_list(row.get("models") or ""),
        "model_mapping": mapping,
        "priority": int(row.get("priority") or 0),
        "weight": int(row.get("weight") or 0),
        "status": int(row.get("status") or 0),
        "auto_ban": int(row.get("auto_ban") or 0),
        "auto_banned_until": int(row.get("auto_banned_until") or 0),
        "is_auto_banned": int(row.get("auto_banned_until") or 0) > now_ts(),
        "failure_count": int(row.get("failure_count") or 0),
        "config": config,
        "last_error": row.get("last_error") or "",
        "last_used_at": row.get("last_used_at"),
        "created_at": int(row.get("created_at") or 0),
        "updated_at": int(row.get("updated_at") or 0),
        "today_spend": 0.0,
        "today_calls": 0,
        "today_tokens": 0,
    }


def _channel_payloads(db: Database, rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    labels = {str(p.get("key")): str(p.get("label") or p.get("key")) for p in _catalog()}
    payloads = [_base_payload(r, labels) for r in rows]
    ids = [p["id"] for p in payloads]
    if not ids:
        return payloads
    ph = ",".join("?" for _ in ids)
    qpu = get_quota_per_unit(db)
    tz = get_timezone_offset(db)
    today = ts_to_date(now_ts(), tz)
    start = date_to_start_ts(today, tz)
    end = date_to_start_ts(add_days(today, 1), tz)
    stats: Dict[int, Dict[str, Any]] = {}
    usage_counts: Dict[int, int] = {}
    for r in db.query(
        "SELECT c.id AS cid, EXISTS(SELECT 1 FROM logs l WHERE l.channel_id = c.id) AS has_usage "
        "FROM channels c WHERE c.id IN (%s)" % ph,
        ids,
    ):
        usage_counts[int(r["cid"])] = 1 if r["has_usage"] else 0
    for r in db.query(
        "SELECT channel_id AS cid, COUNT(*) AS calls, COALESCE(SUM(quota),0) AS spend_q, "
        "COALESCE(SUM(prompt_tokens + completion_tokens + cache_read_tokens),0) AS tokens "
        "FROM logs WHERE channel_id IN (%s) AND created_at>=? AND created_at<? GROUP BY channel_id" % ph,
        ids + [start, end],
    ):
        stats[int(r["cid"])] = r
    for p in payloads:
        st = stats.get(p["id"])
        if st:
            p["today_spend"] = round(float(st["spend_q"] or 0) / float(qpu), 4)
            p["today_calls"] = int(st["calls"] or 0)
            p["today_tokens"] = int(st["tokens"] or 0)
        p["has_usage"] = usage_counts.get(p["id"], 0) > 0
    return payloads


def _channel_meta(db: Database) -> Dict[str, Any]:
    providers = _catalog()
    models = [
        str(r["model_name"])
        for r in db.query("SELECT model_name FROM models WHERE enabled=1 ORDER BY id")
        if r.get("model_name")
    ]
    return {"providers": providers, "models": models}


def _validate_channel(db: Database, body: Dict[str, Any], existing: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    is_new = existing is None
    now = now_ts()
    if is_new:
        name = ensure_str(body.get("name"), "渠道名称", 1, 64)
        provider_key = ensure_str(body.get("provider"), "渠道类型", 1, 64)
        raw_base = clean_text(body.get("base_url"), 300)
        key = ensure_str(body.get("key"), "API Key", 1, 512)
        models = _parse_models(body.get("models"))
        mapping = _parse_mapping(body.get("model_mapping", {}))
        priority = parse_int(body.get("priority", 0), "优先级", -1000, 1000)
        weight = parse_int(body.get("weight", 0), "权重", 0, 1000)
        status = parse_int(body.get("status", 1), "状态", 1, 2)
        auto_ban = 1 if parse_bool(body.get("auto_ban"), True) else 0
        config = _parse_config(body.get("config", {}))
        status = parse_int(body.get("status", 1), "状态", 1, 2)
    else:
        assert existing is not None
        name = ensure_str(body.get("name", existing.get("name")), "渠道名称", 1, 64)
        provider_key = ensure_str(body.get("provider", existing.get("provider")), "渠道类型", 1, 64)
        raw_base = clean_text(body.get("base_url", existing.get("base_url") or ""), 300)
        raw_key = body.get("key")
        if raw_key is None or raw_key == "" or raw_key == "__KEEP__":
            key = existing.get("key") or ""
        else:
            key = ensure_str(raw_key, "API Key", 1, 512)
        if "models" in body:
            models = _parse_models(body.get("models"))
        else:
            models = split_csv_list(existing.get("models") or "")
            if not models:
                raise ApiError(400, "至少需要配置一个模型")
        if "model_mapping" in body:
            mapping = _parse_mapping(body.get("model_mapping"))
        else:
            try:
                parsed_map = json.loads(existing.get("model_mapping") or "{}")
                mapping = parsed_map if isinstance(parsed_map, dict) else {}
            except (ValueError, TypeError):
                mapping = {}
        priority = parse_int(body.get("priority", existing.get("priority", 0)), "优先级", -1000, 1000)
        weight = parse_int(body.get("weight", existing.get("weight", 0)), "权重", 0, 1000)
        status = parse_int(body.get("status", existing.get("status", 1)), "状态", 1, 2)
        auto_ban = 1 if parse_bool(body.get("auto_ban", bool(int(existing.get("auto_ban") or 0))), False) else 0
        if "config" in body:
            config = _parse_config(body.get("config"))
        else:
            try:
                parsed_cfg = json.loads(existing.get("config") or "{}")
                config = parsed_cfg if isinstance(parsed_cfg, dict) else {}
            except (ValueError, TypeError):
                config = {}

    # Per-model pricing/channel bindings are managed by the model API; keep
    # mappings only for the selected models. Wildcard channels keep their full
    # mapping because they route arbitrary names.
    if "*" not in models:
        allowed = set(models)
        mapping = {key: value for key, value in mapping.items() if key in allowed}

    # Uniqueness.
    if is_new:
        clash = db.query_one("SELECT id FROM channels WHERE name=?", (name,))
    else:
        clash = db.query_one("SELECT id FROM channels WHERE name=? AND id<>?", (name, int(existing["id"])))  # type: ignore[index]
    if clash is not None:
        raise ApiError(409, "渠道名称已存在，请换一个", "channel_name_exists")

    provider = _resolve_provider(provider_key)
    try:
        base_url = provider.resolve_base_url(raw_base)
    except Exception as exc:
        raise ApiError(400, "Base URL 无效：%s" % str(exc), "invalid_base_url")
    if not base_url or not (base_url.startswith("http://") or base_url.startswith("https://")):
        raise ApiError(400, "Base URL 必须以 http:// 或 https:// 开头", "invalid_base_url")
    base_url = base_url.rstrip("/")
    if not key:
        raise ApiError(400, "API Key 不能为空")

    return {
        "name": name,
        "provider": provider_key,
        "base_url": base_url,
        "key": key,
        "models": ",".join(models),
        "model_mapping": json.dumps(mapping, ensure_ascii=False, separators=(",", ":")),
        "priority": priority,
        "weight": weight,
        "status": status,
        "auto_ban": auto_ban,
        "config": json.dumps(config, ensure_ascii=False, separators=(",", ":")),
        "updated_at": now,
    }


@router.get("/channels")
def list_channels(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    _sync_model_catalogue(db)
    rows = db.query("SELECT * FROM channels ORDER BY priority DESC, id ASC")
    meta = _channel_meta(db)
    return {"items": _channel_payloads(db, rows), **meta}


@router.post("/channels", status_code=201)
def create_channel(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    body = body_dict(payload)
    data = _validate_channel(db, body, None)
    cols = [
        "name", "provider", "base_url", "key", "models", "model_mapping", "priority",
        "weight", "status", "auto_ban", "config", "created_at", "updated_at",
    ]
    params = [
        data["name"], data["provider"], data["base_url"], data["key"], data["models"],
        data["model_mapping"], data["priority"], data["weight"], data["status"],
        data["auto_ban"], data["config"], data["updated_at"], data["updated_at"],
    ]
    channel_id = db.execute(
        "INSERT INTO channels(" + ", ".join(cols) + ") VALUES(" + ",".join("?" for _ in cols) + ")",
        params,
    )
    audit(db, admin, "channel.create", "channel", channel_id, "新增渠道 %s" % data["name"],
          {"provider": data["provider"], "priority": data["priority"], "models": split_csv_list(data["models"])},
          ip=request_ip(request))
    _sync_model_catalogue(db)
    row = db.query_one("SELECT * FROM channels WHERE id=?", (channel_id,))
    return {"channel": _channel_payloads(db, [row])[0], "message": "渠道已创建"}


@router.patch("/channels/{channel_id}")
def update_channel(
    channel_id: int,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    channel_id = parse_id(channel_id, "渠道 ID")
    db: Database = request.app.state.db
    body = body_dict(payload)
    disabled_models: List[Dict[str, Any]] = []
    existing: Dict[str, Any] = {}
    with db.transaction() as conn:
        existing = db.query_one("SELECT * FROM channels WHERE id=?", (channel_id,)) or {}
        if not existing:
            raise ApiError(404, "渠道不存在", "not_found")
        old_rows = db.query("SELECT * FROM channels ORDER BY id")
        data = _validate_channel(db, body, existing)
        now = data["updated_at"]
        sets = [
            "name=?", "provider=?", "base_url=?", "key=?", "models=?", "model_mapping=?",
            "priority=?", "weight=?", "status=?", "auto_ban=?", "config=?", "updated_at=?",
        ]
        params: List[Any] = [
            data["name"], data["provider"], data["base_url"], data["key"], data["models"],
            data["model_mapping"], data["priority"], data["weight"], data["status"],
            data["auto_ban"], data["config"], now,
        ]
        old_status = int(existing.get("status") or 0)
        # Enabling (or explicitly PATCHing status=1 on an already-enabled channel)
        # clears any auto-ban state, consistent with /reset-ban and API_SPEC.
        if data["status"] == 1 and (old_status != 1 or "status" in body):
            sets.extend(["auto_banned_until=0", "failure_count=0", "last_error=''"])
        conn.execute("UPDATE channels SET " + ", ".join(sets) + " WHERE id=?", params + [channel_id])
        new_rows = db.query("SELECT * FROM channels ORDER BY id")
        disabled_models = _auto_disable_orphans(conn, db, old_rows, new_rows)
    audit(db, admin, "channel.update", "channel", channel_id, "更新渠道 %s" % data["name"],
          {"fields": sorted(body.keys() - {"key"})}, ip=request_ip(request))
    _audit_auto_disabled(db, admin, disabled_models, "channel_update", channel_id, existing, request)
    _sync_model_catalogue(db)
    row = db.query_one("SELECT * FROM channels WHERE id=?", (channel_id,))
    names = [m["model_name"] for m in disabled_models]
    result: Dict[str, Any] = {"channel": _channel_payloads(db, [row])[0], "disabled_models": names}
    if names:
        result["message"] = "渠道已更新；已自动停用失去渠道的模型：%s" % "、".join(names)
    return result


@router.post("/channels/{channel_id}/reset-ban")
def reset_channel_ban(
    channel_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    channel_id = parse_id(channel_id, "渠道 ID")
    db: Database = request.app.state.db
    existing = db.query_one("SELECT * FROM channels WHERE id=?", (channel_id,))
    if existing is None:
        raise ApiError(404, "渠道不存在", "not_found")
    now = now_ts()
    db.execute(
        "UPDATE channels SET auto_banned_until=0, failure_count=0, last_error='', updated_at=? WHERE id=?",
        (now, channel_id),
    )
    audit(db, admin, "channel.reset_ban", "channel", channel_id, "解除渠道 %s 的熔断状态" % existing["name"],
          ip=request_ip(request))
    row = db.query_one("SELECT * FROM channels WHERE id=?", (channel_id,))
    return {"channel": _channel_payloads(db, [row])[0], "message": "熔断状态已清除"}


@router.delete("/channels/{channel_id}")
def delete_channel(
    channel_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    channel_id = parse_id(channel_id, "渠道 ID")
    db: Database = request.app.state.db
    disabled_models: List[Dict[str, Any]] = []
    existing: Dict[str, Any] = {}
    with db.transaction() as conn:
        existing = db.query_one("SELECT * FROM channels WHERE id=?", (channel_id,)) or {}
        if not existing:
            raise ApiError(404, "渠道不存在", "not_found")
        old_rows = db.query("SELECT * FROM channels ORDER BY id")
        # History stays readable: a tombstone keeps the channel name so old
        # logs / trend breakdowns show "名称（已删除）" after the hard delete.
        tombstones.record_channel(conn, existing, now=now_ts(), actor=admin["id"])
        conn.execute("DELETE FROM channels WHERE id=?", (channel_id,))
        new_rows = db.query("SELECT * FROM channels ORDER BY id")
        disabled_models = _auto_disable_orphans(conn, db, old_rows, new_rows)
    audit(db, admin, "channel.delete", "channel", channel_id,
          "删除渠道 %s（历史用量记录保留，显示为已删除）" % existing["name"],
          ip=request_ip(request))
    _audit_auto_disabled(db, admin, disabled_models, "channel_delete", channel_id, existing, request)
    _sync_model_catalogue(db)
    names = [m["model_name"] for m in disabled_models]
    result: Dict[str, Any] = {"ok": True, "disabled_models": names}
    result["message"] = "渠道已删除；历史用量记录仍会保留并标记为（已删除）" + (
        "；已自动停用失去渠道的模型：%s" % "、".join(names) if names else ""
    )
    return result


@router.post("/channels/probe-models")
async def probe_upstream_models(
    request: Request,
    payload: Dict[str, Any] = Body(default={}),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    """Fetch the model list from an upstream provider for the admin UI.

    Works for a saved channel (``channel_id``; stored credentials are used when
    the request omits/blank-fills provider/base_url/key) and for an unsaved
    channel form (explicit ``provider`` / ``base_url`` / ``key`` overrides).
    Returns only model names — never the key.  Uses the shared upstream HTTP
    client (``trust_env=False``) so desktop proxies do not break the probe.
    """
    db: Database = request.app.state.db
    body = body_dict(payload) if payload is not None else {}
    row: Optional[Dict[str, Any]] = None
    if body.get("channel_id") is not None and body.get("channel_id") != "":
        channel_id = parse_id(body.get("channel_id"), "渠道 ID")
        row = db.query_one("SELECT * FROM channels WHERE id=?", (channel_id,))
        if row is None:
            raise ApiError(404, "渠道不存在", "not_found")
    provider_key = str(body.get("provider") or (row.get("provider") if row else "") or "").strip()
    if not provider_key:
        raise ApiError(400, "请先选择上游类型", "invalid_request")
    try:
        provider = get_provider(provider_key)
    except ProviderError as exc:
        raise ApiError(400, str(exc), "invalid_provider")
    if "base_url" in body:
        base_url = clean_text(body.get("base_url"), 300)
    elif row is not None:
        base_url = str(row.get("base_url") or "")
    else:
        base_url = ""
    try:
        resolved = provider.resolve_base_url(base_url)
    except ProviderError as exc:
        raise ApiError(400, str(exc), "invalid_base_url")
    raw_key = body.get("key")
    key = str(raw_key or "").strip()
    if not key and row is not None and (raw_key is None or raw_key == "" or raw_key == "__KEEP__"):
        key = str(row.get("key") or "").strip()
    if not key:
        raise ApiError(400, "请先填写 API Key 再获取上游模型", "missing_api_key")
    refresh = parse_bool(body.get("refresh"), False)
    http_client = getattr(request.app.state, "http_client", None)
    try:
        data = await upstream_models.get_upstream_models(
            provider.key, resolved, key, http_client=http_client, refresh=refresh
        )
    except upstream_models.UpstreamModelsError as exc:
        raise ApiError(exc.status, exc.message, exc.code)
    result: Dict[str, Any] = {
        "ok": True,
        "provider": provider.key,
        "items": data.get("items", []),
        "count": int(data.get("count", len(data.get("items", [])))),
        "cached": bool(data.get("cached")),
        "fetched_at": int(data.get("fetched_at") or 0),
        "endpoint": str(data.get("endpoint") or ""),
    }
    if row is not None:
        result["channel_id"] = int(row["id"])
    return result
