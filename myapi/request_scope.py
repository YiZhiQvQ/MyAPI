"""Per-request SQLite connection scope for MyAPI.

A pure ASGI middleware opens a :class:`RequestScope` for the whole HTTP
request lifetime (including streamed response bodies) and closes every
connection it handed out when the request finishes.  :class:`myapi.db.Database`
reuses one connection per thread inside that scope, so a relay request that
used to open 20+ SQLite connections now opens one (two when FastAPI runs a
sync endpoint in a worker thread in addition to the ASGI thread).

Design notes
------------
* **Scope is a ContextVar**, so it follows the request task and is copied by
  anyio/FastAPI into sync-endpoint worker threads.  The scope object itself is
  shared (a mutable container); connections are stored per thread id.
* **Connection ownership**:
  - created on the request's own event-loop thread -> ``check_same_thread=True``
    (created, used and closed by the middleware's thread);
  - created inside a sync-endpoint worker thread -> ``check_same_thread=False``
    so the (already finished) worker's connection can be closed by the
    middleware; it is only ever used by that one worker thread while the
    request runs, and is closed only after the route returned.
* **No scope** (scripts, unit tests, background scheduler, callbacks that
  outlive the request) -> ``Database`` keeps the old behaviour: a short-lived
  connection per operation.  A scope that was closed is also treated as
  absent, so late callbacks never touch a closed connection.
* The option cache lives on the scope too (invalidated on write); every
  request still reads each option at most once, and no value is shared
  between requests, so direct SQL updates in tests/CLI are always visible.
"""

from __future__ import annotations

import contextvars
import logging
import sqlite3
import threading
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("myapi.db")

_OPTION_CACHE_PREFIX = "opt"


class RequestScope:
    """Holds the connections (one per thread) and small caches of one request."""

    __slots__ = ("owner_thread", "conns", "cache", "closed", "_lock")

    def __init__(self, owner_thread: Optional[int] = None) -> None:
        self.owner_thread = int(owner_thread) if owner_thread is not None else threading.get_ident()
        self.conns: Dict[int, sqlite3.Connection] = {}
        self.cache: Dict[Any, Any] = {}
        self.closed = False
        self._lock = threading.Lock()

    def connection(self, factory: Callable[[bool], sqlite3.Connection]) -> sqlite3.Connection:
        """Return this thread's scoped connection, creating it on first use.

        ``factory(same_thread_as_owner)`` builds the sqlite3 connection.
        """
        tid = threading.get_ident()
        conn = self.conns.get(tid)
        if conn is not None:
            return conn
        with self._lock:
            if self.closed:
                raise sqlite3.ProgrammingError("request scope is closed")
            conn = self.conns.get(tid)
            if conn is None:
                conn = factory(tid == self.owner_thread)
                self.conns[tid] = conn
            return conn

    def close(self) -> None:
        """Close every connection created for this request (idempotent)."""
        with self._lock:
            if self.closed:
                return
            self.closed = True
            conns = list(self.conns.values())
            self.conns.clear()
            self.cache.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:  # pragma: no cover - best-effort cleanup
                logger.debug("error closing scoped sqlite connection", exc_info=True)

    def option_get(self, db_path: Any, key: str, default: Any = None) -> Any:
        return self.cache.get((_OPTION_CACHE_PREFIX, str(db_path), key), default)

    def option_has(self, db_path: Any, key: str) -> bool:
        return (_OPTION_CACHE_PREFIX, str(db_path), key) in self.cache

    def option_set(self, db_path: Any, key: str, value: Any) -> None:
        self.cache[(_OPTION_CACHE_PREFIX, str(db_path), key)] = value

    def option_invalidate(self, db_path: Any, key: Optional[str] = None) -> None:
        if key is None:
            prefix = (_OPTION_CACHE_PREFIX, str(db_path))
            for k in [k for k in self.cache if isinstance(k, tuple) and k[:2] == prefix]:
                self.cache.pop(k, None)
        else:
            self.cache.pop((_OPTION_CACHE_PREFIX, str(db_path), key), None)


_current_scope: contextvars.ContextVar[Optional[RequestScope]] = contextvars.ContextVar(
    "myapi_request_scope", default=None
)


def current_scope() -> Optional[RequestScope]:
    """Return the active request scope, or ``None`` outside an HTTP request."""
    return _current_scope.get()


class RequestScopeMiddleware:
    """Pure ASGI middleware: open a scope for the entire request/response life."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        request_scope = RequestScope(threading.get_ident())
        token = _current_scope.set(request_scope)
        try:
            await self.app(scope, receive, send)
        finally:
            try:
                _current_scope.reset(token)
            finally:
                request_scope.close()


def install_request_scope(app: Any) -> None:
    """Install the middleware on a FastAPI/Starlette app (no-op if repeated)."""
    try:
        app.add_middleware(RequestScopeMiddleware)
    except Exception:  # pragma: no cover - already started or unsupported app
        logger.exception("failed to install RequestScopeMiddleware")
