"""Shared default values (kept free of imports to avoid cycles)."""

from __future__ import annotations

# The default my-model pricing.  With billing.quota_per_unit = 1_000_000 the
# coefficient of each token count equals its CNY price per million tokens, so
# this is exactly DeepSeek V4.1 Flash list price (checked 2026-12-19):
#   peak:     cache-miss input p*2, cache-hit input cr*0.04, output c*8
#   off-peak: half price (p*1, cr*0.02, c*4)
# Peak = workdays 09:00-12:00 / 14:00-18:00 Asia/Shanghai.  The formula does
# not know about Chinese statutory holidays (the official off-peak rule does);
# see docs/BILLING_ACCURACY.md for the exact pricing audit and caveats.
DEFAULT_BILLING_EXPR_MODEL = (
    'weekday("Asia/Shanghai")>=1 && weekday<=5 && '
    '((hour>=9 && hour<12) || (hour>=14 && hour<18)) '
    '? tier("peak", p*2 + cr*0.04 + c*8) : tier("off_peak", p*1 + cr*0.02 + c*4)'
)

# DeepSeek V4 Pro list price (checked 2026-12-19), same peak windows as Flash:
#   peak:     cache-miss p*9, cache-hit cr*0.30, output c*27
#   off-peak: half price (p*4.5, cr*0.15, c*13.5)
# Kept as an opt-in reference constant: the demo dataset and existing
# my-model/my-model-pro/my-model-lite mappings intentionally keep their old
# semantics until an administrator configures per-model expressions and
# updates channel mappings (e.g. my-model-pro -> deepseek-v4-pro).
DEFAULT_BILLING_EXPR_MODEL_PRO = (
    'weekday("Asia/Shanghai")>=1 && weekday<=5 && '
    '((hour>=9 && hour<12) || (hour>=14 && hour<18)) '
    '? tier("peak", p*9 + cr*0.30 + c*27) : tier("off_peak", p*4.5 + cr*0.15 + c*13.5)'
)

# Last-resort formula used when a configured expression is invalid.
DEFAULT_BILLING_FALLBACK = "p*2 + cr*0.04 + c*8"

DEFAULT_PLAN_NAME = "每日 ¥50"
DEFAULT_DAILY_BUDGET_YUAN = 50
DEFAULT_QUOTA_PER_UNIT = 1_000_000
DEFAULT_TIMEZONE_OFFSET = 8
DEFAULT_AUTO_BAN_THRESHOLD = 5
DEFAULT_AUTO_BAN_COOLDOWN = 300
DEFAULT_SITE_NAME = "MyAPI"

DEFAULT_MODEL_NAME = "my-model"
DEFAULT_MODEL_DISPLAY = "统一模型"
DEFAULT_MODEL_DESCRIPTION = "员工统一入口，由渠道映射到上游模型"

QUOTA_RESET_PERIODS = ("day", "week", "month", "never")
