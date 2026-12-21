"""Display snapshots ("tombstones") for hard-deleted admin entities.

Employees, API keys and channels are still really deleted from their tables:
credentials are revoked immediately, unique usernames / channel names / token
keys are freed for reuse, and the foreign-key cascades (tokens + subscriptions
of an employee) keep working exactly as before.  A tiny snapshot row in
``deleted_entities`` lets historical usage records show the deleted object as
``名称（已删除）`` — the same idea as the DeepSeek platform's usage breakdown,
where a removed API key stays visible in old bills with a “已删除” marker.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

from .auth import mask_key

logger = logging.getLogger("myapi.tombstones")

DELETED_MARK = "（已删除）"

EMPLOYEE = "employee"
TOKEN = "token"
CHANNEL = "channel"
MODEL = "model"


def _record(
    conn: Any,
    entity_type: str,
    entity_id: Any,
    name: Any,
    extra: Any = "",
    parent_id: Any = 0,
    now: Any = 0,
    actor: Optional[int] = None,
) -> None:
    conn.execute(
        "INSERT INTO deleted_entities(entity_type, entity_id, name, extra, parent_id, deleted_at, deleted_by) "
        "VALUES(?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(entity_type, entity_id) DO UPDATE SET "
        "name=excluded.name, extra=excluded.extra, parent_id=excluded.parent_id, "
        "deleted_at=excluded.deleted_at, deleted_by=excluded.deleted_by",
        (
            str(entity_type),
            int(entity_id),
            str(name or ""),
            str(extra or ""),
            int(parent_id or 0),
            int(now or 0),
            int(actor) if actor is not None else None,
        ),
    )


def record_employee(conn: Any, user: Dict[str, Any], now: Any = 0, actor: Optional[int] = None) -> None:
    """Snapshot a user row before it is hard-deleted (display name + username)."""
    display = str(user.get("display_name") or user.get("username") or "").strip()
    _record(conn, EMPLOYEE, user.get("id"), display, user.get("username") or "", 0, now, actor)


def record_token(conn: Any, token: Dict[str, Any], now: Any = 0, actor: Optional[int] = None) -> None:
    """Snapshot a token row; only the masked key is kept, never the secret."""
    _record(
        conn,
        TOKEN,
        token.get("id"),
        token.get("name") or "",
        mask_key(str(token.get("key") or "")),
        token.get("user_id") or 0,
        now,
        actor,
    )


def record_channel(conn: Any, channel: Dict[str, Any], now: Any = 0, actor: Optional[int] = None) -> None:
    _record(
        conn,
        CHANNEL,
        channel.get("id"),
        channel.get("name") or "",
        channel.get("provider") or "",
        0,
        now,
        actor,
    )


def record_model(conn: Any, model: Dict[str, Any], now: Any = 0, actor: Optional[int] = None) -> None:
    """Snapshot a deleted model.

    Usage logs store the model *name* (not an id), so the tombstone is keyed
    by the model's id but carries the name; readers match log.model_name
    against these names.  If a model with the same name is created again the
    name counts as live and old logs stop showing the marker.
    """
    _record(
        conn,
        MODEL,
        model.get("id"),
        model.get("model_name") or "",
        model.get("display_name") or "",
        0,
        now,
        actor,
    )


def backfill_orphans(db: Any) -> None:
    """One-time migration: tombstones for log ids whose row vanished earlier.

    Databases written before tombstones existed can already contain logs that
    reference a deleted employee / API key / channel (deleted via an older
    MyAPI or imported from a legacy gateway).  Their names were never kept, so insert
    generic tombstones (empty name) once; records then read "#id（已删除）" and
    the ids also show up in the dashboard filter menus.  Fast: index lookups
    only (measured < 0.1 s on the 88k-row deployment DB).  Never fatal.
    """
    try:
        done = db.scalar(
            "SELECT value FROM options WHERE key='schema.tombstone_backfill'", default=None
        )
        if str(done or "") == "1":
            return
    except Exception:
        return
    try:
        # API keys: remember the owning employee so the dashboard can group
        # and filter the deleted key under its (possibly also deleted) owner.
        db.execute(
            "INSERT OR IGNORE INTO deleted_entities"
            "(entity_type, entity_id, name, extra, parent_id, deleted_at, deleted_by) "
            "SELECT 'token', l.token_id, '', '', COALESCE(MAX(l.user_id), 0), 0, NULL "
            "FROM logs l WHERE l.token_id IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM tokens t WHERE t.id = l.token_id) "
            "GROUP BY l.token_id"
        )
        for entity_type, column, table in (
            (EMPLOYEE, "user_id", "users"),
            (CHANNEL, "channel_id", "channels"),
        ):
            db.execute(
                "INSERT OR IGNORE INTO deleted_entities"
                "(entity_type, entity_id, name, extra, parent_id, deleted_at, deleted_by) "
                "SELECT '%s', l.%s, '', '', 0, 0, NULL FROM logs l "
                "WHERE l.%s IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM %s x WHERE x.id = l.%s) "
                "GROUP BY l.%s" % (entity_type, column, column, table, column, column)
            )
        db.execute(
            "INSERT INTO options(key, value, updated_at) VALUES('schema.tombstone_backfill', '1', ?) "
            "ON CONFLICT(key) DO UPDATE SET value='1', updated_at=excluded.updated_at",
            (int(time.time()),),
        )
    except Exception:
        logger.exception("tombstone backfill failed (non-fatal)")
