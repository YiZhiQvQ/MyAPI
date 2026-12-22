"""Model management API: catalogue, pricing, channel bindings and token auto-grant."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastapi import APIRouter, Body, Depends, Request

from .. import analytics, billing, channels as channel_models, defaults, model_registry, pricing_presets, tombstones
from ..auth import get_current_admin
from ..db import Database, get_quota_per_unit, get_timezone_offset
from ..errors import ApiError
from ..timeutil import now_ts
from .common import audit, body_dict, parse_bool, parse_id, request_ip

router = APIRouter(prefix="/api/admin", tags=["models"])

MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,63}$")


def _rows(obj: Any, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
    return model_registry._select(obj, sql, params)


def _billing_cfg(obj: Any) -> Dict[str, Any]:
    """Connection-safe billing config read (same defaults as billing.get_billing_config)."""
    default_rows = _rows(obj, "SELECT value FROM options WHERE key='billing.default_expr'")
    raw_default = default_rows[0].get("value") if default_rows else None
    default_expr = (
        raw_default if isinstance(raw_default, str) and raw_default.strip() else defaults.DEFAULT_BILLING_FALLBACK
    )
    return {
        "default_expr": default_expr,
        "expressions": model_registry._billing_expressions(obj),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> int:
    return now_ts()


def _store_expressions(conn: Any, expressions: Dict[str, str], stamp: int) -> None:
    value = json.dumps(expressions, ensure_ascii=False, separators=(",", ":"))
    conn.execute(
        "INSERT INTO options(key, value, updated_at) VALUES('billing.expressions', ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (value, stamp),
    )


def _mapping_text(mapping: Dict[str, str]) -> str:
    return json.dumps(mapping, ensure_ascii=False, separators=(",", ":"))


def _set_mapping_entry(mapping: Dict[str, str], model_name: str, upstream_model: str) -> None:
    if upstream_model and upstream_model != model_name:
        mapping[model_name] = upstream_model
    else:
        mapping.pop(model_name, None)


def _meta_channels(db: Database) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for ch in db.query("SELECT * FROM channels ORDER BY id"):
        names = channel_models.parse_channel_models(ch)
        out.append({
            "id": int(ch["id"]),
            "name": str(ch.get("name") or ""),
            "provider": str(ch.get("provider") or ""),
            "provider_label": model_registry.provider_label(ch.get("provider")),
            "status": int(ch.get("status") or 0),
            "priority": int(ch.get("priority") or 0),
            "weight": int(ch.get("weight") or 0),
            "wildcard": "*" in names,
        })
    return out


def _meta_providers() -> List[Dict[str, Any]]:
    try:
        from .. import providers

        catalog = providers.provider_catalog()
    except Exception:
        catalog = []
    out: List[Dict[str, Any]] = []
    for entry in catalog:
        key = str(entry.get("key") or "")
        item = dict(entry)
        item["suggested_models"] = list(pricing_presets.PROVIDER_SUGGESTED_MODELS.get(key, []))
        out.append(item)
    return out


def _manifest(db: Database, now: Optional[int] = None) -> Dict[str, Any]:
    stamp = int(now) if now is not None else _now()
    cfg = _billing_cfg(db)
    qpu = get_quota_per_unit(db) or defaults.DEFAULT_QUOTA_PER_UNIT
    tz = get_timezone_offset(db)
    return {
        "cfg": cfg,
        "qpu": qpu,
        "tz": tz,
        "now": stamp,
        "meta": {
            "presets": pricing_presets.presets_meta(qpu, at=stamp, tz_offset=tz),
            "default": pricing_presets.default_meta(cfg["default_expr"], qpu, at=stamp, tz_offset=tz),
            "custom_help": pricing_presets.custom_help(),
            "providers": _meta_providers(),
            "channels": _meta_channels(db),
            "quota_per_unit": qpu,
            "currency": "CNY",
            "sample_input": dict(pricing_presets.SAMPLE_INPUT),
        },
    }


def _item(
    db: Database,
    row: Dict[str, Any],
    manifest: Dict[str, Any],
    channel_rows: Sequence[Dict[str, Any]],
    log_count: int,
    recent: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    name = str(row.get("model_name") or "")
    cfg = manifest["cfg"]
    pricing = pricing_presets.pricing_payload(
        cfg["expressions"].get(name),
        cfg["default_expr"],
        manifest["qpu"],
        at=manifest["now"],
        tz_offset=manifest["tz"],
    )
    return {
        "id": int(row["id"]),
        "model_name": name,
        "display_name": str(row.get("display_name") or name),
        "description": str(row.get("description") or ""),
        "enabled": int(row.get("enabled") or 0) == 1,
        "visible": int(row.get("visible") or 0) == 1,
        "created_at": int(row.get("created_at") or 0),
        "log_count": int(log_count),
        "has_usage": log_count > 0,
        "pricing": pricing,
        "channels": model_registry.model_bindings(channel_rows, name),
        # Deleting models with usage history is allowed too: logs keep the
        # model name and readers mark it 「（已删除）」 via deleted_entities.
        # Fields stay for API compatibility; only the UI's generic guard uses them.
        "can_delete": True,
        "delete_block_reason": None,
        # Last-5-minute live performance (TTFT / output TPS) for the model card.
        "recent_5m": recent if recent is not None else analytics.empty_model_perf(),
    }


def _item_by_id(db: Database, model_id: int, now: Optional[int] = None) -> Dict[str, Any]:
    row = db.query_one("SELECT * FROM models WHERE id=?", (int(model_id),))
    if row is None:
        raise ApiError(404, "模型不存在", "model_not_found")
    manifest = _manifest(db, now=now)
    channel_rows = db.query("SELECT * FROM channels ORDER BY id")
    log_count = int(db.scalar("SELECT COUNT(*) FROM logs WHERE model_name=?", (row["model_name"],), default=0) or 0)
    perf = analytics.recent_model_perf(db, now=manifest["now"])
    return _item(db, row, manifest, channel_rows, log_count, recent=perf.get(str(row.get("model_name") or "")))


def _parse_model_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "模型标识需为 1–64 位字母、数字或 . _ : / @ + -，且以字母或数字开头", "invalid_model_name")
    name = value.strip()
    if not model_registry.is_valid_model_name(name):
        raise ApiError(400, "模型标识需为 1–64 位字母、数字或 . _ : / @ + -，且以字母或数字开头", "invalid_model_name")
    return name


def _parse_display(value: Any, fallback: str) -> str:
    if value is None:
        return fallback
    if not isinstance(value, str):
        raise ApiError(400, "显示名称必须是字符串", "invalid_display_name")
    text = value.strip()
    if len(text) > 120:
        raise ApiError(400, "显示名称不能超过 120 个字符", "invalid_display_name")
    return text or fallback


def _parse_description(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ApiError(400, "描述必须是字符串", "invalid_description")
    text = value.strip()
    if len(text) > 1000:
        raise ApiError(400, "描述不能超过 1000 个字符", "invalid_description")
    return text


def _parse_pricing(value: Any) -> Dict[str, Any]:
    """Validate pricing input; returns {mode, expression}. mode=default -> expression None."""
    if value is None:
        return {"mode": "default", "expression": None}
    if not isinstance(value, dict):
        raise ApiError(400, "pricing 必须是对象", "invalid_pricing")
    raw_mode = value.get("mode")
    mode = str(raw_mode).strip().lower() if raw_mode is not None else ""
    preset_key = value.get("preset_key")
    raw_expr = value.get("expression")
    if not mode:
        if preset_key not in (None, ""):
            mode = "preset"
        elif raw_expr not in (None, ""):
            mode = "custom"
        else:
            mode = "default"
    if mode == "default":
        return {"mode": "default", "expression": None}
    if mode == "preset":
        key = str(preset_key or "").strip()
        preset = pricing_presets.PRESET_BY_KEY.get(key)
        if preset is None:
            raise ApiError(400, "pricing.preset_key 无效：未知的计费预设「%s」" % key, "invalid_preset_key")
        return {"mode": "preset", "preset_key": key, "expression": preset["expression"]}
    if mode == "custom":
        if not isinstance(raw_expr, str) or not raw_expr.strip():
            raise ApiError(400, "pricing.expression 不能为空", "invalid_pricing_expression")
        expression = raw_expr.strip()
        try:
            billing.validate_expr(expression)
        except Exception as exc:
            message = getattr(exc, "message", None) or str(exc) or "计费表达式无效"
            raise ApiError(400, "pricing.expression 无效：%s" % message, "invalid_pricing_expression")
        return {"mode": "custom", "expression": expression}
    raise ApiError(400, "pricing.mode 仅支持 preset、custom 或 default", "invalid_pricing_mode")


def _parse_bindings(obj: Any, value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        raise ApiError(400, "channels 必须是渠道绑定数组", "invalid_channels")
    out: List[Dict[str, Any]] = []
    seen = set()
    for item in value:
        if not isinstance(item, dict):
            raise ApiError(400, "渠道绑定格式无效，每项需包含 channel_id 与 upstream_model", "invalid_channels")
        cid = parse_id(item.get("channel_id"), "渠道 ID")
        if cid in seen:
            raise ApiError(400, "绑定的渠道不能重复（渠道 ID %s）" % cid, "duplicate_channel")
        seen.add(cid)
        found = _rows(obj, "SELECT * FROM channels WHERE id=?", (cid,))
        if not found:
            raise ApiError(404, "渠道不存在：%s" % cid, "channel_not_found")
        ch = found[0]
        raw_up = item.get("upstream_model")
        if not isinstance(raw_up, str) or not raw_up.strip():
            raise ApiError(400, "上游模型不能为空", "invalid_upstream_model")
        upstream = raw_up.strip()
        if len(upstream) > 128:
            raise ApiError(400, "上游模型名称不能超过 128 个字符", "invalid_upstream_model")
        out.append({"channel": ch, "upstream_model": upstream})
    return out


def _binding_ok(obj: Any, explicit_channel_ids: Sequence[int]) -> bool:
    """Enabled model needs an explicit binding (any channel status) or an enabled wildcard."""
    if explicit_channel_ids:
        return True
    for ch in _rows(obj, "SELECT * FROM channels"):
        if "*" in channel_models.parse_channel_models(ch) and int(ch.get("status") or 0) == 1:
            return True
    return False


def _current_explicit_ids(channel_rows: Sequence[Dict[str, Any]], model_name: str) -> List[int]:
    out: List[int] = []
    for ch in channel_rows:
        names = channel_models.parse_channel_models(ch)
        if "*" not in names and model_name in names:
            out.append(int(ch["id"]))
    return out


def _payload_explicit_ids(obj: Any, bindings: Sequence[Dict[str, Any]]) -> List[int]:
    out: List[int] = []
    for binding in bindings:
        ch = binding["channel"]
        if "*" not in channel_models.parse_channel_models(ch):
            out.append(int(ch["id"]))
    return out


def _plan_channel_replacement(
    model_name: str,
    bindings: Sequence[Dict[str, Any]],
    channel_rows: Sequence[Dict[str, Any]],
) -> List[Tuple[int, str, str, str]]:
    """Compute channel updates for PATCH channels (validates channel_needs_model).

    Returns tuples (channel_id, new_models_csv, new_mapping_json, old_mapping_json).
    Wildcard channels only get mapping[model] changed when explicitly present in
    the payload; their models CSV always stays untouched.
    """
    payload = {int(b["channel"]["id"]): b for b in bindings}
    updates: List[Tuple[int, str, str, str]] = []
    for ch in channel_rows:
        cid = int(ch["id"])
        names = channel_models.parse_channel_models(ch)
        mapping = channel_models.parse_model_mapping(ch)
        old_models = ",".join(names)
        old_mapping = _mapping_text(mapping)
        wildcard = "*" in names
        bound = cid in payload
        if wildcard:
            if not bound:
                continue
            _set_mapping_entry(mapping, model_name, payload[cid]["upstream_model"])
            new_mapping = _mapping_text(mapping)
            if new_mapping != old_mapping:
                updates.append((cid, old_models, new_mapping, old_mapping))
            continue
        old_has = model_name in names
        if old_has and not bound:
            remaining = [n for n in names if n != model_name]
            if not remaining:
                raise ApiError(
                    400,
                    "渠道「%s」至少需要保留一个模型，无法移除「%s」" % (ch.get("name") or cid, model_name),
                    "channel_needs_model",
                )
            mapping.pop(model_name, None)
            updates.append((cid, ",".join(remaining), _mapping_text(mapping), old_mapping))
        elif bound:
            new_names = list(names)
            if model_name not in new_names:
                new_names.append(model_name)
            _set_mapping_entry(mapping, model_name, payload[cid]["upstream_model"])
            new_models = ",".join(new_names)
            new_mapping = _mapping_text(mapping)
            if new_models != old_models or new_mapping != old_mapping:
                updates.append((cid, new_models, new_mapping, old_mapping))
    return updates


def _plan_channel_additions(
    model_name: str,
    bindings: Sequence[Dict[str, Any]],
) -> List[Tuple[int, str, str, str]]:
    """Compute channel updates for POST (only adds / mapping changes)."""
    updates: List[Tuple[int, str, str, str]] = []
    for binding in bindings:
        ch = binding["channel"]
        cid = int(ch["id"])
        names = channel_models.parse_channel_models(ch)
        mapping = channel_models.parse_model_mapping(ch)
        old_models = ",".join(names)
        old_mapping = _mapping_text(mapping)
        if "*" in names:
            _set_mapping_entry(mapping, model_name, binding["upstream_model"])
            new_mapping = _mapping_text(mapping)
            if new_mapping != old_mapping:
                updates.append((cid, old_models, new_mapping, old_mapping))
            continue
        new_names = list(names)
        if model_name not in new_names:
            new_names.append(model_name)
        _set_mapping_entry(mapping, model_name, binding["upstream_model"])
        new_models = ",".join(new_names)
        new_mapping = _mapping_text(mapping)
        if new_models != old_models or new_mapping != old_mapping:
            updates.append((cid, new_models, new_mapping, old_mapping))
    return updates


def _apply_channel_updates(conn: Any, updates: Sequence[Tuple[int, str, str, str]], stamp: int) -> None:
    for cid, new_models, new_mapping, _old_mapping in updates:
        conn.execute(
            "UPDATE channels SET models=?, model_mapping=?, updated_at=? WHERE id=?",
            (new_models, new_mapping, stamp, cid),
        )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@router.get("/models")
def list_models(
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    try:
        model_registry.ensure_model_catalogue(db)
    except Exception:
        # Catalogue sync must never make the management list unusable.
        pass
    manifest = _manifest(db)
    rows = db.query("SELECT * FROM models ORDER BY id")
    channel_rows = db.query("SELECT * FROM channels ORDER BY id")
    counts: Dict[str, int] = {}
    if rows:
        counts = analytics.log_model_counts(db)
    perf = analytics.recent_model_perf(db, now=manifest["now"]) if rows else {}
    items = [
        _item(
            db, row, manifest, channel_rows,
            counts.get(str(row.get("model_name") or ""), 0),
            recent=perf.get(str(row.get("model_name") or "")),
        )
        for row in rows
    ]
    return {"items": items, "meta": manifest["meta"]}


@router.post("/models", status_code=201)
def create_model(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    body = body_dict(payload)
    model_name = _parse_model_name(body.get("model_name"))
    display_name = _parse_display(body.get("display_name"), model_name)
    description = _parse_description(body.get("description"))
    enabled = parse_bool(body.get("enabled"), True) if "enabled" in body else True
    visible = parse_bool(body.get("visible"), True) if "visible" in body else True
    pricing = _parse_pricing(body.get("pricing"))
    raw_bindings = body.get("channels", [])
    stamp = _now()

    # Everything that reads shared state (models/channels/options/tokens) and
    # every write happens in one BEGIN IMMEDIATE transaction, so concurrent
    # creates/patches are serialized and cannot overwrite each other's channel
    # bindings, billing map or token limits.
    with db.transaction() as conn:
        if _rows(conn, "SELECT id FROM models WHERE model_name=?", (model_name,)):
            raise ApiError(409, "模型标识已存在：%s" % model_name, "model_exists")
        bindings = _parse_bindings(conn, [] if raw_bindings is None else raw_bindings)
        explicit_ids = _payload_explicit_ids(conn, bindings)
        if enabled and not _binding_ok(conn, explicit_ids):
            raise ApiError(
                400,
                "启用中的模型至少需要绑定一个渠道（或存在已启用的通配渠道）",
                "model_requires_channel",
            )
        cfg = _billing_cfg(conn)
        expressions = dict(cfg["expressions"])
        if pricing["mode"] == "default":
            expressions.pop(model_name, None)
        else:
            expressions[model_name] = pricing["expression"]
        known_before = [
            str(r["model_name"]) for r in _rows(conn, "SELECT model_name FROM models ORDER BY id")
        ]
        channel_updates = _plan_channel_additions(model_name, bindings)
        try:
            cur = conn.execute(
                "INSERT INTO models(model_name, display_name, description, enabled, visible, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (model_name, display_name, description, 1 if enabled else 0, 1 if visible else 0, stamp),
            )
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                raise ApiError(409, "模型标识已存在：%s" % model_name, "model_exists")
            raise
        model_id = int(cur.lastrowid)
        _apply_channel_updates(conn, channel_updates, stamp)
        if expressions != cfg["expressions"]:
            _store_expressions(conn, expressions, stamp)
        tokens_updated = model_registry.append_models_to_all_tokens(
            conn, [model_name] if enabled else [], known_before
        )
        channel_ids = [int(b["channel"]["id"]) for b in bindings]

    audit(
        db, admin, "model.create", "model", model_id,
        "创建模型「%s」" % model_name,
        {
            "model_name": model_name,
            "enabled": bool(enabled),
            "visible": bool(visible),
            "pricing_mode": pricing["mode"],
            "channels": channel_ids,
            "tokens_updated": int(tokens_updated),
        },
        ip=request_ip(request),
    )
    item = _item_by_id(db, model_id, now=stamp)
    return {"ok": True, "message": "模型已创建", "model": item, "tokens_updated": int(tokens_updated)}


@router.patch("/models/{model_id}")
def update_model(
    model_id: int,
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    model_id = parse_id(model_id, "模型 ID")
    db: Database = request.app.state.db
    body = body_dict(payload)
    stamp = _now()
    fields: List[str] = []
    tokens_updated = 0
    enabling = False
    changed = False
    model_name = ""

    with db.transaction() as conn:
        found = _rows(conn, "SELECT * FROM models WHERE id=?", (model_id,))
        if not found:
            raise ApiError(404, "模型不存在", "model_not_found")
        row = found[0]
        model_name = str(row.get("model_name") or "")
        old_enabled = int(row.get("enabled") or 0) == 1
        old_visible = int(row.get("visible") or 0) == 1
        old_display = str(row.get("display_name") or model_name)
        old_description = str(row.get("description") or "")

        if "model_name" in body:
            incoming = body.get("model_name")
            if not isinstance(incoming, str) or incoming.strip() != model_name:
                raise ApiError(400, "模型标识创建后不可修改", "model_name_immutable")

        sets: List[str] = []
        params: List[Any] = []
        new_enabled = old_enabled
        new_visible = old_visible
        if "display_name" in body:
            display_name = _parse_display(body.get("display_name"), model_name)
            if display_name != old_display:
                sets.append("display_name=?"); params.append(display_name); fields.append("display_name")
        if "description" in body:
            description = _parse_description(body.get("description"))
            if description != old_description:
                sets.append("description=?"); params.append(description); fields.append("description")
        if "enabled" in body:
            new_enabled = parse_bool(body.get("enabled"), old_enabled)
            if new_enabled != old_enabled:
                sets.append("enabled=?"); params.append(1 if new_enabled else 0); fields.append("enabled")
        if "visible" in body:
            new_visible = parse_bool(body.get("visible"), old_visible)
            if new_visible != old_visible:
                sets.append("visible=?"); params.append(1 if new_visible else 0); fields.append("visible")

        cfg = _billing_cfg(conn)
        channel_rows = _rows(conn, "SELECT * FROM channels ORDER BY id")
        expressions_update: Optional[Dict[str, str]] = None
        if "pricing" in body:
            pricing = _parse_pricing(body.get("pricing"))
            expressions = dict(cfg["expressions"])
            if pricing["mode"] == "default":
                expressions.pop(model_name, None)
            else:
                expressions[model_name] = pricing["expression"]
            if expressions != cfg["expressions"]:
                fields.append("pricing")
                expressions_update = expressions

        channel_updates: Optional[List[Tuple[int, str, str, str]]] = None
        if "channels" in body:
            raw_channels = body.get("channels")
            bindings = _parse_bindings(conn, [] if raw_channels is None else raw_channels)
            explicit_ids = _payload_explicit_ids(conn, bindings)
            if new_enabled and not _binding_ok(conn, explicit_ids):
                raise ApiError(
                    400,
                    "启用中的模型至少需要绑定一个渠道（或存在已启用的通配渠道）",
                    "model_requires_channel",
                )
            channel_updates = _plan_channel_replacement(model_name, bindings, channel_rows)
            fields.append("channels")
        elif new_enabled and not old_enabled:
            # Enabling without touching bindings: current explicit bindings or an
            # enabled wildcard channel must cover the model.
            if not _binding_ok(conn, _current_explicit_ids(channel_rows, model_name)):
                raise ApiError(
                    400,
                    "启用中的模型至少需要绑定一个渠道（或存在已启用的通配渠道）",
                    "model_requires_channel",
                )

        enabling = new_enabled and not old_enabled
        baseline: List[str] = []
        if enabling:
            all_rows = _rows(conn, "SELECT model_name, enabled FROM models ORDER BY id")
            enabled_before = [str(r["model_name"]) for r in all_rows if int(r.get("enabled") or 0) == 1]
            known_before = [str(r["model_name"]) for r in all_rows]
            # If every previous model is disabled, measure "all models" against
            # the known names minus the model being enabled.
            baseline = enabled_before if enabled_before else [n for n in known_before if n != model_name]

        changed = bool(fields or expressions_update is not None or channel_updates or enabling)
        if sets:
            conn.execute(
                "UPDATE models SET " + ", ".join(sets) + " WHERE id=?",
                params + [model_id],
            )
        if channel_updates:
            _apply_channel_updates(conn, channel_updates, stamp)
        if expressions_update is not None:
            _store_expressions(conn, expressions_update, stamp)
        if enabling:
            tokens_updated = model_registry.append_models_to_all_tokens(conn, [model_name], baseline)

    if changed:
        audit(
            db, admin, "model.update", "model", model_id,
            "更新模型「%s」" % model_name,
            {"model_name": model_name, "fields": sorted(set(fields)), "tokens_updated": int(tokens_updated)},
            ip=request_ip(request),
        )
    item = _item_by_id(db, model_id, now=stamp)
    return {"ok": True, "message": "模型已更新", "model": item, "tokens_updated": int(tokens_updated)}


@router.delete("/models/{model_id}")
def delete_model(
    model_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    model_id = parse_id(model_id, "模型 ID")
    db: Database = request.app.state.db
    stamp = _now()

    auto_disabled_channels: List[Dict[str, Any]] = []
    auto_disabled_tokens: List[Dict[str, Any]] = []
    unrestricted_tokens: List[Dict[str, Any]] = []
    with db.transaction() as conn:
        found = _rows(conn, "SELECT * FROM models WHERE id=?", (model_id,))
        if not found:
            raise ApiError(404, "模型不存在", "model_not_found")
        model_name = str(found[0].get("model_name") or "")
        known_models = {
            str(r.get("model_name") or "")
            for r in _rows(conn, "SELECT model_name FROM models ORDER BY id")
            if r.get("model_name")
        }
        # Tokens imported with an explicit whitelist are recorded here and never
        # auto-extended, even if their whitelist covers every current model.
        strict_ids = model_registry.strict_limit_token_ids(conn)
        channel_rows = _rows(conn, "SELECT * FROM channels ORDER BY id")
        all_token_rows = _rows(
            conn,
            "SELECT id, name, model_limits, model_limits_enabled, status, auto_disabled "
            "FROM tokens ORDER BY id",
        )
        # Models are deletable even with usage history.  Old logs keep the
        # model name string; the tombstone lets readers mark it 「（已删除）」.
        tombstones.record_model(conn, found[0], now=stamp, actor=admin["id"])

        cfg = _billing_cfg(conn)
        expressions = dict(cfg["expressions"])
        expressions.pop(model_name, None)
        expressions_changed = expressions != cfg["expressions"]

        channel_updates: List[Tuple[int, str, str, str]] = []
        for ch in channel_rows:
            cid = int(ch["id"])
            names = channel_models.parse_channel_models(ch)
            mapping = channel_models.parse_model_mapping(ch)
            old_models = ",".join(names)
            old_mapping = _mapping_text(mapping)
            changed = False
            # Always drop stale mapping keys, even when the CSV no longer lists
            # the model (e.g. an earlier channel PATCH removed it from models).
            if model_name in mapping:
                mapping.pop(model_name, None)
                changed = True
            if "*" in names:
                # Keep the wildcard; also remove the explicit deleted name so a
                # later ensure_model_catalogue/sync cannot resurrect the model.
                if model_name in names:
                    remaining = [n for n in names if n != model_name]
                    if "*" not in remaining:
                        remaining.insert(0, "*")
                    names = remaining
                    changed = True
            elif model_name in names:
                remaining = [n for n in names if n != model_name]
                if not remaining:
                    # The model was the channel's only model: remove the
                    # binding (otherwise ensure_model_catalogue would resurrect
                    # the deleted model from the channel CSV) and auto-disable
                    # the now model-less channel.
                    names = []
                    if int(ch.get("status") or 0) == 1:
                        auto_disabled_channels.append({"id": cid, "name": str(ch.get("name") or "")})
                else:
                    names = remaining
                changed = True
            if changed:
                channel_updates.append((cid, ",".join(names), _mapping_text(mapping), old_mapping))

        token_updates: List[Tuple[int, str]] = []
        for tok in all_token_rows:
            limits = model_registry.parse_limit_names(tok.get("model_limits"))
            if model_name not in limits:
                continue
            remaining = [n for n in limits if n != model_name]
            if not remaining and int(tok.get("model_limits_enabled") or 0) == 1:
                if (
                    "*" not in limits
                    and int(tok["id"]) not in strict_ids
                    and known_models.issubset(set(limits))
                ):
                    # "All models" token: it is auto-extended with every new
                    # model (strict imported whitelists are excluded above), so
                    # after deleting the last one it becomes unrestricted —
                    # same intent.  Flip the flag explicitly so the UI shows 不限
                    # instead of an inconsistent enabled+empty state.
                    unrestricted_tokens.append({"id": int(tok["id"]), "name": str(tok.get("name") or "")})
                    continue
                # A genuinely restricted token (its limits were a strict
                # subset of the catalogue).  Removing the name would leave
                # enabled=1 + empty limits, which this product treats as
                # *unrestricted* — never widen access silently.  Keep the
                # (now dangling) limit and disable the token until an
                # administrator adjusts its model limits and re-enables it.
                if int(tok.get("status") or 0) == 1:
                    auto_disabled_tokens.append({"id": int(tok["id"]), "name": str(tok.get("name") or "")})
                continue
            token_updates.append((int(tok["id"]), ",".join(remaining)))

        if channel_updates:
            _apply_channel_updates(conn, channel_updates, stamp)
        for item in auto_disabled_channels:
            conn.execute(
                "UPDATE channels SET status=2, updated_at=? WHERE id=?", (stamp, item["id"])
            )
        for tid, limits_text in token_updates:
            conn.execute(
                "UPDATE tokens SET model_limits=?, updated_at=? WHERE id=?", (limits_text, stamp, tid)
            )
        for item in auto_disabled_tokens:
            conn.execute(
                "UPDATE tokens SET status=2, auto_disabled=0, updated_at=? WHERE id=?",
                (stamp, item["id"]),
            )
        for item in unrestricted_tokens:
            conn.execute(
                "UPDATE tokens SET model_limits_enabled=0, model_limits='', updated_at=? WHERE id=?",
                (stamp, item["id"]),
            )
        if expressions_changed:
            _store_expressions(conn, expressions, stamp)
        conn.execute("DELETE FROM models WHERE id=?", (model_id,))

    audit(
        db, admin, "model.delete", "model", model_id,
        "删除模型「%s」" % model_name,
        {
            "model_name": model_name,
            "channels_updated": len(channel_updates),
            "tokens_updated": len(token_updates),
            "disabled_channels": [i["id"] for i in auto_disabled_channels],
            "disabled_tokens": [i["id"] for i in auto_disabled_tokens],
            "unrestricted_tokens": [i["id"] for i in unrestricted_tokens],
            "billing_removed": expressions_changed,
        },
        ip=request_ip(request),
    )
    for item in auto_disabled_channels:
        audit(
            db, admin, "channel.auto_disabled", "channel", item["id"],
            "模型「%s」已删除，渠道「%s」失去全部模型并自动停用" % (model_name, item["name"]),
            {"reason": "model_delete", "model_id": model_id, "model_name": model_name},
            ip=request_ip(request),
        )
    for item in auto_disabled_tokens:
        audit(
            db, admin, "token.auto_disabled", "token", item["id"],
            "模型「%s」已删除，令牌「%s」仅允许该模型并自动停用" % (model_name, item["name"]),
            {"reason": "model_delete", "model_id": model_id, "model_name": model_name},
            ip=request_ip(request),
        )
    for item in unrestricted_tokens:
        audit(
            db, admin, "token.auto_unrestricted", "token", item["id"],
            "模型「%s」已删除，原「全模型」令牌「%s」转为不限模型" % (model_name, item["name"]),
            {"reason": "model_delete", "model_id": model_id, "model_name": model_name},
            ip=request_ip(request),
        )
    def _join_names(items: List[Dict[str, Any]]) -> str:
        names = [i["name"] or ("#%d" % i["id"]) for i in items]
        if len(names) > 5:
            return "、".join(names[:5]) + " 等 %d 个" % len(names)
        return "、".join(names)

    message = "已删除模型「%s」" % model_name
    if auto_disabled_channels:
        message += "；已自动停用失去全部模型的渠道：%s" % _join_names(auto_disabled_channels)
    if auto_disabled_tokens:
        message += "；已自动停用仅允许该模型的令牌：%s" % _join_names(auto_disabled_tokens)
    if unrestricted_tokens:
        message += "；%d 个原「全模型」令牌已改为不限模型" % len(unrestricted_tokens)
    result: Dict[str, Any] = {"ok": True, "message": message}
    if auto_disabled_channels:
        result["disabled_channels"] = auto_disabled_channels
    if auto_disabled_tokens:
        result["disabled_tokens"] = auto_disabled_tokens
    if unrestricted_tokens:
        result["unrestricted_tokens"] = unrestricted_tokens
    return result


@router.post("/models/estimate")
def estimate_model_price(
    request: Request,
    payload: Dict[str, Any] = Body(...),
    admin: Dict[str, Any] = Depends(get_current_admin),
) -> Dict[str, Any]:
    db: Database = request.app.state.db
    body = body_dict(payload)
    cfg = billing.get_billing_config(db)
    qpu = get_quota_per_unit(db) or defaults.DEFAULT_QUOTA_PER_UNIT
    tz = get_timezone_offset(db)
    raw_mode = body.get("mode")
    mode = str(raw_mode).strip().lower() if raw_mode is not None else ""
    expression: Optional[str] = None
    if mode == "default":
        expression = cfg["default_expr"]
    elif body.get("preset_key") not in (None, ""):
        key = str(body.get("preset_key") or "").strip()
        preset = pricing_presets.PRESET_BY_KEY.get(key)
        if preset is None:
            raise ApiError(400, "pricing.preset_key 无效：未知的计费预设「%s」" % key, "invalid_preset_key")
        expression = preset["expression"]
    elif body.get("expression") not in (None, ""):
        raw_expr = body.get("expression")
        if not isinstance(raw_expr, str) or not raw_expr.strip():
            raise ApiError(400, "pricing.expression 不能为空", "invalid_pricing_expression")
        expression = raw_expr.strip()
        try:
            billing.validate_expr(expression)
        except Exception as exc:
            message = getattr(exc, "message", None) or str(exc) or "计费表达式无效"
            raise ApiError(400, "pricing.expression 无效：%s" % message, "invalid_pricing_expression")
    elif mode in ("preset", "custom"):
        if mode == "preset":
            raise ApiError(400, "pricing.preset_key 不能为空", "invalid_preset_key")
        raise ApiError(400, "pricing.expression 不能为空", "invalid_pricing_expression")
    else:
        raise ApiError(400, "请提供 expression、preset_key 或 mode=default", "invalid_request")
    sample = pricing_presets.sample_for(expression, qpu, at=_now(), tz_offset=tz)
    return {"expression": expression, "sample": sample}
