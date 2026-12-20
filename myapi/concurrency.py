"""In-process admission control for relay requests.

The gateway runs as a single uvicorn process.  Without a bound on concurrent
relay calls a runaway agent loop (or simply several employees starting long
streams at once) can exhaust the small deployment host memory budget, saturate the single
event loop, trigger upstream 429s and take everyone else down with it.  This
module adds a deliberately generous, configurable gate:

* one global limit for all in-flight relay requests;
* one limit per API token (so a single employee cannot occupy every slot);
* a bounded queue wait; requests that cannot be admitted in time receive a
  protocol-native HTTP 429 (``concurrency_limited``) with ``Retry-After``.

A slot is held for the whole lifetime of the request, including the complete
SSE response (billing finalisation included), and is released on normal
completion, upstream failure, cancellation and client disconnect.

The gate is intentionally independent from the per-user budget reservation
(``relay._BudgetReservations``): admission control runs *before* the budget
hold is acquired, so a queued request never reserves quota in advance.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

# Defaults chosen for a ~20 person team: generous for normal usage (20 people
# each running one stream leaves most of the global budget free) while still
# bounding a single runaway agent/key and protecting the single event loop.
DEFAULT_CONCURRENCY_ENABLED = True
DEFAULT_MAX_CONCURRENT_GLOBAL = 64
DEFAULT_MAX_CONCURRENT_PER_TOKEN = 24
DEFAULT_CONCURRENCY_QUEUE_TIMEOUT_SEC = 45.0


@dataclass(frozen=True)
class ConcurrencyConfig:
    enabled: bool = DEFAULT_CONCURRENCY_ENABLED
    global_limit: int = DEFAULT_MAX_CONCURRENT_GLOBAL
    per_token_limit: int = DEFAULT_MAX_CONCURRENT_PER_TOKEN
    queue_timeout: float = DEFAULT_CONCURRENCY_QUEUE_TIMEOUT_SEC

    @classmethod
    def from_settings(cls, settings: Any) -> "ConcurrencyConfig":
        """Read limits from a Settings-like object, tolerating missing fields."""

        def _int(name: str, default: int) -> int:
            try:
                value = int(getattr(settings, name, default))
            except (TypeError, ValueError, OverflowError):
                return default
            return max(1, value)

        def _float(name: str, default: float) -> float:
            try:
                value = float(getattr(settings, name, default))
            except (TypeError, ValueError, OverflowError):
                return default
            if value != value or value in (float("inf"), float("-inf")):
                return default
            return max(0.0, value)

        enabled = getattr(settings, "concurrency_enabled", DEFAULT_CONCURRENCY_ENABLED)
        if isinstance(enabled, str):
            enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
        return cls(
            enabled=bool(enabled),
            global_limit=_int("max_concurrent_global", DEFAULT_MAX_CONCURRENT_GLOBAL),
            per_token_limit=_int("max_concurrent_per_token", DEFAULT_MAX_CONCURRENT_PER_TOKEN),
            queue_timeout=_float("concurrency_queue_timeout_sec", DEFAULT_CONCURRENCY_QUEUE_TIMEOUT_SEC),
        )


class ConcurrencyLimitExceeded(Exception):
    """Raised when a request cannot be admitted within the queue wait."""

    def __init__(self, reason: str, waited_ms: int = 0, limit: int = 0) -> None:
        super().__init__(reason)
        self.reason = reason  # "global" | "per_token"
        self.waited_ms = int(waited_ms)
        self.limit = int(limit)


class ConcurrencyLease:
    """One admitted relay request.  ``release`` is idempotent and exception-safe."""

    __slots__ = ("_gate", "token_id", "waited_ms", "_global_held", "_token_held", "_released")

    def __init__(
        self,
        gate: "ConcurrencyGate",
        token_id: Optional[int],
        *,
        waited_ms: int = 0,
        global_held: bool = False,
        token_held: bool = False,
    ) -> None:
        self._gate = gate
        self.token_id = token_id
        self.waited_ms = int(waited_ms)
        self._global_held = bool(global_held)
        self._token_held = bool(token_held)
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._gate._release(self)

    def __enter__(self) -> "ConcurrencyLease":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


class ConcurrencyGate:
    """Global + per-token in-flight limits with a bounded FIFO queue wait."""

    def __init__(self, config: Optional[ConcurrencyConfig] = None) -> None:
        self.config = config or ConcurrencyConfig()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._global_sem: Optional[asyncio.Semaphore] = None
        self._token_sems: Dict[int, asyncio.Semaphore] = {}
        self._token_inflight: Dict[int, int] = {}
        self._in_flight = 0
        self._waiting = 0
        self._peak = 0
        self._completed = 0
        self._rejected = 0
        self._queued_total = 0
        self._max_wait_ms = 0

    # -- loop handling --------------------------------------------------
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """Bind semaphores to the running loop.

        Production has exactly one event loop for the process lifetime.  Tests
        (and embedded ASGI servers) may create a fresh loop for each request;
        when no request from the previous loop is still active we rebuild the
        primitives for the new loop so a stale binding can never leak a slot.
        """
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return loop
        if self._loop is not None and (self._in_flight or self._waiting):
            # A live request from another loop should never happen in this
            # single-process design; do not silently corrupt its slot.
            raise RuntimeError("ConcurrencyGate used from two event loops simultaneously")
        self._loop = loop
        self._global_sem = asyncio.Semaphore(self.config.global_limit)
        self._token_sems = {}
        self._token_inflight = {}
        return loop

    def _sem_for_token(self, token_id: int) -> asyncio.Semaphore:
        sem = self._token_sems.get(token_id)
        if sem is None:
            sem = asyncio.Semaphore(self.config.per_token_limit)
            self._token_sems[token_id] = sem
        return sem

    async def _acquire_sem(
        self, sem: asyncio.Semaphore, deadline: float
    ) -> bool:
        """Acquire ``sem`` before ``deadline``; return False on timeout.

        The unlocked fast path never yields, so two coroutines cannot both pass
        a ``locked()`` check and oversubscribe a slot (single event loop).
        """
        if not sem.locked():
            await sem.acquire()
            return True
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return False
        try:
            await asyncio.wait_for(sem.acquire(), timeout=remaining)
            return True
        except asyncio.TimeoutError:
            return False

    async def acquire(self, token_id: Optional[int]) -> ConcurrencyLease:
        """Admit one request or raise :class:`ConcurrencyLimitExceeded`.

        ``token_id`` may be ``None`` (e.g. a synthetic caller); only the global
        limit applies then.  Disabled gates still count in-flight calls for
        observability but never queue or reject.
        """
        loop = self._ensure_loop()
        cfg = self.config
        start = loop.time()
        waited_ms = 0
        token_held = False
        global_held = False

        if not cfg.enabled:
            self._begin_request(token_id, waited_ms=0)
            return ConcurrencyLease(self, token_id, waited_ms=0)

        deadline = start + cfg.queue_timeout
        self._waiting += 1
        try:
            try:
                if token_id is not None:
                    sem = self._sem_for_token(int(token_id))
                    if not await self._acquire_sem(sem, deadline):
                        waited_ms = int(round((loop.time() - start) * 1000))
                        raise ConcurrencyLimitExceeded("per_token", waited_ms, cfg.per_token_limit)
                    token_held = True
                if not await self._acquire_sem(self._global_sem, deadline):  # type: ignore[arg-type]
                    waited_ms = int(round((loop.time() - start) * 1000))
                    raise ConcurrencyLimitExceeded("global", waited_ms, cfg.global_limit)
                global_held = True
            except ConcurrencyLimitExceeded:
                waited_ms = int(round((loop.time() - start) * 1000))
                if token_held:
                    self._release_raw_token(token_id)
                if global_held:
                    self._global_sem.release()  # type: ignore[union-attr]
                self._rejected += 1
                if waited_ms > self._max_wait_ms:
                    self._max_wait_ms = waited_ms
                raise
        finally:
            self._waiting -= 1

        waited_ms = int(round((loop.time() - start) * 1000))
        if waited_ms > 0:
            self._queued_total += 1
            if waited_ms > self._max_wait_ms:
                self._max_wait_ms = waited_ms
        self._begin_request(token_id, waited_ms=waited_ms)
        return ConcurrencyLease(
            self,
            token_id,
            waited_ms=waited_ms,
            global_held=True,
            token_held=token_held,
        )

    def _begin_request(self, token_id: Optional[int], *, waited_ms: int) -> None:
        self._in_flight += 1
        if self._in_flight > self._peak:
            self._peak = self._in_flight
        if token_id is not None:
            key = int(token_id)
            self._token_inflight[key] = self._token_inflight.get(key, 0) + 1

    def _release_raw_token(self, token_id: Optional[int]) -> None:
        if token_id is None:
            return
        sem = self._token_sems.get(int(token_id))
        if sem is not None:
            sem.release()

    def _release(self, lease: ConcurrencyLease) -> None:
        if lease._token_held:
            self._release_raw_token(lease.token_id)
        if lease._global_held and self._global_sem is not None:
            self._global_sem.release()
        self._in_flight = max(0, self._in_flight - 1)
        if lease.token_id is not None:
            key = int(lease.token_id)
            count = self._token_inflight.get(key, 0) - 1
            if count > 0:
                self._token_inflight[key] = count
            else:
                self._token_inflight.pop(key, None)
        self._completed += 1

    # -- observability --------------------------------------------------
    def stats(self) -> Dict[str, Any]:
        cfg = self.config
        return {
            "enabled": bool(cfg.enabled),
            "in_flight": int(self._in_flight),
            "waiting": int(self._waiting),
            "peak": int(self._peak),
            "completed": int(self._completed),
            "rejected": int(self._rejected),
            "queued_total": int(self._queued_total),
            "max_wait_ms": int(self._max_wait_ms),
            "active_tokens": len(self._token_inflight),
            "global_limit": int(cfg.global_limit),
            "per_token_limit": int(cfg.per_token_limit),
            "queue_timeout_sec": float(cfg.queue_timeout),
        }


def default_stats(settings: Any = None) -> Dict[str, Any]:
    """Stats-shaped payload for an app that has not created a gate yet."""
    cfg = ConcurrencyConfig.from_settings(settings) if settings is not None else ConcurrencyConfig()
    return {
        "enabled": bool(cfg.enabled),
        "in_flight": 0,
        "waiting": 0,
        "peak": 0,
        "completed": 0,
        "rejected": 0,
        "queued_total": 0,
        "max_wait_ms": 0,
        "active_tokens": 0,
        "global_limit": int(cfg.global_limit),
        "per_token_limit": int(cfg.per_token_limit),
        "queue_timeout_sec": float(cfg.queue_timeout),
    }


__all__ = [
    "ConcurrencyConfig",
    "ConcurrencyGate",
    "ConcurrencyLease",
    "ConcurrencyLimitExceeded",
    "DEFAULT_CONCURRENCY_ENABLED",
    "DEFAULT_CONCURRENCY_QUEUE_TIMEOUT_SEC",
    "DEFAULT_MAX_CONCURRENT_GLOBAL",
    "DEFAULT_MAX_CONCURRENT_PER_TOKEN",
    "default_stats",
]
