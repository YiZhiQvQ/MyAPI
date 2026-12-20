"""Per-token monthly budgets (migrated from legacy gateway fork's custom table).

The production legacy gateway deployment keeps a custom ``dsh_token_monthly_budget``
table for two tokens (user20/user21): each may spend at most 100M quota (¥100) per
local calendar month, on top of the ordinary ¥50/day subscription budget.
legacy gateway verified this against the token's remaining quota; MyAPI's native token
model has no spendable balance, so the equivalent rule is enforced here from
the immutable usage logs::

    SUM(logs.quota) WHERE token_id = ? AND created_at >= local month start

No scheduled reset is required -- usage naturally starts at zero when the
local month rolls over.  Only tokens explicitly listed in the imported option
``system.token_monthly_budgets`` are affected; all other tokens keep MyAPI's
existing unlimited-token semantics.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from .db import Database, get_option, get_timezone_offset
from .timeutil import now_ts, period_start_ts, ts_to_local_datetime

logger = logging.getLogger("myapi.token_budgets")

OPTION_KEY = "system.token_monthly_budgets"


def get_monthly_budgets(db: Database) -> Dict[int, Dict[str, Any]]:
    """Parse ``system.token_monthly_budgets``; malformed entries are ignored."""
    raw = get_option(db, OPTION_KEY)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("token monthly budget option is not valid JSON; ignored")
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: Dict[int, Dict[str, Any]] = {}
    for key, value in parsed.items():
        try:
            token_id = int(key)
        except (TypeError, ValueError, OverflowError):
            continue
        if isinstance(value, dict):
            try:
                quota = int(value.get("monthly_quota") or value.get("quota") or 0)
            except (TypeError, ValueError, OverflowError):
                quota = 0
            last_month = str(value.get("last_reset_month") or "")
        else:
            try:
                quota = int(value)
            except (TypeError, ValueError, OverflowError):
                quota = 0
            last_month = ""
        if token_id > 0 and quota > 0:
            out[token_id] = {"monthly_quota": quota, "last_reset_month": last_month}
    return out


def get_token_monthly_budget_state(
    db: Database,
    token_id: int,
    *,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Return budget/usage state for one token, or None when it has no cap."""
    try:
        tid = int(token_id)
    except (TypeError, ValueError, OverflowError):
        return None
    budgets = get_monthly_budgets(db)
    budget = budgets.get(tid)
    if budget is None:
        return None
    current = int(now) if now is not None else int(now_ts())
    offset = int(tz_offset) if tz_offset is not None else int(get_timezone_offset(db))
    month_start = int(period_start_ts(current, "month", offset))
    month_local = ts_to_local_datetime(month_start, offset)
    limit = int(budget["monthly_quota"])
    used = int(
        db.scalar(
            "SELECT COALESCE(SUM(quota), 0) FROM logs WHERE token_id=? AND created_at>=?",
            (tid, month_start),
            default=0,
        )
        or 0
    )
    if used < 0:
        used = 0
    remaining = max(0, limit - used)
    return {
        "token_id": tid,
        "monthly_quota": limit,
        "monthly_used": used,
        "remaining": remaining,
        "exhausted": used >= limit,
        "month_start": month_start,
        "month_key": "%04d-%02d" % (month_local.year, month_local.month),
        "last_reset_month": str(budget.get("last_reset_month") or ""),
    }


def check_token_monthly_budget(
    db: Database,
    token_id: int,
    *,
    now: Optional[int] = None,
    tz_offset: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """Return the state when the token's monthly cap is exhausted, else None."""
    state = get_token_monthly_budget_state(db, token_id, now=now, tz_offset=tz_offset)
    if state is None or not state.get("exhausted"):
        return None
    return state


__all__ = [
    "OPTION_KEY",
    "get_monthly_budgets",
    "get_token_monthly_budget_state",
    "check_token_monthly_budget",
]
