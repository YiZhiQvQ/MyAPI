"""Billing presets and sample estimates for the model-management API."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import billing, defaults

SAMPLE_INPUT: Dict[str, int] = {"p": 1_000_000, "c": 100_000, "cr": 500_000}

PRESETS: List[Dict[str, str]] = [
    {
        "key": "deepseek-flash",
        "label": "DeepSeek Flash 峰谷计费",
        "description": "DeepSeek V4.1 Flash 官方价格，空闲半价、高峰全价",
        "summary": "输入（未命中缓存）¥1 / 缓存命中 ¥0.02 / 输出 ¥4；高峰 ×2（元/百万 tokens）",
        "expression": defaults.DEFAULT_BILLING_EXPR_MODEL,
    },
    {
        "key": "deepseek-v4-pro",
        "label": "DeepSeek V4 Pro 峰谷计费",
        "description": "DeepSeek V4 Pro 官方价格，空闲半价、高峰全价",
        "summary": "输入（未命中缓存）¥4.5 / 缓存命中 ¥0.15 / 输出 ¥13.5；高峰 ×2（元/百万 tokens）",
        "expression": defaults.DEFAULT_BILLING_EXPR_MODEL_PRO,
    },
    {
        "key": "minimax-m3.1-flash",
        "label": "MiniMax M3.1 Flash 按量计费",
        "description": "MiniMax M3.1 Flash 按量计费价格",
        "summary": "输入 ¥1 / 缓存命中 ¥0.10 / 输出 ¥4（元/百万 tokens，按量计费）",
        "expression": 'tier("flat", p*1 + cr*0.10 + c*4)',
    },
    {
        "key": "minimax-m4",
        "label": "MiniMax M4 按量计费",
        "description": "MiniMax M4 按量计费价格",
        "summary": "输入 ¥5 / 缓存命中 ¥0.30 / 输出 ¥20（元/百万 tokens，按量计费）",
        "expression": 'tier("flat", p*5 + cr*0.30 + c*20)',
    },
    {
        "key": "minimax-m4-highspeed",
        "label": "MiniMax M4 Highspeed 按量计费",
        "description": "MiniMax M4 Highspeed 按量计费价格",
        "summary": "输入 ¥10 / 缓存命中 ¥0.60 / 输出 ¥40（元/百万 tokens，按量计费）",
        "expression": 'tier("flat", p*10 + cr*0.60 + c*40)',
    },
]

PRESET_BY_KEY: Dict[str, Dict[str, str]] = {p["key"]: p for p in PRESETS}

PROVIDER_SUGGESTED_MODELS: Dict[str, List[str]] = {
    "deepseek": ["deepseek-flash", "deepseek-v4-pro"],
    "minimax": [
        "MiniMax-M3.1-Flash",
        "MiniMax-M4",
        "MiniMax-M4-Highspeed",
        "MiniMax-M3",
        "MiniMax-M2.1",
    ],
    "generic-openai": [],
    "generic-anthropic": [],
}

DEFAULT_LABEL = "使用默认兜底表达式"
DEFAULT_SUMMARY = "未单独配置计费的模型使用系统默认表达式（元/百万 tokens）"
CUSTOM_LABEL = "自定义表达式"
CUSTOM_SUMMARY = "按自定义表达式计费（元/百万 tokens）"


def sample_for(
    expression: str,
    quota_per_unit: int,
    at: Optional[int] = None,
    tz_offset: int = 8,
) -> Optional[Dict[str, Any]]:
    """Evaluate the fixed sample input for a model billing expression."""
    try:
        result = billing.evaluate_expr(
            expression,
            p=SAMPLE_INPUT["p"],
            c=SAMPLE_INPUT["c"],
            cr=SAMPLE_INPUT["cr"],
            at=at,
            tz_offset=tz_offset,
        )
        quota = int(result.quota)
        qpu = int(quota_per_unit or 1) or 1
        return {
            "p": SAMPLE_INPUT["p"],
            "c": SAMPLE_INPUT["c"],
            "cr": SAMPLE_INPUT["cr"],
            "quota": quota,
            "yuan": round(float(quota) / float(qpu), 4),
            "tier": str(result.tier or "default"),
        }
    except Exception:
        return None


def match_preset(expression: Optional[str]) -> Optional[Dict[str, str]]:
    """Return the preset whose expression matches (trimmed), else None."""
    if not isinstance(expression, str):
        return None
    text = expression.strip()
    if not text:
        return None
    for preset in PRESETS:
        if preset["expression"].strip() == text:
            return preset
    return None


def pricing_payload(
    expression: Optional[str],
    default_expr: str,
    quota_per_unit: int,
    at: Optional[int] = None,
    tz_offset: int = 8,
) -> Dict[str, Any]:
    """Build the item ``pricing`` object per MODEL_MANAGEMENT_SPEC."""
    configured = expression.strip() if isinstance(expression, str) and expression.strip() else None
    if configured is None:
        effective = default_expr
        return {
            "mode": "default",
            "preset_key": None,
            "preset_label": "默认兜底",
            "expression": effective,
            "custom_expression": None,
            "price_summary": DEFAULT_SUMMARY,
            "sample": sample_for(effective, quota_per_unit, at=at, tz_offset=tz_offset),
        }
    preset = match_preset(configured)
    if preset is not None:
        return {
            "mode": "preset",
            "preset_key": preset["key"],
            "preset_label": preset["label"],
            "expression": configured,
            "custom_expression": None,
            "price_summary": preset["summary"],
            "sample": sample_for(configured, quota_per_unit, at=at, tz_offset=tz_offset),
        }
    return {
        "mode": "custom",
        "preset_key": None,
        "preset_label": CUSTOM_LABEL,
        "expression": configured,
        "custom_expression": configured,
        "price_summary": CUSTOM_SUMMARY,
        "sample": sample_for(configured, quota_per_unit, at=at, tz_offset=tz_offset),
    }


def presets_meta(
    quota_per_unit: int,
    at: Optional[int] = None,
    tz_offset: int = 8,
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for preset in PRESETS:
        entry: Dict[str, Any] = dict(preset)
        entry["sample"] = sample_for(preset["expression"], quota_per_unit, at=at, tz_offset=tz_offset)
        out.append(entry)
    return out


def default_meta(
    default_expr: str,
    quota_per_unit: int,
    at: Optional[int] = None,
    tz_offset: int = 8,
) -> Dict[str, Any]:
    return {
        "label": DEFAULT_LABEL,
        "expression": default_expr,
        "summary": DEFAULT_SUMMARY,
        "sample": sample_for(default_expr, quota_per_unit, at=at, tz_offset=tz_offset),
    }


def custom_help() -> Dict[str, Any]:
    return {
        "variables": [
            {"name": "p", "label": "非缓存输入 tokens（含缓存写入）"},
            {"name": "c", "label": "输出 tokens"},
            {"name": "cr", "label": "缓存命中读取 tokens"},
        ],
        "functions": [
            {"name": "weekday([tz])", "label": "星期几（周一=1 … 周日=7）"},
            {"name": "hour([tz])", "label": "本地小时（0–23）"},
            {"name": "tier(name, expr)", "label": "设置计费时段名称并返回 expr 的数值"},
        ],
        "note": "变量 p/c/cr 为 token 数，系数即元/百万 tokens；表达式保存前由计费引擎校验",
    }
