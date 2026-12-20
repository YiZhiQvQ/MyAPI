"""Declarative Mod rules: condition validation/evaluation and action execution.

A declarative rule is ``when`` (condition JSON object) + ``then`` (action list).
This module is pure Python (no DB access for validation / request-actions);
scheduled actions receive the ``Database`` handle from the engine.

The engine owns error isolation: exceptions raised here (``DeclarativeError``)
are caught per-mod and recorded as failed ``mod_runs``.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

from ..timeutil import local_hour, local_weekday, next_period_start_ts, period_start_ts


class DeclarativeError(ValueError):
    """Invalid or unevaluable declarative rule."""


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

NUMERIC_FIELDS = ("user_id", "token_id", "hour", "weekday", "token_used_today", "quota_used_percent")
STRING_FIELDS = ("model", "user", "token_name", "request_path", "channel_name", "group")
BOOL_FIELDS = ("stream",)
FIELD_KINDS: Dict[str, str] = {}
for _f in NUMERIC_FIELDS:
    FIELD_KINDS[_f] = "numeric"
for _f in STRING_FIELDS:
    FIELD_KINDS[_f] = "string"
for _f in BOOL_FIELDS:
    FIELD_KINDS[_f] = "bool"

STRING_OPS = ("eq", "ne", "in", "contains", "startswith", "endswith", "regex")
NUMERIC_OPS = ("eq", "ne", "gt", "gte", "lt", "lte", "in")
BOOL_OPS = ("eq", "ne")
ALL_OPS = ("eq", "ne", "gt", "gte", "lt", "lte", "in", "contains", "startswith", "endswith", "regex")

SHORTCUT_KEYS = (
    "model",
    "modelStartsWith",
    "model_startsWith",  # tolerated alias (some docs/help used snake_case)
    "user",
    "user_in",
    "token_name",
    "hour_in",
    "hour_range",
    "weekday_range",
    "token_used_today_gte",
    "quota_used_percent_gte",
    "channel_name",
    "request_path",
)
COMBINATOR_KEYS = ("all", "any", "not", "always")

REQUEST_ACTIONS = (
    "request.set_model",
    "request.set_param",
    "request.set_header",
    "route.force_channel",
    "route.priority_replace",
    "reject",
    "usage.multiply",
    "on_error.retry_with",
)
TOKEN_ACTIONS = ("token.disable", "token.enable")
CHANNEL_ACTIONS = ("channel.disable", "channel.enable", "channel.set_priority")
SUBSCRIPTION_ACTIONS = ("subscription.reset",)
SCHEDULED_ACTIONS = TOKEN_ACTIONS + CHANNEL_ACTIONS + SUBSCRIPTION_ACTIONS
ACTION_TYPES = REQUEST_ACTIONS + SCHEDULED_ACTIONS

_ACTION_KEYS = {
    "request.set_model": {"type", "value"},
    "request.set_param": {"type", "path", "value"},
    "request.set_header": {"type", "name", "value"},
    "route.force_channel": {"type", "channel"},
    "route.priority_replace": {"type", "channel", "priority"},
    "reject": {"type", "status", "message", "code"},
    "usage.multiply": {"type", "value"},
    "on_error.retry_with": {"type", "channel"},
    "token.disable": {"type"},
    "token.enable": {"type"},
    "subscription.reset": {"type"},
    "channel.disable": {"type"},
    "channel.enable": {"type"},
    "channel.set_priority": {"type", "priority"},
}

FORBIDDEN_HEADERS = {
    "host",
    "content-length",
    "connection",
    "transfer-encoding",
    "upgrade",
    "keep-alive",
    "te",
    "trailer",
    "proxy-authorization",
    "proxy-connection",
}
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+\-.^_`|~]+$")
_CODE_RE = re.compile(r"^[A-Za-z0-9_.\-]{0,64}$")


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_channel_ref(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip()) and len(value) <= 120
    if _is_int(value):
        return value > 0
    return False


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "布尔值"
    if isinstance(value, (int, float)):
        return "数字"
    if isinstance(value, str):
        return "字符串"
    if isinstance(value, list):
        return "数组"
    if isinstance(value, dict):
        return "对象"
    return type(value).__name__


# ---------------------------------------------------------------------------
# Validation: when
# ---------------------------------------------------------------------------

def validate_when(when: Any) -> Dict[str, Any]:
    """Validate a ``when`` condition; returns the normalized object ({} = always)."""
    if when is None:
        return {}
    if not isinstance(when, dict):
        raise DeclarativeError("when 必须是 JSON 对象，当前为%s" % _type_name(when))
    _validate_condition(when, "when")
    return when


def _validate_condition(obj: Any, path: str) -> None:
    if not isinstance(obj, dict):
        raise DeclarativeError("%s 必须是 JSON 对象" % path)
    for key, value in obj.items():
        if key in ("all", "any"):
            if not isinstance(value, list):
                raise DeclarativeError("%s.%s 必须是条件数组" % (path, key))
            for idx, sub in enumerate(value):
                if not isinstance(sub, dict):
                    raise DeclarativeError("%s.%s[%d] 必须是条件对象" % (path, key, idx))
                _validate_condition(sub, "%s.%s[%d]" % (path, key, idx))
        elif key == "not":
            if not isinstance(value, dict):
                raise DeclarativeError("%s.not 必须是条件对象" % path)
            _validate_condition(value, path + ".not")
        elif key == "always":
            if not isinstance(value, bool):
                raise DeclarativeError("%s.always 必须为布尔值 true/false" % path)
        elif key == "field":
            _validate_generic(obj, path)
            # generic object is validated as a whole; skip the remaining keys
            return
        elif key in ("op", "value"):
            raise DeclarativeError(
                "%s 中的 %s 必须与 field 一起使用（通用条件写法：{\"field\":...,\"op\":...,\"value\":...}）" % (path, key)
            )
        elif key in SHORTCUT_KEYS:
            _validate_shortcut(key, value, path)
        else:
            raise DeclarativeError(
                "%s 中存在未识别的条件键: %s（可用：all/any/not/always、快捷条件或 field/op/value）" % (path, key)
            )


def _validate_shortcut(key: str, value: Any, path: str) -> None:
    label = "%s.%s" % (path, key)
    if key in ("model", "user", "token_name", "channel_name", "request_path"):
        if not isinstance(value, str) or not value.strip():
            raise DeclarativeError("%s 必须为非空字符串" % label)
        if len(value) > 200:
            raise DeclarativeError("%s 过长（上限 200 字符）" % label)
        return
    if key in ("modelStartsWith", "model_startsWith"):
        if not isinstance(value, str) or not value.strip():
            raise DeclarativeError("%s 必须为非空字符串" % label)
        if len(value) > 200:
            raise DeclarativeError("%s 过长（上限 200 字符）" % label)
        return
    if key == "user_in":
        if not isinstance(value, list) or not value:
            raise DeclarativeError("%s 必须为非空字符串数组" % label)
        for item in value:
            if not isinstance(item, str) or not item.strip():
                raise DeclarativeError("%s 的每一项都必须为非空字符串" % label)
        return
    if key == "hour_in":
        if not isinstance(value, list) or not value:
            raise DeclarativeError("%s 必须为非空整数数组（0–23）" % label)
        for item in value:
            if not _is_int(item) or item < 0 or item > 23:
                raise DeclarativeError("%s 的每一项都必须为 0–23 的整数" % label)
        return
    if key == "hour_range":
        if not isinstance(value, list) or len(value) != 2 or not all(_is_int(v) for v in value):
            raise DeclarativeError("%s 必须为 [起始小时, 结束小时] 两个整数（左闭右开）" % label)
        start, end = value[0], value[1]
        if start < 0 or start > 23 or end < 1 or end > 24 or start >= end:
            raise DeclarativeError("%s 必须满足 0<=起始<结束<=24（左闭右开，如 [9,12] 表示 9:00–11:59）" % label)
        return
    if key == "weekday_range":
        if not isinstance(value, list) or len(value) != 2 or not all(_is_int(v) for v in value):
            raise DeclarativeError("%s 必须为 [起始星期, 结束星期] 两个整数（周一=1，周日=7）" % label)
        start, end = value[0], value[1]
        if start < 1 or start > 7 or end < 1 or end > 7 or start > end:
            raise DeclarativeError("%s 必须满足 1<=起始<=结束<=7（周一=1，周日=7，两端都包含）" % label)
        return
    if key in ("token_used_today_gte", "quota_used_percent_gte"):
        if not _is_number(value) or float(value) < 0:
            raise DeclarativeError("%s 必须为非负数字" % label)
        return
    # Should not be reachable (caller checks SHORTCUT_KEYS), but keep safe.
    raise DeclarativeError("%s 中存在未识别的条件键: %s" % (path, key))


def _validate_generic(obj: Dict[str, Any], path: str) -> None:
    extra = [k for k in obj.keys() if k not in ("field", "op", "value")]
    if extra:
        raise DeclarativeError(
            "%s 使用 field/op/value 通用写法时不能混入其他键: %s" % (path, ", ".join(sorted(map(str, extra))))
        )
    if "op" not in obj or "value" not in obj:
        raise DeclarativeError("%s 的通用条件必须同时包含 field、op、value" % path)
    field = obj.get("field")
    op = obj.get("op")
    value = obj.get("value")
    if not isinstance(field, str) or field not in FIELD_KINDS:
        raise DeclarativeError(
            "%s.field 无效: %r（可用：%s）" % (path, field, "、".join(sorted(FIELD_KINDS)))
        )
    if not isinstance(op, str) or op not in ALL_OPS:
        raise DeclarativeError(
            "%s.op 无效: %r（可用：%s）" % (path, op, "、".join(ALL_OPS))
        )
    kind = FIELD_KINDS[field]
    label = "%s（field=%s, op=%s）" % (path, field, op)
    if kind == "numeric":
        if op not in NUMERIC_OPS:
            raise DeclarativeError("%s：数字字段不支持 op=%s" % (label, op))
        if op == "in":
            if not isinstance(value, list) or not value or not all(_is_number(v) for v in value):
                raise DeclarativeError("%s：op=in 的 value 必须为非空数字数组" % label)
        elif op == "eq" or op == "ne":
            if not _is_number(value):
                raise DeclarativeError("%s：value 必须为数字" % label)
        else:
            if not _is_number(value):
                raise DeclarativeError("%s：value 必须为数字" % label)
        return
    if kind == "string":
        if op not in STRING_OPS:
            raise DeclarativeError("%s：字符串字段不支持 op=%s" % (label, op))
        if op == "in":
            if not isinstance(value, list) or not value or not all(isinstance(v, str) for v in value):
                raise DeclarativeError("%s：op=in 的 value 必须为非空字符串数组" % label)
        elif op == "regex":
            if not isinstance(value, str) or not value:
                raise DeclarativeError("%s：regex 的 value 必须为非空正则字符串" % label)
            try:
                re.compile(value)
            except re.error as exc:
                raise DeclarativeError("%s：正则表达式无效: %s" % (label, exc))
        elif op in ("contains", "startswith", "endswith"):
            if not isinstance(value, str) or not value:
                raise DeclarativeError("%s：value 必须为非空字符串" % label)
        else:
            if not isinstance(value, str):
                raise DeclarativeError("%s：value 必须为字符串" % label)
        return
    # bool
    if op not in BOOL_OPS:
        raise DeclarativeError("%s：布尔字段（stream）只支持 eq/ne" % label)
    if not isinstance(value, bool) and not (_is_int(value) and value in (0, 1)):
        raise DeclarativeError("%s：value 必须为 true/false（或 0/1）" % label)


# ---------------------------------------------------------------------------
# Validation: then
# ---------------------------------------------------------------------------

def validate_then(then: Any, trigger: Optional[str] = None, scope: Optional[str] = None) -> List[Dict[str, Any]]:
    """Validate a ``then`` action list; returns it as a list."""
    if then is None:
        return []
    if not isinstance(then, list):
        raise DeclarativeError("then 必须是动作数组，当前为%s" % _type_name(then))
    for idx, action in enumerate(then):
        _validate_action(action, idx)
    if trigger is not None and scope is not None:
        _validate_action_relations(then, trigger, scope)
    return then


def _validate_action(action: Any, idx: int) -> None:
    where = "then[%d]" % idx
    if not isinstance(action, dict):
        raise DeclarativeError("%s 必须是 JSON 对象" % where)
    atype = action.get("type")
    if not isinstance(atype, str) or atype not in ACTION_TYPES:
        raise DeclarativeError(
            "%s 的 type 无效: %r（可用：%s）" % (where, atype, "、".join(ACTION_TYPES))
        )
    allowed = _ACTION_KEYS[atype]
    extra = [k for k in action.keys() if k not in allowed]
    if extra:
        raise DeclarativeError("%s（%s）含有未知字段: %s" % (where, atype, ", ".join(sorted(map(str, extra)))))
    if atype == "request.set_model":
        value = action.get("value")
        if not isinstance(value, str) or not value.strip() or len(value) > 200:
            raise DeclarativeError("%s request.set_model 的 value 必须为非空字符串（≤200 字符）" % where)
    elif atype == "request.set_param":
        path = action.get("path")
        if (
            not isinstance(path, str)
            or not path
            or len(path) > 200
            or any(part == "" for part in path.split("."))
        ):
            raise DeclarativeError("%s request.set_param 的 path 必须为非空点路径（如 temperature、extra.body）" % where)
        if "value" not in action:
            raise DeclarativeError("%s request.set_param 必须提供 value" % where)
    elif atype == "request.set_header":
        name = action.get("name")
        if not isinstance(name, str) or not _HEADER_NAME_RE.match(name) or len(name) > 100:
            raise DeclarativeError("%s request.set_header 的 name 必须为合法 HTTP 头名称" % where)
        if name.lower() in FORBIDDEN_HEADERS:
            raise DeclarativeError("%s request.set_header 不允许设置请求头 %s" % (where, name))
        value = action.get("value")
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise DeclarativeError("%s request.set_header 的 value 必须为字符串/数字/布尔值" % where)
        if "\r" in str(value) or "\n" in str(value) or len(str(value)) > 4096:
            raise DeclarativeError("%s request.set_header 的 value 不能包含换行且长度须 ≤4096" % where)
    elif atype in ("route.force_channel", "on_error.retry_with"):
        channel = action.get("channel")
        if not _is_channel_ref(channel):
            raise DeclarativeError("%s 的 channel 必须为非空渠道名或正整数渠道 id" % where)
    elif atype == "route.priority_replace":
        channel = action.get("channel")
        if not _is_channel_ref(channel):
            raise DeclarativeError("%s 的 channel 必须为非空渠道名或正整数渠道 id" % where)
        priority = action.get("priority")
        if not _is_int(priority) or priority < -1000 or priority > 1000:
            raise DeclarativeError("%s 的 priority 必须为 -1000–1000 的整数" % where)
    elif atype == "reject":
        if "status" in action:
            status = action.get("status")
            if not _is_int(status) or status < 400 or status > 599:
                raise DeclarativeError("%s reject.status 必须为 400–599 的整数" % where)
        if "message" in action:
            message = action.get("message")
            if not isinstance(message, str) or not message.strip() or len(message) > 500:
                raise DeclarativeError("%s reject.message 必须为非空字符串（≤500 字符）" % where)
        if "code" in action:
            code = action.get("code")
            if not isinstance(code, str) or not _CODE_RE.match(code):
                raise DeclarativeError("%s reject.code 必须为 ≤64 位的字母/数字/._- 字符串" % where)
    elif atype == "usage.multiply":
        value = action.get("value")
        if not _is_number(value) or float(value) <= 0 or float(value) > 1000:
            raise DeclarativeError("%s usage.multiply 的 value 必须为大于 0 且不超过 1000 的数字" % where)
    elif atype == "channel.set_priority":
        priority = action.get("priority")
        if not _is_int(priority) or priority < -1000 or priority > 1000:
            raise DeclarativeError("%s channel.set_priority 的 priority 必须为 -1000–1000 的整数" % where)


def _validate_action_relations(then: List[Dict[str, Any]], trigger: str, scope: str) -> None:
    for idx, action in enumerate(then):
        atype = str(action.get("type") or "")
        where = "then[%d]（%s）" % (idx, atype)
        if atype in REQUEST_ACTIONS:
            if scope != "request" or trigger != "request":
                raise DeclarativeError(
                    "%s 是请求动作，要求 scope='request' 且 trigger='request'" % where
                )
        elif atype in SCHEDULED_ACTIONS:
            if scope not in ("tokens", "channels", "subscriptions"):
                raise DeclarativeError(
                    "%s 是定时动作，要求 scope 为 tokens/channels/subscriptions（当前 %r）" % (where, scope)
                )
            if trigger not in ("schedule", "both"):
                raise DeclarativeError(
                    "%s 是定时动作，要求 trigger 为 schedule 或 both（当前 %r）" % (where, trigger)
                )
            if atype in TOKEN_ACTIONS and scope != "tokens":
                raise DeclarativeError("%s 只能在 scope='tokens' 的规则中使用（当前 %r）" % (where, scope))
            if atype in CHANNEL_ACTIONS and scope != "channels":
                raise DeclarativeError("%s 只能在 scope='channels' 的规则中使用（当前 %r）" % (where, scope))
            if atype in SUBSCRIPTION_ACTIONS and scope != "subscriptions":
                raise DeclarativeError("%s 只能在 scope='subscriptions' 的规则中使用（当前 %r）" % (where, scope))


# ---------------------------------------------------------------------------
# Evaluation: when
# ---------------------------------------------------------------------------

def _as_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value)
    return None


def _as_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            f = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return f if math.isfinite(f) else None
    if isinstance(value, str):
        try:
            f = float(value.strip())
        except (TypeError, ValueError, OverflowError):
            return None
        return f if math.isfinite(f) else None
    return None


def _as_bool(value: Any) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off", ""):
            return False
    return None


def _field_value(ctx: Any, field: str) -> Any:
    if not isinstance(ctx, dict):
        return None
    if field == "model":
        value = ctx.get("model")
        if value is None:
            request = ctx.get("request")
            if isinstance(request, dict):
                value = request.get("model")
        if value is None:
            body = ctx.get("body")
            if isinstance(body, dict):
                value = body.get("model")
        return value
    if field == "user":
        user = ctx.get("user")
        if isinstance(user, dict):
            for key in ("username", "name"):
                if user.get(key) is not None:
                    return user.get(key)
        elif isinstance(user, str):
            return user
        for key in ("username", "user_name"):
            if ctx.get(key) is not None:
                return ctx.get(key)
        return None
    if field == "user_id":
        if ctx.get("user_id") is not None:
            return ctx.get("user_id")
        user = ctx.get("user")
        if isinstance(user, dict) and user.get("id") is not None:
            return user.get("id")
        token = ctx.get("token")
        if isinstance(token, dict) and token.get("user_id") is not None:
            return token.get("user_id")
        return None
    if field == "token_id":
        if ctx.get("token_id") is not None:
            return ctx.get("token_id")
        token = ctx.get("token")
        if isinstance(token, dict):
            return token.get("id")
        return None
    if field == "token_name":
        if ctx.get("token_name") is not None:
            return ctx.get("token_name")
        token = ctx.get("token")
        if isinstance(token, dict):
            return token.get("name")
        return None
    if field == "group":
        if ctx.get("group") is not None:
            return ctx.get("group")
        for holder in ("token", "user"):
            obj = ctx.get(holder)
            if isinstance(obj, dict) and obj.get("group_name") is not None:
                return obj.get("group_name")
        return None
    if field == "hour":
        value = ctx.get("hour")
        if value is None and ctx.get("now") is not None:
            try:
                value = local_hour(int(ctx.get("now")), int(ctx.get("tz_offset") or 8))
            except (TypeError, ValueError, OverflowError):
                value = None
        return value
    if field == "weekday":
        value = ctx.get("weekday")
        if value is None and ctx.get("now") is not None:
            try:
                value = local_weekday(int(ctx.get("now")), int(ctx.get("tz_offset") or 8))
            except (TypeError, ValueError, OverflowError):
                value = None
        return value
    if field == "request_path":
        value = ctx.get("request_path")
        if value is None:
            request = ctx.get("request")
            if isinstance(request, dict):
                value = request.get("path")
        return value
    if field == "channel_name":
        value = ctx.get("channel_name")
        if value is None:
            channel = ctx.get("channel")
            if isinstance(channel, dict):
                value = channel.get("name")
        return value
    if field == "token_used_today":
        return ctx.get("token_used_today")
    if field == "quota_used_percent":
        value = ctx.get("quota_used_percent")
        if value is None:
            budget = ctx.get("budget")
            if isinstance(budget, dict):
                value = budget.get("used_percent")
        return value
    if field == "stream":
        if "stream" in ctx and ctx.get("stream") is not None:
            return ctx.get("stream")
        request = ctx.get("request")
        if isinstance(request, dict) and request.get("stream") is not None:
            return request.get("stream")
        body = ctx.get("body")
        if isinstance(body, dict) and body.get("stream") is not None:
            return body.get("stream")
        return None
    return None


def _eval_shortcut(key: str, expected: Any, ctx: Dict[str, Any]) -> bool:
    if key == "model":
        value = _as_str(_field_value(ctx, "model"))
        return value is not None and value == expected
    if key in ("modelStartsWith", "model_startsWith"):
        value = _as_str(_field_value(ctx, "model"))
        return value is not None and value.startswith(expected)
    if key == "user":
        value = _as_str(_field_value(ctx, "user"))
        return value is not None and value == expected
    if key == "user_in":
        value = _as_str(_field_value(ctx, "user"))
        return value is not None and value in expected
    if key == "token_name":
        value = _as_str(_field_value(ctx, "token_name"))
        return value is not None and value == expected
    if key == "channel_name":
        value = _as_str(_field_value(ctx, "channel_name"))
        return value is not None and value == expected
    if key == "request_path":
        value = _as_str(_field_value(ctx, "request_path"))
        return value is not None and value == expected
    if key == "hour_in":
        value = _as_number(_field_value(ctx, "hour"))
        return value is not None and int(value) in expected and value == int(value)
    if key == "hour_range":
        value = _as_number(_field_value(ctx, "hour"))
        return value is not None and float(expected[0]) <= value < float(expected[1])
    if key == "weekday_range":
        value = _as_number(_field_value(ctx, "weekday"))
        return value is not None and float(expected[0]) <= value <= float(expected[1])
    if key == "token_used_today_gte":
        value = _as_number(_field_value(ctx, "token_used_today"))
        return value is not None and value >= float(expected)
    if key == "quota_used_percent_gte":
        value = _as_number(_field_value(ctx, "quota_used_percent"))
        return value is not None and value >= float(expected)
    raise DeclarativeError("未识别的条件键: %s" % key)


def _eval_generic(field: str, op: str, expected: Any, ctx: Dict[str, Any]) -> bool:
    raw = _field_value(ctx, field)
    if raw is None:
        return False
    kind = FIELD_KINDS.get(field)
    if kind == "numeric":
        lhs = _as_number(raw)
        if lhs is None:
            return False
        if op == "in":
            for item in expected if isinstance(expected, list) else []:
                rhs = _as_number(item)
                if rhs is not None and lhs == rhs:
                    return True
            return False
        rhs = _as_number(expected)
        if rhs is None:
            return False
        if op == "eq":
            return lhs == rhs
        if op == "ne":
            return lhs != rhs
        if op == "gt":
            return lhs > rhs
        if op == "gte":
            return lhs >= rhs
        if op == "lt":
            return lhs < rhs
        if op == "lte":
            return lhs <= rhs
        raise DeclarativeError("数字字段不支持 op=%s" % op)
    if kind == "string":
        lhs = _as_str(raw)
        if lhs is None:
            return False
        if op == "in":
            return lhs in [str(item) for item in (expected if isinstance(expected, list) else [])]
        if op == "eq":
            return lhs == str(expected)
        if op == "ne":
            return lhs != str(expected)
        if op == "contains":
            return str(expected) in lhs
        if op == "startswith":
            return lhs.startswith(str(expected))
        if op == "endswith":
            return lhs.endswith(str(expected))
        if op == "regex":
            try:
                return re.search(str(expected), lhs) is not None
            except re.error as exc:
                raise DeclarativeError("正则表达式无效: %s" % exc)
        raise DeclarativeError("字符串字段不支持 op=%s" % op)
    if kind == "bool":
        lhs_b = _as_bool(raw)
        rhs_b = _as_bool(expected)
        if lhs_b is None or rhs_b is None:
            return False
        if op == "eq":
            return lhs_b == rhs_b
        if op == "ne":
            return lhs_b != rhs_b
        raise DeclarativeError("布尔字段不支持 op=%s" % op)
    raise DeclarativeError("未知条件字段: %s" % field)


def evaluate_when(when: Any, ctx: Dict[str, Any]) -> bool:
    """Evaluate a validated ``when`` against a context dict.

    Empty ``{}`` / ``None`` means "always".  Missing context fields make the
    corresponding condition false (use ``not`` to invert).

    Logical identity conventions: ``all: []`` is true (empty AND), while
    ``any: []`` is **false** (empty OR never matches) so that a rule generated
    with an empty "any" group cannot silently apply to all traffic.
    """
    if when is None:
        return True
    if not isinstance(when, dict):
        raise DeclarativeError("when 必须是 JSON 对象")
    if not when:
        return True
    if not isinstance(ctx, dict):
        ctx = {}
    for key, expected in when.items():
        if key == "all":
            if not isinstance(expected, list):
                raise DeclarativeError("when.all 必须是条件数组")
            for sub in expected:
                if not evaluate_when(sub, ctx):
                    return False
        elif key == "any":
            if not isinstance(expected, list):
                raise DeclarativeError("when.any 必须是条件数组")
            if not expected:
                # Empty OR never matches (unlike empty AND, which is true).
                return False
            matched = False
            for sub in expected:
                if evaluate_when(sub, ctx):
                    matched = True
                    break
            if not matched:
                return False
        elif key == "not":
            if not isinstance(expected, dict):
                raise DeclarativeError("when.not 必须是条件对象")
            if evaluate_when(expected, ctx):
                return False
        elif key == "always":
            if not isinstance(expected, bool):
                raise DeclarativeError("when.always 必须为布尔值")
            if not expected:
                return False
        elif key == "field":
            field = expected
            op = when.get("op")
            if not isinstance(field, str) or field not in FIELD_KINDS:
                raise DeclarativeError("when.field 无效: %r" % (field,))
            if not isinstance(op, str) or op not in ALL_OPS:
                raise DeclarativeError("when.op 无效: %r" % (op,))
            if "value" not in when:
                raise DeclarativeError("when 缺少 value")
            if not _eval_generic(field, op, when.get("value"), ctx):
                return False
            return True  # generic object validated & evaluated as a whole
        elif key in SHORTCUT_KEYS:
            if not _eval_shortcut(key, expected, ctx):
                return False
        elif key in ("op", "value"):
            continue  # handled together with "field"
        else:
            raise DeclarativeError("when 中存在未识别的条件键: %s" % key)
    return True


# ---------------------------------------------------------------------------
# Execution: request actions
# ---------------------------------------------------------------------------

def _set_dot_path(target: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    node: Dict[str, Any] = target
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = value


def _set_header(headers: Dict[str, Any], name: str, value: Any) -> None:
    text = ("true" if value else "false") if isinstance(value, bool) else str(value)
    for existing in list(headers.keys()):
        if isinstance(existing, str) and existing.lower() == name.lower() and existing != name:
            headers.pop(existing, None)
    headers[name] = text


def apply_request_actions(ctx: Dict[str, Any], actions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Apply request-stage actions to ``ctx`` in order.

    Returns ``{"applied": [{"type": ..., ...}], "count": int}``.  Mutates
    ``ctx["body"]``, ``ctx["request"]``, ``ctx["route"]``,
    ``ctx["upstream_headers"]``, ``ctx["usage_multiplier"]`` and
    ``ctx["reject"]``.  Raises :class:`DeclarativeError` for non-request actions
    or malformed stored actions.
    """
    if not isinstance(ctx, dict):
        raise DeclarativeError("ctx 必须是对象")
    body = ctx.get("body")
    if not isinstance(body, dict):
        body = {}
        ctx["body"] = body
    request = ctx.get("request")
    if not isinstance(request, dict):
        request = {}
        ctx["request"] = request
    route = ctx.get("route")
    if not isinstance(route, dict):
        route = {"force_channel": None, "priority_replace": {}}
        ctx["route"] = route
    route.setdefault("force_channel", None)
    if not isinstance(route.get("priority_replace"), dict):
        route["priority_replace"] = {}
    headers = ctx.get("upstream_headers")
    if not isinstance(headers, dict):
        headers = {}
        ctx["upstream_headers"] = headers

    applied: List[Dict[str, Any]] = []
    for idx, action in enumerate(actions or []):
        if not isinstance(action, dict):
            raise DeclarativeError("then[%d] 必须是对象" % idx)
        atype = action.get("type")
        if atype == "request.set_model":
            value = action.get("value")
            if not isinstance(value, str) or not value.strip():
                raise DeclarativeError("then[%d] request.set_model 缺少有效 value" % idx)
            body["model"] = value
            request["model"] = value
            ctx["model"] = value
            applied.append({"type": atype, "value": value})
        elif atype == "request.set_param":
            path = action.get("path")
            if not isinstance(path, str) or not path:
                raise DeclarativeError("then[%d] request.set_param 缺少 path" % idx)
            value = action.get("value")
            _set_dot_path(body, path, value)
            if path == "model":
                request["model"] = value
                ctx["model"] = value
            applied.append({"type": atype, "path": path})
        elif atype == "request.set_header":
            name = action.get("name")
            if not isinstance(name, str) or not name:
                raise DeclarativeError("then[%d] request.set_header 缺少 name" % idx)
            value = action.get("value")
            _set_header(headers, name, value)
            applied.append({"type": atype, "name": name})
        elif atype == "route.force_channel":
            channel = action.get("channel")
            route["force_channel"] = channel
            applied.append({"type": atype, "channel": channel})
        elif atype == "route.priority_replace":
            channel = action.get("channel")
            priority = action.get("priority")
            if channel is None or isinstance(channel, bool) or priority is None or isinstance(priority, bool):
                raise DeclarativeError("then[%d] route.priority_replace 参数无效" % idx)
            try:
                prio = int(priority)
            except (TypeError, ValueError, OverflowError):
                raise DeclarativeError("then[%d] route.priority_replace priority 无效" % idx)
            key = str(channel).strip() if not isinstance(channel, int) else str(channel)
            route["priority_replace"][key] = prio
            applied.append({"type": atype, "channel": channel, "priority": prio})
        elif atype == "reject":
            status = action.get("status", 429)
            if isinstance(status, bool):
                status = 429
            try:
                status_i = int(status)
            except (TypeError, ValueError, OverflowError):
                status_i = 429
            if status_i < 400 or status_i > 599:
                status_i = 429
            message = action.get("message")
            if not isinstance(message, str) or not message.strip():
                message = "请求被规则拒绝"
            code = action.get("code")
            if not isinstance(code, str) or not code:
                code = "mod_rejected"
            ctx["reject"] = {"status": status_i, "message": message.strip()[:500], "code": code[:64]}
            applied.append({"type": atype, "status": status_i, "code": code[:64]})
        elif atype == "usage.multiply":
            value = action.get("value")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise DeclarativeError("then[%d] usage.multiply value 无效" % idx)
            try:
                current = float(ctx.get("usage_multiplier", 1.0))
            except (TypeError, ValueError, OverflowError):
                current = 1.0
            if not math.isfinite(current) or current < 0:
                current = 1.0
            ctx["usage_multiplier"] = current * float(value)
            applied.append({"type": atype, "value": float(value), "multiplier": ctx["usage_multiplier"]})
        elif atype == "on_error.retry_with":
            channel = action.get("channel")
            route["retry_with"] = channel
            applied.append({"type": atype, "channel": channel})
        elif atype in SCHEDULED_ACTIONS:
            raise DeclarativeError("then[%d] 的定时动作 %s 不能在请求钩子中执行" % (idx, atype))
        else:
            raise DeclarativeError("then[%d] 未知动作类型: %r" % (idx, atype))
    return {"applied": applied, "count": len(applied)}


# ---------------------------------------------------------------------------
# Execution: scheduled actions
# ---------------------------------------------------------------------------

def apply_scheduled_actions(
    db: Any,
    actions: List[Dict[str, Any]],
    target: Dict[str, Any],
    now: int,
    tz_offset: int = 8,
) -> List[Dict[str, Any]]:
    """Apply scheduled actions to one target row inside a single transaction.

    ``target`` keys: ``token_id`` / ``channel_id`` / ``subscription_id`` (plus
    optional descriptive fields).  Returns a list of applied-action records.
    """
    if not isinstance(target, dict):
        raise DeclarativeError("target 必须是对象")
    applied: List[Dict[str, Any]] = []
    with db.transaction() as conn:
        for idx, action in enumerate(actions or []):
            if not isinstance(action, dict):
                raise DeclarativeError("then[%d] 必须是对象" % idx)
            atype = action.get("type")
            if atype == "token.disable":
                tid = target.get("token_id")
                if tid is None:
                    raise DeclarativeError("token.disable 需要 scope='tokens' 的令牌上下文")
                row = conn.execute("SELECT id, name, status FROM tokens WHERE id=?", (int(tid),)).fetchone()
                if row is None:
                    applied.append({"type": atype, "token_id": int(tid), "changed": False, "reason": "not_found"})
                    continue
                changed = int(row["status"] or 0) != 2
                if changed:
                    conn.execute(
                        "UPDATE tokens SET status=2, updated_at=? WHERE id=?", (int(now), int(tid))
                    )
                applied.append(
                    {"type": atype, "token_id": int(tid), "token_name": row["name"] or "", "changed": changed}
                )
            elif atype == "token.enable":
                tid = target.get("token_id")
                if tid is None:
                    raise DeclarativeError("token.enable 需要 scope='tokens' 的令牌上下文")
                row = conn.execute(
                    "SELECT id, name, status, auto_disabled FROM tokens WHERE id=?", (int(tid),)
                ).fetchone()
                if row is None:
                    applied.append({"type": atype, "token_id": int(tid), "changed": False, "reason": "not_found"})
                    continue
                changed = int(row["status"] or 0) != 1 or int(row["auto_disabled"] or 0) != 0
                if changed:
                    conn.execute(
                        "UPDATE tokens SET status=1, auto_disabled=0, updated_at=? WHERE id=?",
                        (int(now), int(tid)),
                    )
                applied.append(
                    {"type": atype, "token_id": int(tid), "token_name": row["name"] or "", "changed": changed}
                )
            elif atype == "subscription.reset":
                sid = target.get("subscription_id")
                if sid is None:
                    raise DeclarativeError("subscription.reset 需要 scope='subscriptions' 的订阅上下文")
                row = conn.execute(
                    "SELECT id, user_id, amount_total, amount_used, quota_reset_period, last_reset_at, next_reset_at "
                    "FROM user_subscriptions WHERE id=?",
                    (int(sid),),
                ).fetchone()
                if row is None:
                    applied.append(
                        {"type": atype, "subscription_id": int(sid), "changed": False, "reason": "not_found"}
                    )
                    continue
                period = str(row["quota_reset_period"] or "day").lower()
                if period in ("never", ""):
                    # No natural period boundary: mark the explicit reset at "now".
                    reset_at = int(now)
                    next_reset = 0
                else:
                    # last_reset_at is the *period start* (e.g. local 00:00:00) so
                    # that daily_cap can use max(day_start, last_reset_at) as its
                    # counting window and an explicit admin reset at "now" is
                    # distinguishable from an automatic period rollover.
                    reset_at = int(period_start_ts(int(now), period, tz_offset))
                    next_reset = int(next_period_start_ts(int(now), period, tz_offset))
                before_used = int(row["amount_used"] or 0)
                conn.execute(
                    "UPDATE user_subscriptions SET amount_used=0, last_reset_at=?, next_reset_at=?, updated_at=? WHERE id=?",
                    (reset_at, next_reset, int(now), int(sid)),
                )
                applied.append(
                    {
                        "type": atype,
                        "subscription_id": int(sid),
                        "user_id": int(row["user_id"]),
                        "amount_used_before": before_used,
                        "last_reset_at": reset_at,
                        "next_reset_at": int(next_reset),
                        "changed": before_used != 0,
                    }
                )
            elif atype == "channel.disable":
                cid = target.get("channel_id")
                if cid is None:
                    raise DeclarativeError("channel.disable 需要 scope='channels' 的渠道上下文")
                row = conn.execute("SELECT id, name, status FROM channels WHERE id=?", (int(cid),)).fetchone()
                if row is None:
                    applied.append({"type": atype, "channel_id": int(cid), "changed": False, "reason": "not_found"})
                    continue
                changed = int(row["status"] or 0) != 2
                if changed:
                    conn.execute(
                        "UPDATE channels SET status=2, updated_at=? WHERE id=?", (int(now), int(cid))
                    )
                applied.append(
                    {"type": atype, "channel_id": int(cid), "channel_name": row["name"] or "", "changed": changed}
                )
            elif atype == "channel.enable":
                cid = target.get("channel_id")
                if cid is None:
                    raise DeclarativeError("channel.enable 需要 scope='channels' 的渠道上下文")
                row = conn.execute(
                    "SELECT id, name, status, failure_count, auto_banned_until FROM channels WHERE id=?",
                    (int(cid),),
                ).fetchone()
                if row is None:
                    applied.append({"type": atype, "channel_id": int(cid), "changed": False, "reason": "not_found"})
                    continue
                changed = (
                    int(row["status"] or 0) != 1
                    or int(row["failure_count"] or 0) != 0
                    or int(row["auto_banned_until"] or 0) != 0
                )
                if changed:
                    conn.execute(
                        "UPDATE channels SET status=1, failure_count=0, auto_banned_until=0, updated_at=? WHERE id=?",
                        (int(now), int(cid)),
                    )
                applied.append(
                    {"type": atype, "channel_id": int(cid), "channel_name": row["name"] or "", "changed": changed}
                )
            elif atype == "channel.set_priority":
                cid = target.get("channel_id")
                if cid is None:
                    raise DeclarativeError("channel.set_priority 需要 scope='channels' 的渠道上下文")
                priority = action.get("priority")
                if not _is_int(priority) or priority < -1000 or priority > 1000:
                    raise DeclarativeError("then[%d] channel.set_priority priority 无效" % idx)
                row = conn.execute(
                    "SELECT id, name, priority FROM channels WHERE id=?", (int(cid),)
                ).fetchone()
                if row is None:
                    applied.append({"type": atype, "channel_id": int(cid), "changed": False, "reason": "not_found"})
                    continue
                before = int(row["priority"] or 0)
                changed = before != priority
                if changed:
                    conn.execute(
                        "UPDATE channels SET priority=?, updated_at=? WHERE id=?",
                        (priority, int(now), int(cid)),
                    )
                applied.append(
                    {
                        "type": atype,
                        "channel_id": int(cid),
                        "channel_name": row["name"] or "",
                        "priority_before": before,
                        "priority": priority,
                        "changed": changed,
                    }
                )
            elif atype in REQUEST_ACTIONS:
                raise DeclarativeError("then[%d] 的请求动作 %s 不能在定时评估中执行" % (idx, atype))
            else:
                raise DeclarativeError("then[%d] 未知动作类型: %r" % (idx, atype))
    return applied
