"""Runtime health snapshot, including memory figures for the deployment host memory budget.

Two figures are exposed deliberately:

* ``rss_mb`` / ``rss_bytes`` — OS resident working set (Linux ``/proc/self/statm``,
  Windows ``WorkingSetSize``).  This is the number ``ps`` / Resource Monitor shows.
* ``memory_used_mb`` / ``memory_used_bytes`` — the value compared with the
  configured memory budget (default 150 MB on the deployment host, container hard limit
  192 MB; override with ``MYAPI_MEMORY_BUDGET_MB``).
  budget.  It equals RSS on Linux (our deployment host runtime); on Windows it is the private
  committed memory (``PrivateUsage``), because the Windows total working set also
  includes tens of MB of shared/reclaimable DLL pages that are not comparable to a
  Linux process RSS.  ``memory_metric`` says which one was used
  (``"rss"`` or ``"private_commit"``).
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
from typing import Any, Dict, Optional

from . import __version__
from .concurrency import ConcurrencyGate, default_stats as default_concurrency_stats
from .db import Database

# Soft budget used when no Settings object is available.  The effective value
# comes from ``Settings.memory_budget_mb`` (MYAPI_MEMORY_BUDGET_MB, default 150).
MEMORY_BUDGET_MB = 150.0


def get_rss_bytes() -> int:
    """Best-effort resident set size using only the standard library."""
    try:
        if sys.platform == "win32":
            from ctypes import wintypes

            class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
            kernel32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(PROCESS_MEMORY_COUNTERS),
                wintypes.DWORD,
            ]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            handle = kernel32.GetCurrentProcess()
            ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
            if ok:
                return int(counters.WorkingSetSize)
        elif sys.platform.startswith("linux"):
            # ru_maxrss is in KiB on Linux; /proc gives current RSS more accurately.
            try:
                with open("/proc/self/statm", "r") as fh:
                    fields = fh.read().split()
                if len(fields) >= 2:
                    return int(fields[1]) * int(os.sysconf("SC_PAGE_SIZE"))
            except (OSError, ValueError):
                pass
            import resource

            return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024
        elif sys.platform == "darwin":
            import resource

            return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except Exception:
        pass
    return 0


def _get_windows_private_bytes() -> int:
    """Best-effort private committed memory (``PROCESS_MEMORY_COUNTERS_EX.PrivateUsage``)."""
    try:
        if sys.platform != "win32":
            return 0
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        counters = PROCESS_MEMORY_COUNTERS_EX()
        counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS_EX)
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX),
            wintypes.DWORD,
        ]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        handle = kernel32.GetCurrentProcess()
        ok = psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb)
        if ok:
            return int(counters.PrivateUsage)
    except Exception:
        pass
    return 0


def get_memory_metrics() -> Dict[str, Any]:
    """Return the raw working set and the budget-relevant memory figure."""
    rss_bytes = get_rss_bytes()
    used_bytes = rss_bytes
    metric = "rss"
    if sys.platform == "win32":
        private_bytes = _get_windows_private_bytes()
        if private_bytes > 0:
            used_bytes = private_bytes
            metric = "private_commit"
    return {"rss_bytes": rss_bytes, "used_bytes": used_bytes, "metric": metric}


_MALLOC_TRIM = None


def trim_heap() -> None:
    """Best-effort: return freed glibc heap pages to the OS (Linux only).

    CPython's small-object allocator and SQLite's page caches grow the C heap
    during admin bursts (dashboard aggregations over the imported 190 MB DB).
    glibc keeps freed chunks in its arenas, so RSS stays at the high-water
    mark even when the process is idle again.  ``malloc_trim(0)`` releases
    those free pages; it is a no-op on Windows/musl and never raises.
    """
    global _MALLOC_TRIM
    if _MALLOC_TRIM is None:
        _MALLOC_TRIM = False
        if sys.platform.startswith("linux"):
            try:
                import ctypes

                libc = ctypes.CDLL("libc.so.6")
                fn = libc.malloc_trim
                fn.argtypes = [ctypes.c_size_t]
                fn.restype = ctypes.c_int
                _MALLOC_TRIM = fn
            except Exception:
                _MALLOC_TRIM = False
    if _MALLOC_TRIM:
        try:
            _MALLOC_TRIM(0)
        except Exception:
            pass


def build_health(app: Any) -> Dict[str, Any]:
    settings = app.state.settings
    db: Database = app.state.db
    started_at = getattr(app.state, "started_at", None) or int(time.time())
    now = int(time.time())

    # Release free heap pages before reporting the memory figure so the card
    # reflects what the process actually keeps, not a transient high-water mark.
    trim_heap()
    memory = get_memory_metrics()
    rss_bytes = int(memory["rss_bytes"])
    used_bytes = int(memory["used_bytes"])
    db_ok = True
    db_size_mb = 0.0
    try:
        db.scalar("SELECT 1")
        try:
            db_size_mb = round(db.path.stat().st_size / (1024.0 * 1024.0), 2)
        except OSError:
            db_size_mb = 0.0
    except Exception:
        db_ok = False

    scheduler: Any = getattr(app.state, "mod_scheduler", None)
    if scheduler is not None and hasattr(scheduler, "status"):
        try:
            sched_status = scheduler.status()
        except Exception:
            sched_status = {"running": False, "last_tick_at": None, "tick_count": 0, "last_error": ""}
    else:
        sched_status = {
            "running": False,
            "last_tick_at": None,
            "tick_count": 0,
            "last_error": "调度器未启动",
        }

    channels = {"enabled": 0, "total": 0, "auto_banned": 0}
    mods = {"enabled": 0, "errors": 0}
    try:
        channels["total"] = int(db.scalar("SELECT COUNT(*) FROM channels", default=0) or 0)
        channels["enabled"] = int(
            db.scalar("SELECT COUNT(*) FROM channels WHERE status=1", default=0) or 0
        )
        channels["auto_banned"] = int(
            db.scalar(
                "SELECT COUNT(*) FROM channels WHERE auto_banned_until > ?", (now,), default=0
            )
            or 0
        )
        mods["enabled"] = int(db.scalar("SELECT COUNT(*) FROM mods WHERE enabled=1", default=0) or 0)
        mods["errors"] = int(
            db.scalar(
                "SELECT COUNT(*) FROM mods WHERE enabled=1 AND last_status='error'", default=0
            )
            or 0
        )
    except Exception:
        pass

    try:
        budget_mb = float(getattr(settings, "memory_budget_mb", MEMORY_BUDGET_MB) or MEMORY_BUDGET_MB)
    except (TypeError, ValueError, OverflowError):
        budget_mb = MEMORY_BUDGET_MB
    if budget_mb <= 0:
        budget_mb = MEMORY_BUDGET_MB
    gate = getattr(app.state, "concurrency_gate", None)
    try:
        concurrency = gate.stats() if isinstance(gate, ConcurrencyGate) else default_concurrency_stats(settings)
    except Exception:
        concurrency = default_concurrency_stats(settings)

    status = "ok" if db_ok else "degraded"
    return {
        "status": status,
        "version": __version__,
        "uptime_seconds": max(0, now - int(started_at)),
        "rss_mb": round(rss_bytes / (1024.0 * 1024.0), 1),
        "rss_bytes": rss_bytes,
        "memory_used_mb": round(used_bytes / (1024.0 * 1024.0), 1),
        "memory_used_bytes": used_bytes,
        "memory_metric": memory["metric"],
        "memory_budget_mb": round(budget_mb, 1),
        "db": {"ok": db_ok, "size_mb": db_size_mb},
        "scheduler": sched_status,
        "channels": channels,
        "mods": mods,
        "concurrency": concurrency,
        "time": now,
    }


__all__ = ["MEMORY_BUDGET_MB", "get_rss_bytes", "get_memory_metrics", "build_health"]
