"""Background scheduler for scheduled Mods (interval + basic 5-field cron).

* One asyncio task checks due mods every ``tick_interval`` seconds (default 1s).
* Interval rules: due when ``now - last_run_at >= max(5, schedule_every)`` (never
  run -> due immediately).
* Cron rules: basic 5-field cron (minute hour day-of-month month day-of-week),
  evaluated in the configured local timezone; due only once per matching minute
  (``last_run_at < start of current minute``) so re-starting the scheduler does
  not run a cron rule twice in the same minute.
* ``tick()`` is public so tests (and admin tooling) can drive one scheduling
  pass deterministically without starting the background loop.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from ..db import Database, get_timezone_offset
from ..timeutil import now_ts, ts_to_local_datetime

logger = logging.getLogger("myapi.mods.scheduler")

MIN_SCHEDULE_EVERY = 5
CRON_FIELD_RANGES: Tuple[Tuple[str, int, int], ...] = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day", 1, 31),
    ("month", 1, 12),
    ("weekday", 0, 7),
)


class CronError(ValueError):
    """Invalid 5-field cron expression."""


# ---------------------------------------------------------------------------
# Basic 5-field cron
# ---------------------------------------------------------------------------

def _parse_cron_field(token: str, name: str, lo: int, hi: int) -> Set[int]:
    text = str(token).strip()
    if not text:
        raise CronError("cron 的 %s 字段为空" % name)
    values: Set[int] = set()
    for part in text.split(","):
        piece = part.strip()
        if not piece:
            raise CronError("cron 的 %s 字段存在空项: %r" % (name, token))
        step = 1
        base = piece
        if "/" in piece:
            base, _, step_text = piece.partition("/")
            if not step_text.strip().isdigit():
                raise CronError("cron 的 %s 字段步长无效: %r" % (name, piece))
            step = int(step_text.strip())
            if step <= 0:
                raise CronError("cron 的 %s 字段步长必须大于 0: %r" % (name, piece))
        base = base.strip()
        if base in ("*", "?"):
            if base == "?" and name not in ("day", "weekday"):
                raise CronError("cron 的 ? 只能用于 day 或 weekday 字段")
            start, end = lo, hi
        elif "-" in base:
            left, _, right = base.partition("-")
            left = left.strip()
            right = right.strip()
            if not left.isdigit() or not right.isdigit():
                raise CronError("cron 的 %s 字段范围无效: %r" % (name, piece))
            start, end = int(left), int(right)
            if start > end:
                raise CronError("cron 的 %s 字段范围起点大于终点: %r" % (name, piece))
            if start < lo or end > hi:
                raise CronError(
                    "cron 的 %s 字段超出范围（%d–%d）: %r" % (name, lo, hi, piece)
                )
        else:
            if not base.isdigit():
                raise CronError("cron 的 %s 字段无效: %r" % (name, piece))
            start = end = int(base)
            if start < lo or start > hi:
                raise CronError(
                    "cron 的 %s 字段超出范围（%d–%d）: %r" % (name, lo, hi, piece)
                )
        for value in range(start, end + 1, step):
            values.add(value)
    if not values:
        raise CronError("cron 的 %s 字段没有匹配值" % name)
    return values


def parse_cron(expr: Any) -> Dict[str, Any]:
    """Parse a 5-field cron expression; raises :class:`CronError` if invalid."""
    if not isinstance(expr, str):
        raise CronError("cron 表达式必须是字符串")
    text = expr.strip()
    fields = text.split()
    if len(fields) != 5:
        raise CronError(
            "cron 表达式需要 5 段（分 时 日 月 周，以空格分隔），当前 %d 段: %r" % (len(fields), expr)
        )
    parsed: Dict[str, Any] = {}
    for idx, (name, lo, hi) in enumerate(CRON_FIELD_RANGES):
        parsed[name] = _parse_cron_field(fields[idx], name, lo, hi)
    parsed["day_wild"] = fields[2].strip() in ("*", "?")
    parsed["weekday_wild"] = fields[4].strip() in ("*", "?")
    return parsed


def validate_cron(expr: Any) -> None:
    """Raise :class:`CronError` when ``expr`` is not a valid basic 5-field cron."""
    parse_cron(expr)


def cron_matches(expr: Any, ts: int, tz_offset: int = 8) -> bool:
    """Whether a 5-field cron expression matches the local time of ``ts``."""
    parsed = parse_cron(expr)
    local = ts_to_local_datetime(int(ts), int(tz_offset))
    minute = local.minute
    hour = local.hour
    day = local.day
    month = local.month
    # cron day-of-week: Sunday=0, Monday=1 ... Saturday=6 (7 is also Sunday).
    cron_dow = local.isoweekday() % 7
    if minute not in parsed["minute"]:
        return False
    if hour not in parsed["hour"]:
        return False
    if month not in parsed["month"]:
        return False
    dow_ok = cron_dow in parsed["weekday"] or (cron_dow == 0 and 7 in parsed["weekday"])
    dom_ok = day in parsed["day"]
    dom_wild = bool(parsed["day_wild"])
    dow_wild = bool(parsed["weekday_wild"])
    if dom_wild and dow_wild:
        return True
    if dom_wild:
        return dow_ok
    if dow_wild:
        return dom_ok
    # Vixie semantics: when both day fields are restricted, either may match.
    return dom_ok or dow_ok


# ---------------------------------------------------------------------------
# Due calculation
# ---------------------------------------------------------------------------

def is_mod_due(mod: Dict[str, Any], now: int, tz_offset: int = 8) -> bool:
    """Whether a scheduled mod is due at ``now`` based on its last run."""
    try:
        every = int(mod.get("schedule_every") or 0)
    except (TypeError, ValueError, OverflowError):
        every = 0
    raw_last = mod.get("last_run_at")
    last: Optional[int]
    if raw_last is None or raw_last == "":
        last = None
    else:
        try:
            last = int(raw_last)
        except (TypeError, ValueError, OverflowError):
            last = None
    cron = str(mod.get("cron_expr") or "").strip()
    now_i = int(now)
    if every > 0:
        interval = max(MIN_SCHEDULE_EVERY, every)
        if last is None:
            return True
        if last > now_i:
            return False  # clock skew / future last run: wait
        return (now_i - last) >= interval
    if cron:
        try:
            matched = cron_matches(cron, now_i, tz_offset)
        except CronError:
            return False
        if not matched:
            return False
        if last is None:
            return True
        minute_start = now_i - (now_i % 60)  # tz offsets are whole hours
        return last < minute_start
    return False


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

_active_scheduler: Any = None


def bind_scheduler(scheduler: Any) -> None:
    """Register the scheduler used for ``meta.scheduler`` in ``list_mods``."""
    global _active_scheduler
    _active_scheduler = scheduler


def get_active_scheduler() -> Any:
    return _active_scheduler


def get_scheduler_status() -> Dict[str, Any]:
    """Status of the most recently constructed/bound scheduler (safe default)."""
    sched = _active_scheduler
    if sched is not None:
        try:
            status = sched.status()
            if isinstance(status, dict):
                return status
        except Exception:
            pass
    return {"running": False, "last_tick_at": None, "tick_count": 0, "last_error": ""}


class ModScheduler:
    """asyncio background scheduler for scheduled mods."""

    def __init__(self, db: Database, settings: Any, engine: Any, tick_interval: float = 1.0) -> None:
        self.db = db
        self.settings = settings
        self.engine = engine
        try:
            interval = float(tick_interval)
        except (TypeError, ValueError, OverflowError):
            interval = 1.0
        self.tick_interval = interval if interval > 0 else 1.0
        self._task: Optional[asyncio.Task] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._running = False
        self._last_tick_at: Optional[int] = None
        self._tick_count = 0
        self._last_error = ""
        self._tick_lock: Optional[asyncio.Lock] = None
        self._tick_lock_loop: Any = None
        bind_scheduler(self)

    # -- status ----------------------------------------------------------

    def status(self) -> Dict[str, Any]:
        running = bool(
            self._running and self._task is not None and not getattr(self._task, "done", lambda: True)()
        )
        return {
            "running": running,
            "last_tick_at": self._last_tick_at,
            "tick_count": int(self._tick_count),
            "last_error": self._last_error or "",
        }

    # -- helpers ---------------------------------------------------------

    def _tz_offset(self) -> int:
        fallback = int(getattr(self.settings, "timezone_offset", 8) or 8)
        try:
            return get_timezone_offset(self.db, fallback)
        except Exception:
            return fallback

    def _get_tick_lock(self) -> asyncio.Lock:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - only called from coroutines
            loop = None
        if self._tick_lock is None or (loop is not None and self._tick_lock_loop is not loop):
            self._tick_lock = asyncio.Lock()
            self._tick_lock_loop = loop
        return self._tick_lock

    # -- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        """Start the background loop (idempotent).  Returns immediately."""
        if self._task is not None and not self._task.done():
            self._running = True
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover
            loop = asyncio.get_event_loop()
        self._stop_event = asyncio.Event()
        self._running = True
        self._last_error = ""
        self._task = loop.create_task(self._run_loop())

    async def stop(self) -> None:
        """Stop the background loop and wait for the current tick to finish."""
        event = self._stop_event
        task = self._task
        self._running = False
        if event is not None:
            try:
                event.set()
            except Exception:
                pass
        if task is not None:
            if not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
                except asyncio.TimeoutError:
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("scheduler task stopped with an error")
            else:
                try:
                    # Surface/consume any stored exception without raising.
                    task.exception()
                except Exception:
                    pass
        self._task = None
        self._stop_event = None
        self._running = False

    async def _run_loop(self) -> None:
        try:
            while self._stop_event is not None and not self._stop_event.is_set():
                try:
                    await self.tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # tick should not raise, but stay alive
                    self._last_error = "调度执行异常: %s" % (str(exc) or exc.__class__.__name__)
                    logger.exception("mod scheduler tick failed")
                if self._stop_event is None:
                    break
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.tick_interval)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # pragma: no cover - defensive
            self._last_error = "调度循环异常: %s" % (str(exc) or exc.__class__.__name__)
            logger.exception("mod scheduler loop crashed")
        finally:
            self._running = False

    # -- one scheduling pass --------------------------------------------

    async def tick(self, now: Optional[int] = None) -> List[Dict[str, Any]]:
        """Run one scheduling pass; returns results of mods that ran.

        Safe to call manually (tests / tooling); serialized with the background
        loop via a per-scheduler asyncio lock.  Exceptions are captured into
        ``status()["last_error"]`` and never propagate.
        """
        async with self._get_tick_lock():
            tick_now = int(now) if now is not None else now_ts()
            self._last_tick_at = tick_now
            self._tick_count += 1
            errors: List[str] = []
            results: List[Dict[str, Any]] = []
            try:
                tz = self._tz_offset()
                rows = self.db.query(
                    "SELECT * FROM mods WHERE enabled=1 AND trigger IN ('schedule','both') "
                    "AND kind IN ('builtin','declarative','javascript') ORDER BY priority ASC, id ASC"
                )
            except Exception as exc:
                self._last_error = "调度查询失败: %s" % (str(exc) or exc.__class__.__name__)
                logger.exception("mod scheduler failed to load mods")
                return []
            for row in rows:
                try:
                    if not is_mod_due(row, tick_now, tz):
                        continue
                except Exception as exc:
                    errors.append("规则「%s」到期判断失败: %s" % (row.get("name") or row.get("id"), exc))
                    continue
                try:
                    result = await self.engine.run_mod_now(int(row["id"]), trigger="schedule", now=tick_now)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.exception("scheduled mod %s raised", row.get("id"))
                    errors.append(
                        "规则「%s」执行异常: %s" % (row.get("name") or row.get("id"), str(exc) or exc.__class__.__name__)
                    )
                    continue
                if isinstance(result, dict):
                    results.append(result)
                    if result.get("status") == "error":
                        errors.append(
                            "规则「%s」执行失败: %s"
                            % (row.get("name") or row.get("id"), result.get("summary") or "error")
                        )
            self._last_error = ("; ".join(errors))[:500] if errors else ""
            return results
