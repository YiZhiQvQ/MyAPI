"""Model catalogue synchronization and automatic token authorization.

The ``models`` table is the source of truth for the model-management API.
This module keeps it in sync with legacy/imported channel and billing
configuration and maintains the "all models" intent of tokens whose
``model_limits`` covered every previously enabled model.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import auth, channels as channel_models, defaults
from .db import Database
from .timeutil import now_ts

MODEL_DESCRIPTION_CHANNEL = "由渠道配置自动登记"
MODEL_DESCRIPTION_BILLING = "由计费配置自动登记"
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,63}$")
logger = logging.getLogger(__name__)


def is_valid_model_name(name: Any) -> bool:
    """Single source of truth for model-name syntax (auto-register + admin API)."""
    return isinstance(name, str) and bool(MODEL_NAME_RE.match(name))


def _select(obj: Any, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
    """Run a SELECT against a Database or a raw sqlite3 connection."""
    if hasattr(obj, "query"):
        return [dict(r) for r in obj.query(sql, params)]
    cur = obj.execute(sql, params)
    cols = [d[0] for d in (cur.description or [])]
    out: List[Dict[str, Any]] = []
    for row in cur.fetchall():
        if isinstance(row, dict):
            out.append(dict(row))
        else:
            out.append({name: row[idx] for idx, name in enumerate(cols)})
    return out


def _exec(obj: Any, sql: str, params: Sequence[Any] = ()) -> Any:
    return obj.execute(sql, params)


def provider_label(provider_key: Any) -> str:
    key = str(provider_key or "")
    try:
        from . import providers

        for entry in providers.provider_catalog():
            if entry.get("key") == key:
                return str(entry.get("label") or key)
    except Exception:
        pass
    return key or "未知"


def parse_limit_names(raw: Any) -> List[str]:
    """Ordered, de-duplicated token model limits (CSV / JSON list)."""
    names = auth.parse_model_limits(raw)
    out: List[str] = []
    for name in names:
        text = str(name).strip()
        if text and text not in out:
            out.append(text)
    return out


def enabled_model_names(obj: Any) -> List[str]:
    rows = _select(obj, "SELECT model_name FROM models WHERE enabled=1 ORDER BY id")
    return [str(r["model_name"]) for r in rows if r.get("model_name")]


def _option_json(obj: Any, key: str, default: Any) -> Any:
    rows = _select(obj, "SELECT value FROM options WHERE key=?", (key,))
    if not rows:
        return default
    try:
        return json.loads(rows[0].get("value") or "")
    except (ValueError, TypeError):
        return default


def strict_limit_token_ids(obj: Any) -> Set[int]:
    """Token ids imported with an explicit whitelist (never auto-extended).

    legacy gateway tokens with ``model_limits_enabled=1`` and a non-empty, non-``*``
    list are explicit whitelists, even when that list happened to cover every
    model that existed at import time.  The importer records those ids in
    ``system.strict_token_model_limits`` so adding a model later cannot widen
    imported permissions.
    """
    raw = _option_json(obj, "system.strict_token_model_limits", [])
    out: Set[int] = set()
    if isinstance(raw, list):
        for item in raw:
            try:
                out.add(int(item))
            except (TypeError, ValueError, OverflowError):
                continue
    return out


def suppressed_auto_model_names(obj: Any) -> Set[str]:
    """Model names the importer must not auto-register from billing config.

    Source models that were soft-deleted/disabled are not active in legacy gateway, so
    resurrecting them just because an old pricing expression remains in
    ``billing.expressions`` would expose deleted models again.
    """
    raw = _option_json(obj, "system.suppressed_auto_models", [])
    if not isinstance(raw, list):
        return set()
    return {str(item).strip() for item in raw if str(item or "").strip()}


def _billing_expressions(obj: Any) -> Dict[str, str]:
    """Read billing.expressions with the same fallback rules as get_billing_config."""
    fallback = {defaults.DEFAULT_MODEL_NAME: defaults.DEFAULT_BILLING_EXPR_MODEL}
    rows = _select(obj, "SELECT value FROM options WHERE key='billing.expressions'")
    if not rows:
        return fallback
    try:
        parsed = json.loads(rows[0].get("value") or "")
    except (ValueError, TypeError):
        return fallback
    if isinstance(parsed, dict):
        expressions = {
            key: value for key, value in parsed.items()
            if isinstance(key, str) and isinstance(value, str)
        }
        if parsed and not expressions:
            return fallback
        return expressions
    return fallback


def ensure_model_catalogue(db: Database, now: Optional[int] = None) -> Dict[str, Any]:
    """Auto-register channel/billing model names.

    Idempotent. Never deletes models or changes existing rows; newly registered
    rows are enabled/visible with display_name=model_name. ``*`` is ignored.
    Since v1.4.3 it never touches tokens: model restrictions are explicit
    whitelists, so new models are NOT appended to restricted tokens.
    """
    stamp = int(now) if now is not None else now_ts()
    skipped_invalid: List[str] = []
    registered: List[str] = []
    with db.transaction() as conn:
        existing_rows = _select(conn, "SELECT * FROM models ORDER BY id")
        existing = {str(r["model_name"]): r for r in existing_rows if r.get("model_name") is not None}
        suppressed = suppressed_auto_model_names(conn)

        candidates: List[Tuple[str, str]] = []
        seen = set(existing.keys())
        for channel in _select(conn, "SELECT * FROM channels ORDER BY id"):
            names = channel_models.parse_channel_models(channel)
            if "*" in names:
                # Wildcard channels route arbitrary names; their explicit names are
                # informational and must never be auto-registered (deleted models
                # would otherwise be resurrected on the next GET).
                continue
            for name in names:
                text = str(name or "").strip()
                if not text or text in seen:
                    continue
                seen.add(text)
                if not is_valid_model_name(text):
                    skipped_invalid.append(text)
                    logger.warning("Skip auto-registering invalid channel model name: %r", text)
                    continue
                candidates.append((text, MODEL_DESCRIPTION_CHANNEL))
        for key in _billing_expressions(conn):
            text = str(key or "").strip()
            if not text or text in seen or text in suppressed:
                continue
            seen.add(text)
            if not is_valid_model_name(text):
                skipped_invalid.append(text)
                logger.warning("Skip auto-registering invalid billing expression key: %r", text)
                continue
            candidates.append((text, MODEL_DESCRIPTION_BILLING))

        for name, description in candidates:
            _exec(
                conn,
                "INSERT OR IGNORE INTO models(model_name, display_name, description, enabled, visible, created_at) "
                "VALUES(?, ?, ?, 1, 1, ?)",
                (name, name, description, stamp),
            )
            row = _select(conn, "SELECT model_name FROM models WHERE model_name=?", (name,))
            if row:
                registered.append(name)
    return {
        "registered": registered,
        "tokens_updated": 0,  # kept for API compatibility; restrictions are explicit since v1.4.3
        "skipped_invalid": skipped_invalid,
    }


def model_bindings(
    channel_rows: Sequence[Dict[str, Any]],
    model_name: str,
) -> List[Dict[str, Any]]:
    """Explicit bindings + wildcard channels for one model, in channel id order."""
    out: List[Dict[str, Any]] = []
    for ch in sorted(channel_rows, key=lambda r: int(r.get("id") or 0)):
        names = channel_models.parse_channel_models(ch)
        wildcard = "*" in names
        if not wildcard and model_name not in names:
            continue
        mapping = channel_models.parse_model_mapping(ch)
        upstream = str(mapping.get(model_name, model_name) or model_name)
        out.append({
            "id": int(ch["id"]),
            "name": str(ch.get("name") or ""),
            "provider": str(ch.get("provider") or ""),
            "provider_label": provider_label(ch.get("provider")),
            "status": int(ch.get("status") or 0),
            "upstream_model": upstream,
            "wildcard": bool(wildcard),
        })
    return out


def has_usable_binding(channel_rows: Sequence[Dict[str, Any]], model_name: str) -> bool:
    """Enabled model binding rule: explicit binding (any status) or enabled ``*``."""
    for ch in channel_rows:
        names = channel_models.parse_channel_models(ch)
        if "*" in names:
            if int(ch.get("status") or 0) == 1:
                return True
        elif model_name in names:
            return True
    return False
