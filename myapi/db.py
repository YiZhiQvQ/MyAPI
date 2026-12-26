"""SQLite access helpers.

Normally one short-lived connection is opened per operation (scripts, tests,
background tasks).  Inside an HTTP request the pure-ASGI
``RequestScopeMiddleware`` sets a :class:`myapi.request_scope.RequestScope`;
then each thread of that request reuses a single connection which is closed
when the request (including its streamed body) finishes.  That removes the
connect/PRAGMA overhead that dominated relay latency while keeping the
no-scope behaviour unchanged.  Options read via :func:`get_option` are cached
on the request scope (per request only; invalidated on write), so repeated
timezone / billing reads inside one request cost a single SQL query.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from . import defaults
from .request_scope import current_scope
from .timeutil import now_ts

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {key: row[key] for key in row.keys()}


def _trace_scoped_sql(scope: Any, path: Any, sql: str) -> None:
    """Invalidate request-scoped option cache when an option row is written.

    Runs as a sqlite trace callback on scoped connections only.  It lets raw
    SQL writes (e.g. admin settings' transaction) invalidate the per-request
    option cache without needing every writer to call a helper.  Statements
    touching other tables are ignored, so normal relay log/usage writes do not
    drop the cached timezone/billing values.
    """
    try:
        text = str(sql or "")
        head = text.lstrip()[:12].upper()
        if "OPTIONS" in text.upper() and (
            head.startswith("INSERT") or head.startswith("UPDATE")
            or head.startswith("DELETE") or head.startswith("REPLACE")
        ):
            scope.option_invalidate(path)
    except Exception:  # pragma: no cover - a trace callback must never raise
        pass


class Database:
    def __init__(self, path: Any, *, admin_cache_kb: int = 8192):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Page cache for synchronous admin-request connections (see _acquire).
        self.admin_cache_kb = max(256, int(admin_cache_kb or 8192))

    def _new_connection(
        self, check_same_thread: bool = True, cache_size_kb: Optional[int] = None
    ) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.path), timeout=30.0, isolation_level=None,
            check_same_thread=check_same_thread,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA synchronous = NORMAL")
        # v1.6.0: keep the -wal sidecar from lingering at its high-water mark
        # after a checkpoint (it is truncated on the next checkpoint once the
        # limit is exceeded).  Maintenance also runs wal_checkpoint(TRUNCATE).
        try:
            conn.execute("PRAGMA journal_size_limit = 67108864")
        except Exception:  # pragma: no cover - old sqlite fallback
            pass
        if cache_size_kb:
            # Request-scoped connections are held for the whole request (and a
            # long stream); keep each connection's page cache small so a burst
            # of 50 concurrent requests cannot multiply the default 2 MB cache
            # into a large RSS spike.  SQLite spills to the OS page cache as
            # needed, so throughput is unaffected for these small queries.
            try:
                conn.execute("PRAGMA cache_size = -%d" % int(cache_size_kb))
            except Exception:  # pragma: no cover - old sqlite fallback
                pass
        return conn

    def _acquire(self) -> Tuple[sqlite3.Connection, bool]:
        """Return ``(connection, owned)``.

        ``owned`` is True when the caller must close the connection after use
        (no request scope); False when it is the request-scoped shared
        connection.  A closed scope is treated as absent so callbacks that run
        after the request fall back to a fresh short-lived connection.
        """
        scope = current_scope()
        if scope is not None and not scope.closed:
            def _factory(same_thread: bool) -> sqlite3.Connection:
                # Relay/async connections are numerous under load -> small page
                # cache (256 KB each; 50 in-flight requests cap ~12.5 MB).
                # Sync admin connections (dashboard/logs) -> configurable cache
                # (default 8 MB; MYAPI_ADMIN_SQLITE_CACHE_KB).  The covering
                # log indexes make common aggregates fast; a 16 MB cache was
                # measured to leave 90-110 MB RSS after admin browsing because
                # freed per-request caches stay in glibc arenas, so 8 MB is the
                # safer default on the 1.75 GB deployment host (150 MB soft budget).
                conn = self._new_connection(
                    same_thread, cache_size_kb=256 if same_thread else self.admin_cache_kb
                )
                try:
                    conn.set_trace_callback(
                        lambda sql: _trace_scoped_sql(scope, self.path, sql)
                    )
                except Exception:  # pragma: no cover - tracing is optional
                    pass
                return conn

            try:
                return scope.connection(_factory), False
            except sqlite3.ProgrammingError:
                pass  # scope closed concurrently -> fall back to standalone
        return self._new_connection(True), True

    @staticmethod
    def _release(conn: sqlite3.Connection, owned: bool) -> None:
        if owned:
            try:
                conn.close()
            except Exception:  # pragma: no cover - best-effort cleanup
                pass

    def connect(self) -> sqlite3.Connection:
        """Return a connection.

        Outside a request scope this is a fresh short-lived connection owned by
        the caller (``conn.close()`` soon after).  Inside a request it is the
        request-scoped per-thread connection; callers must NOT close it.
        Product code uses the ``query/execute/read/transaction`` helpers, which
        honour this automatically; ``connect()`` is kept for tooling/tests.
        """
        return self._acquire()[0]

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn, owned = self._acquire()
        try:
            yield conn
        finally:
            self._release(conn, owned)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn, owned = self._acquire()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            self._release(conn, owned)

    def init_schema(self, schema_path: Optional[Path] = None) -> None:
        path = Path(schema_path) if schema_path else SCHEMA_PATH
        sql = path.read_text(encoding="utf-8")
        conn, owned = self._acquire()
        try:
            # New databases start in incremental auto-vacuum mode so later
            # retention deletes can release pages without a full VACUUM.  On an
            # existing DB this pragma only takes effect after the next VACUUM
            # (the maintenance job performs that one-time conversion).  It must
            # be set *before* the first table (and before WAL creates the file)
            # for SQLite to pick it up on a brand-new database.
            try:
                conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            except Exception:  # pragma: no cover - old sqlite fallback
                pass
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(sql)
            # executescript may reset pragmas; ensure WAL persisted.
            conn.execute("PRAGMA journal_mode = WAL")
        finally:
            self._release(conn, owned)

    def executescript(self, sql: str) -> None:
        conn, owned = self._acquire()
        try:
            conn.executescript(sql)
        finally:
            self._release(conn, owned)

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        conn, owned = self._acquire()
        try:
            cur = conn.execute(sql, tuple(params))
            return [_row_to_dict(row) for row in cur.fetchall()]
        finally:
            self._release(conn, owned)

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        conn, owned = self._acquire()
        try:
            row = conn.execute(sql, tuple(params)).fetchone()
            return _row_to_dict(row) if row is not None else None
        finally:
            self._release(conn, owned)

    def scalar(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        conn, owned = self._acquire()
        try:
            row = conn.execute(sql, tuple(params)).fetchone()
            if row is None or row[0] is None:
                return default
            return row[0]
        finally:
            self._release(conn, owned)

    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """Run one autocommit statement; return lastrowid."""
        conn, owned = self._acquire()
        try:
            cur = conn.execute(sql, tuple(params))
            return int(cur.lastrowid or 0)
        finally:
            self._release(conn, owned)

    def execute_rowcount(self, sql: str, params: Sequence[Any] = ()) -> int:
        conn, owned = self._acquire()
        try:
            cur = conn.execute(sql, tuple(params))
            return int(cur.rowcount or 0)
        finally:
            self._release(conn, owned)

    def table_columns(self, table: str) -> List[str]:
        rows = self.query("PRAGMA table_info(%s)" % table)
        return [r["name"] for r in rows]

    def table_exists(self, table: str) -> bool:
        row = self.query_one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
        )
        return row is not None


def get_option(db: Database, key: str, default: Optional[str] = None) -> Optional[str]:
    scope = current_scope()
    if scope is not None and not scope.closed:
        if scope.option_has(db.path, key):
            value = scope.option_get(db.path, key, None)
            return default if value is None else value
        row = db.query_one("SELECT value FROM options WHERE key=?", (key,))
        value = row["value"] if row is not None else None
        scope.option_set(db.path, key, value)
        return default if value is None else value
    row = db.query_one("SELECT value FROM options WHERE key=?", (key,))
    if row is None:
        return default
    return row["value"]


def set_option(db: Database, key: str, value: Any) -> None:
    now = now_ts()
    db.execute(
        "INSERT INTO options(key, value, updated_at) VALUES(?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, str(value), now),
    )
    scope = current_scope()
    if scope is not None and not scope.closed:
        scope.option_invalidate(db.path, key)


def get_json_option(db: Database, key: str, default: Any = None) -> Any:
    raw = get_option(db, key)
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def set_json_option(db: Database, key: str, value: Any) -> None:
    set_option(db, key, json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def get_int_option(db: Database, key: str, default: int) -> int:
    raw = get_option(db, key)
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def get_float_option(db: Database, key: str, default: float) -> float:
    raw = get_option(db, key)
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def get_timezone_offset(db: Database, default: int = 8) -> int:
    value = get_int_option(db, "timezone_offset", default)
    if value < -12 or value > 14:
        return default
    return value


def get_quota_per_unit(db: Database, default: int = 1_000_000) -> int:
    value = get_int_option(db, "billing.quota_per_unit", default)
    if value <= 0:
        return default
    return value


def seed_defaults(db: Database, settings: Any = None) -> None:
    """Seed idempotent defaults: options, default plan, my-model.

    On a brand-new database the four business defaults documented in
    ``.env.example`` (timezone, daily budget, auto-ban threshold/cooldown) come
    from ``Settings`` when provided; existing databases are never overwritten
    (``INSERT OR IGNORE``), and the admin UI remains the source of truth after
    the first start.  Direct callers that omit ``settings`` keep the historical
    constants, which preserves import/demo/test semantics.
    """
    now = now_ts()
    if settings is not None:
        tz_offset = getattr(settings, "timezone_offset", defaults.DEFAULT_TIMEZONE_OFFSET)
        daily_budget = getattr(settings, "default_daily_budget", defaults.DEFAULT_DAILY_BUDGET_YUAN)
        auto_ban_threshold = getattr(settings, "auto_ban_threshold", defaults.DEFAULT_AUTO_BAN_THRESHOLD)
        auto_ban_cooldown = getattr(settings, "auto_ban_cooldown", defaults.DEFAULT_AUTO_BAN_COOLDOWN)
    else:
        tz_offset = defaults.DEFAULT_TIMEZONE_OFFSET
        daily_budget = defaults.DEFAULT_DAILY_BUDGET_YUAN
        auto_ban_threshold = defaults.DEFAULT_AUTO_BAN_THRESHOLD
        auto_ban_cooldown = defaults.DEFAULT_AUTO_BAN_COOLDOWN
    try:
        tz_offset = int(tz_offset)
    except (TypeError, ValueError, OverflowError):
        tz_offset = defaults.DEFAULT_TIMEZONE_OFFSET
    try:
        daily_budget = float(daily_budget)
    except (TypeError, ValueError, OverflowError):
        daily_budget = float(defaults.DEFAULT_DAILY_BUDGET_YUAN)
    if daily_budget < 0 or daily_budget != daily_budget:
        daily_budget = float(defaults.DEFAULT_DAILY_BUDGET_YUAN)
    try:
        auto_ban_threshold = max(1, int(auto_ban_threshold))
    except (TypeError, ValueError, OverflowError):
        auto_ban_threshold = defaults.DEFAULT_AUTO_BAN_THRESHOLD
    try:
        auto_ban_cooldown = max(0, int(auto_ban_cooldown))
    except (TypeError, ValueError, OverflowError):
        auto_ban_cooldown = defaults.DEFAULT_AUTO_BAN_COOLDOWN
    budget_yuan_text = _trim_number(daily_budget)
    option_defaults: List[Tuple[str, str]] = [
        ("site.name", defaults.DEFAULT_SITE_NAME),
        ("timezone_offset", str(tz_offset)),
        ("billing.quota_per_unit", str(defaults.DEFAULT_QUOTA_PER_UNIT)),
        ("billing.default_expr", defaults.DEFAULT_BILLING_FALLBACK),
        (
            "billing.expressions",
            json.dumps(
                {defaults.DEFAULT_MODEL_NAME: defaults.DEFAULT_BILLING_EXPR_MODEL},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        ),
        ("routing.auto_ban_threshold", str(auto_ban_threshold)),
        ("routing.auto_ban_cooldown_sec", str(auto_ban_cooldown)),
        ("default.daily_budget_yuan", budget_yuan_text),
    ]
    with db.transaction() as conn:
        for key, value in option_defaults:
            conn.execute(
                "INSERT OR IGNORE INTO options(key, value, updated_at) VALUES(?, ?, ?)",
                (key, value, now),
            )
        # Default subscription plan.
        default_plan_id = None
        raw_plan_id = conn.execute("SELECT value FROM options WHERE key='default_plan_id'").fetchone()
        if raw_plan_id is not None:
            try:
                default_plan_id = int(raw_plan_id["value"])
            except (TypeError, ValueError):
                default_plan_id = None
        if default_plan_id:
            found = conn.execute("SELECT id FROM subscription_plans WHERE id=?", (default_plan_id,)).fetchone()
            if found is None:
                default_plan_id = None
        if default_plan_id is None:
            row = conn.execute(
                "SELECT id FROM subscription_plans WHERE reset_period='day' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is not None:
                default_plan_id = int(row["id"])
            else:
                cur = conn.execute(
                    "INSERT INTO subscription_plans(name, amount_total, reset_period, price_cents, description, enabled, created_at) "
                    "VALUES(?, ?, 'day', 0, ?, 1, ?)",
                    (
                        "每日 ¥%s" % budget_yuan_text,
                        int(round(daily_budget * defaults.DEFAULT_QUOTA_PER_UNIT)),
                        "默认每日额度",
                        now,
                    ),
                )
                default_plan_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO options(key, value, updated_at) VALUES('default_plan_id', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (str(default_plan_id), now),
            )
        # my-model catalogue entry.  Seed it only once per database: once an
        # administrator deletes the default model (it has no usage and no
        # exclusive channel/token binding), a later restart must not silently
        # resurrect it.  Existing databases get the marker on first start and
        # keep their current row (INSERT OR IGNORE).
        seeded = conn.execute(
            "SELECT value FROM options WHERE key='system.default_model_seeded'"
        ).fetchone()
        if seeded is None:
            conn.execute(
                "INSERT OR IGNORE INTO models(model_name, display_name, description, enabled, visible, created_at) "
                "VALUES(?, ?, ?, 1, 1, ?)",
                (
                    defaults.DEFAULT_MODEL_NAME,
                    defaults.DEFAULT_MODEL_DISPLAY,
                    defaults.DEFAULT_MODEL_DESCRIPTION,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO options(key, value, updated_at) VALUES('system.default_model_seeded', '1', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (now,),
            )
        # v1.4.4 terminology rename: existing databases still carry the old
        # seeded description (old employee wording); refresh it to the new 成员
        # wording.  Only the default model whose description is still the
        # untouched seed sentence is migrated — custom descriptions are never
        # overwritten.  Matching by the shared suffix avoids spelling the old
        # term out in code.
        conn.execute(
            "UPDATE models SET description=? WHERE model_name=? AND description LIKE ?",
            (defaults.DEFAULT_MODEL_DESCRIPTION, defaults.DEFAULT_MODEL_NAME, "%统一入口，由渠道映射到上游模型"),
        )


def _trim_number(value: float) -> str:
    if float(value).is_integer():
        return str(int(value))
    return ("%f" % value).rstrip("0").rstrip(".")


def init_database(
    db: Database, schema_path: Optional[Path] = None, settings: Any = None
) -> None:
    db.init_schema(schema_path)
    seed_defaults(db, settings=settings)
    # Local import: tombstones -> auth -> db would cycle at module import time.
    try:
        from . import tombstones as _tombstones

        _tombstones.backfill_orphans(db)
    except Exception:  # a display-only migration must never block startup
        pass
    # v1.4.5: map legacy active daily/monthly subscriptions to flexible member
    # budget rules (1d/1m) for members that have no rules yet.  Idempotent; a
    # failure must never block startup (the legacy subscription gate remains as
    # the fallback).  Local import avoids a db <-> budgets import cycle.
    try:
        from . import budgets as _budgets

        _budgets.sync_legacy_subscription_rules(db)
    except Exception:
        import logging

        logging.getLogger("myapi.db").exception("budget rule sync from legacy subscriptions failed")
