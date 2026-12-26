"""ASGI admission-control middleware for the relay endpoints.

The middleware owns the concurrency lease for the *entire* HTTP request /
response lifecycle (including SSE streaming), so every code path in the relay
handler -- success, upstream error, validation error, raised exception,
cancellation and client disconnect -- releases its slot deterministically in a
``finally`` block.  Keeping this cross-cutting concern outside ``relay.py``
also avoids scattering release calls across dozens of early returns.

Only ``POST /v1/messages`` and ``POST /v1/chat/completions`` are gated.  API
authentication is read-only; when the key is invalid the request is passed to
the relay handler which returns the usual 401 (no slot consumed).  The
authenticated identity is cached in ``scope["state"]`` so the handler does not
need to query the token/user again.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Optional

from starlette.datastructures import Headers

from . import auth
from .concurrency import (
    ConcurrencyConfig,
    ConcurrencyGate,
    ConcurrencyLimitExceeded,
)
from .endpoints import ANTHROPIC_PATH, OPENAI_PATH
from .protocol_errors import (
    concurrency_error_response,
    error_response,
    maintenance_error_response,
)
from .security import apply_security_headers

logger = logging.getLogger("myapi.concurrency")

# Path -> protocol name used by the relay error formatter.
RELAY_PROTOCOLS = {ANTHROPIC_PATH: "anthropic", OPENAI_PATH: "openai"}


def gate_for(state: Any, settings: Any) -> ConcurrencyGate:
    """Return the app's gate, lazily creating one for bare/test harnesses."""
    gate = getattr(state, "concurrency_gate", None)
    if isinstance(gate, ConcurrencyGate):
        return gate
    gate = ConcurrencyGate(ConcurrencyConfig.from_settings(settings))
    try:
        state.concurrency_gate = gate
    except Exception:
        logger.debug("could not attach concurrency gate to app.state", exc_info=True)
    return gate


class ConcurrencyMiddleware:
    """Pure ASGI middleware: admit/queue relay calls, release on completion."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        protocol = RELAY_PROTOCOLS.get(str(scope.get("path") or ""))
        if scope.get("type") != "http" or protocol is None or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        app_obj = scope.get("app")
        state = getattr(app_obj, "state", None)
        db = getattr(state, "db", None)
        settings = getattr(state, "settings", None)
        request_id = "req_" + uuid.uuid4().hex[:24]

        if db is None:
            # Startup failed / bare harness without DB: let the handler respond
            # with its normal "service not initialised" error.
            await self.app(scope, receive, send)
            return

        # v1.6.0: database-maintenance gate.  It runs BEFORE authentication and
        # concurrency slot acquisition, so requests that wait for a maintenance
        # job do not hold a slot and are not counted in ``in_flight`` (the
        # maintenance worker uses in_flight to decide whether the exclusive
        # VACUUM is safe; counting waiters there would deadlock that decision).
        maint = getattr(state, "maintenance", None)

        def _paused() -> bool:
            return maint is not None and bool(getattr(maint, "relay_paused", False))

        async def _wait_for_maintenance() -> bool:
            """Wait (holding no lease) while a maintenance job pauses traffic."""
            if not _paused():
                return True
            try:
                return bool(await maint.wait_for_relay_slot())
            except Exception:
                logger.debug("maintenance gate wait failed; continuing", exc_info=True)
                return True

        def _maintenance_busy_response():
            try:
                retry = int(max(1, round(float(getattr(maint, "relay_wait_timeout", 90)) / 6.0)))
            except Exception:
                retry = 15
            response = maintenance_error_response(protocol, request_id, retry_after=min(30, retry))
            apply_security_headers(response.headers, no_store=True)
            return response

        if not await _wait_for_maintenance():
            await _maintenance_busy_response()(scope, receive, send)
            return

        raw_key = ""
        try:
            raw_key = auth.extract_api_key(Headers(scope=scope))
        except Exception:
            raw_key = ""

        auth_info: Optional[dict] = None
        if raw_key:
            try:
                auth_info = auth.authenticate_api_key(db, raw_key)
            except Exception:
                logger.exception("concurrency middleware: API-key lookup failed")
                auth_info = None
        if not auth_info:
            # Invalid/missing credentials are rejected by the handler (401) and
            # are never counted against the concurrency limits.
            await self.app(scope, receive, send)
            return

        gate = gate_for(state, settings)
        token = auth_info.get("token") or {}
        try:
            token_id = int(token["id"]) if token.get("id") is not None else None
            lease = None
            while True:
                # Re-check after authentication: maintenance may have started
                # while the API key was being verified.  Wait without a lease.
                if not await _wait_for_maintenance():
                    await _maintenance_busy_response()(scope, receive, send)
                    return
                lease = await gate.acquire(token_id)
                if not _paused():
                    break
                # The pause was set between the check above and acquiring the
                # lease.  Give the slot back (so in_flight reflects only
                # requests actually inside the relay handler), wait for the job
                # to finish, then retry admission.
                try:
                    lease.release()
                except Exception:
                    logger.exception("failed to release concurrency slot for %s", request_id)
                lease = None
        except ConcurrencyLimitExceeded as exc:
            response = concurrency_error_response(protocol, request_id, exc)
            apply_security_headers(response.headers, no_store=True)
            await response(scope, receive, send)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("concurrency gate failed; refusing request conservatively")
            response = error_response(
                protocol, 503, "服务繁忙，请稍后重试", "concurrency_unavailable",
                request_id=request_id,
            )
            apply_security_headers(response.headers, no_store=True)
            await response(scope, receive, send)
            return

        state_dict = scope.setdefault("state", {})
        try:
            # Reuse the already-authenticated identity in relay._handle_relay;
            # avoids a duplicate token/user query on every relay call.
            state_dict["myapi_auth"] = auth_info
            state_dict["myapi_request_id"] = request_id
            state_dict["concurrency_wait_ms"] = int(lease.waited_ms)
            await self.app(scope, receive, send)
        finally:
            try:
                lease.release()
            except Exception:
                logger.exception("failed to release concurrency slot for %s", request_id)


__all__ = ["ConcurrencyMiddleware", "RELAY_PROTOCOLS", "gate_for"]
