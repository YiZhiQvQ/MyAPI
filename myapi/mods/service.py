"""Mods service layer: builtin seeding, validation and CRUD for the admin API.

Synchronous functions meant to be called from FastAPI route handlers (lead's
``myapi/admin/mods_routes.py`` wraps them).  Validation failures raise
:class:`ModValidationError` (with ``.message``); missing mods raise
:class:`ModNotFoundError`, which subclasses both ``ModValidationError`` and
``LookupError`` so the admin layer can map it to HTTP 404.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from ..db import Database
from ..timeutil import now_ts
from . import builtin, declarative, jssandbox, scheduler as scheduler_module
from .declarative import DeclarativeError
from .engine import MAX_MOD_RUNS, _row_to_mod, bump_mods_revision
from .jssandbox import JSSandboxError

logger = logging.getLogger("myapi.mods.service")

# v1.5.0: budget enforcement is owned by 预算管理 / the request gate.  These
# former builtin rules are removed together with their run history on startup;
# tokens they had auto-disabled are restored once (auto_disabled is only ever
# set by those budget rules, never by custom token.disable actions).
RETIRED_BUILTIN_KEYS = ("daily_cap", "subscription_reset")

KIND_LABELS: Dict[str, str] = {"builtin": "内置规则", "declarative": "声明式规则", "javascript": "JS 脚本"}
VALID_KINDS = ("declarative", "javascript")
VALID_TRIGGERS = ("request", "schedule", "both")
VALID_SCOPES = ("request", "tokens", "channels", "subscriptions")
MIN_SCHEDULE_EVERY = 5
MAX_SCHEDULE_EVERY = 365 * 86400
MAX_NAME_LEN = 80
MAX_DESCRIPTION_LEN = 500
MAX_SCRIPT_CHARS = jssandbox.MAX_SCRIPT_CHARS
MAX_CONFIG_BYTES = 20000
MAX_WHEN_BYTES = 20000
MAX_THEN_BYTES = 40000
DEFAULT_PRIORITY = 100

_MISSING = object()


class ModValidationError(ValueError):
    """Rule configuration is invalid; ``.message`` is user-facing Chinese text."""

    def __init__(self, message: Any) -> None:
        self.message = str(message)
        super().__init__(self.message)


class ModNotFoundError(ModValidationError, LookupError):
    """The requested mod does not exist (also a ``LookupError`` -> HTTP 404)."""


# ---------------------------------------------------------------------------
# Help data for ``GET /api/admin/mods`` meta
# ---------------------------------------------------------------------------

CONDITION_HELP: List[Dict[str, Any]] = [
    {"key": "always", "label": "始终命中（缺省 when={} 等价于 always）", "example": '{"always":true}'},
    {
        "key": "all / any / not",
        "label": "组合条件：全部满足 / 任一满足 / 取反（可嵌套；all: [] 恒成立，any: [] 永不命中）",
        "example": '{"all":[{"model":"my-model"},{"any":[{"hour_range":[9,12]},{"weekday_range":[6,7]}]}]}',
    },
    {"key": "model", "label": "模型等于指定值", "example": '{"model":"my-model"}'},
    {
        "key": "modelStartsWith",
        "label": "模型以指定前缀开头（兼容别名 model_startsWith）",
        "example": '{"modelStartsWith":"JX-"}',
    },
    {"key": "user", "label": "成员用户名等于指定值", "example": '{"user":"JX4"}'},
    {"key": "user_in", "label": "成员用户名在列表中", "example": '{"user_in":["JX4","JX5"]}'},
    {"key": "token_name", "label": "按 API Key 名称匹配", "example": '{"token_name":"JX12"}'},
    {"key": "hour_in", "label": "本地小时在列表中（0–23）", "example": '{"hour_in":[9,10,11]}'},
    {
        "key": "hour_range",
        "label": "本地小时区间（左闭右开：[9,12] 表示 9:00–11:59）",
        "example": '{"hour_range":[9,12]}',
    },
    {
        "key": "weekday_range",
        "label": "星期区间（周一=1，周日=7，两端都包含：[1,5] 即周一至周五）",
        "example": '{"weekday_range":[1,5]}',
    },
    {
        "key": "token_used_today_gte",
        "label": "有效当日已用额度 ≥ 阈值（quota；从 max(本地今日 00:00, 订阅 last_reset_at) 起算）",
        "example": '{"token_used_today_gte":50000000}',
    },
    {
        "key": "quota_used_percent_gte",
        "label": "当前订阅额度使用率 ≥ 百分比（无订阅按 0 计）",
        "example": '{"quota_used_percent_gte":97}',
    },
    {
        "key": "channel_name",
        "label": "渠道名匹配（scope=channels 的定时规则可用；请求钩子仅在 ctx 提供 channel_name 时生效）",
        "example": '{"channel_name":"MiniMax"}',
    },
    {"key": "request_path", "label": "请求接口路径匹配", "example": '{"request_path":"/v1/messages"}'},
    {
        "key": "field / op / value",
        "label": "通用写法：field 可为 model、user、user_id、token_name、token_id、hour、weekday、request_path、channel_name、token_used_today、quota_used_percent、stream；op 支持 eq、ne、gt、gte、lt、lte、in、contains、startswith、endswith、regex",
        "example": '{"field":"model","op":"eq","value":"my-model"}',
    },
]

ACTION_HELP: List[Dict[str, Any]] = [
    {"type": "request.set_model", "label": "改写请求模型", "example": '{"type":"request.set_model","value":"my-model"}'},
    {
        "type": "request.set_param",
        "label": "改写请求参数（支持点路径，如 temperature、extra.body）",
        "example": '{"type":"request.set_param","path":"temperature","value":0.2}',
    },
    {
        "type": "request.set_header",
        "label": "追加发往上游的请求头（禁止 host/content-length 等逐跳头）",
        "example": '{"type":"request.set_header","name":"x-trace-source","value":"myapi"}',
    },
    {
        "type": "route.force_channel",
        "label": "强制优先使用某渠道（名称或 id）",
        "example": '{"type":"route.force_channel","channel":"Deepseek"}',
    },
    {
        "type": "route.priority_replace",
        "label": "仅本次请求临时改写渠道优先级（数值越大越优先）",
        "example": '{"type":"route.priority_replace","channel":"MiniMax","priority":5}',
    },
    {
        "type": "reject",
        "label": "直接拒绝请求（返回指定状态码，默认 429）",
        "example": '{"type":"reject","status":429,"message":"当前时段暂停使用，请稍后再试","code":"time_window_blocked"}',
    },
    {
        "type": "usage.multiply",
        "label": "叠加计费倍率（如 2 表示双倍计费）",
        "example": '{"type":"usage.multiply","value":2}',
    },
    {
        "type": "on_error.retry_with",
        "label": "失败时优先改用指定渠道重试",
        "example": '{"type":"on_error.retry_with","channel":"Deepseek"}',
    },
    {
        "type": "token.disable / token.enable",
        "label": "定时停用/启用令牌（scope=tokens，trigger=schedule/both；含 token.enable 时按全部令牌评估，可恢复已停用/自动停用令牌）",
        "example": '{"type":"token.disable"}',
    },
    {
        "type": "subscription.reset",
        "label": "定时重置订阅用量（scope=subscriptions；last_reset_at 置为周期开始）",
        "example": '{"type":"subscription.reset"}',
    },
    {
        "type": "channel.disable / channel.enable",
        "label": "定时停用/启用渠道（scope=channels；含 channel.enable 时按全部渠道评估，enable 会清除熔断状态）",
        "example": '{"type":"channel.disable"}',
    },
    {
        "type": "channel.set_priority",
        "label": "定时调整渠道优先级（scope=channels）",
        "example": '{"type":"channel.set_priority","priority":1}',
    },
]

JS_TEMPLATE = """// 可用钩子（可只实现其中一部分）：
//   onRequest(ctx)          请求进入后、选渠道前；可改 ctx.body / ctx.route.force_channel /
//                           ctx.route.priority_replace / ctx.upstream_headers /
//                           ctx.usage_multiplier / ctx.reject={status,message,code}
//   onRoute(ctx, channels)  渠道重排：返回渠道 id 数组或渠道对象数组（如 [2,1] / [channels[1]]）；
//                           返回 undefined/null 保持当前顺序。channels 含 id、name、priority 等（不含 key）。
//   onResponse(ctx, resp)   resp={status, usage}；可改 ctx.usage / ctx.usage_multiplier 或 return {usage:{...}}
//   onUsage(ctx, usage)     可改 usage 并 return usage；ctx.usage_multiplier 生效
//   onSchedule(ctx)         ctx={now, mod}；可调用宿主 API；返回字符串或 {summary, detail} 对象
// 宿主 API（同步；沙箱内无网络/文件/进程，超时与内存受限）：
//   api.log(msg) / api.notify(msg) / api.getOption(key) / api.getOptions() / api.setOption(key, value)
//   api.getChannel(id) / api.setChannelPriority(id, priority) / api.getToken(id) / api.setTokenStatus(id, status)
//   api.getUser(id) / api.addAudit({action, summary, target_type, target_id})
// 说明：读取基于本次执行开始时的快照（不含渠道 key、令牌 key、密码 hash、system.secret_key）；
//       setOption/setChannelPriority/setTokenStatus/addAudit 在钩子成功返回后按顺序落库。
function onRequest(ctx) {
  api.log('model=' + ctx.request.model + ' user=' + ctx.user.username + ' hour=' + ctx.hour);
  // 示例：对 JX-test 成员在 22:00–07:00 拒绝请求
  // if (ctx.user.username === 'JX-test' && (ctx.hour >= 22 || ctx.hour < 7)) {
  //   ctx.reject = { status: 403, message: '当前时段不可用', code: 'time_blocked' };
  // }
  // ctx.body.temperature = 0.2;
  // ctx.route.force_channel = 'Deepseek';
  // ctx.route.priority_replace['MiniMax'] = 5;
  // ctx.upstream_headers['x-trace-source'] = 'myapi';
}
// function onRoute(ctx, channels) { return channels.map(function (c) { return c.id; }).reverse(); }
// function onResponse(ctx, resp) { /* resp.status, resp.usage */ }
// function onUsage(ctx, usage) { /* usage.prompt_tokens 等；return usage; */ }
// function onSchedule(ctx) {
//   api.setOption('mods.last_probe', String(ctx.now));
//   return { summary: '探测完成', detail: { at: ctx.now } };
// }
"""


# ---------------------------------------------------------------------------
# Field helpers
# ---------------------------------------------------------------------------

def _now() -> int:
    return now_ts()


def _parse_enabled(value: Any, label: str = "enabled") -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return int(value)
    raise ModValidationError("%s 必须为布尔值 true/false（或 0/1）" % label)


def _int_field(value: Any, label: str, min_value: int, max_value: int, message: Optional[str] = None) -> int:
    if isinstance(value, bool):
        raise ModValidationError(message or "%s 必须为 %d–%d 的整数" % (label, min_value, max_value))
    num: Optional[int] = None
    if isinstance(value, int):
        num = value
    elif isinstance(value, float) and value.is_integer():
        num = int(value)
    if num is None:
        raise ModValidationError(message or "%s 必须为 %d–%d 的整数" % (label, min_value, max_value))
    if num < min_value or num > max_value:
        raise ModValidationError(message or "%s 必须为 %d–%d 的整数" % (label, min_value, max_value))
    return num


def _normalize_kind(value: Any, creating: bool = False) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        value = "declarative"
    if not isinstance(value, str):
        raise ModValidationError("kind 只能为 declarative 或 javascript")
    kind = value.strip().lower()
    if kind == "builtin":
        raise ModValidationError(
            "不允许创建内置规则（内置规则由系统种子维护）" if creating else "不允许将规则改为内置规则"
        )
    if kind not in VALID_KINDS:
        raise ModValidationError("kind 只能为 declarative 或 javascript（当前 %r）" % value)
    return kind


def _normalize_trigger(value: Any) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return "request"
    if not isinstance(value, str):
        raise ModValidationError("trigger 只能为 request、schedule 或 both")
    trigger = value.strip().lower()
    if trigger not in VALID_TRIGGERS:
        raise ModValidationError("trigger 只能为 request、schedule 或 both（当前 %r）" % value)
    return trigger


def _normalize_scope(value: Any) -> str:
    if value is None or (isinstance(value, str) and not value.strip()):
        return "request"
    if not isinstance(value, str):
        raise ModValidationError("scope 只能为 request、tokens、channels 或 subscriptions")
    scope = value.strip().lower()
    if scope not in VALID_SCOPES:
        raise ModValidationError(
            "scope 只能为 request、tokens、channels 或 subscriptions（当前 %r）" % value
        )
    return scope


def _validate_name(value: Any) -> str:
    if not isinstance(value, str):
        raise ModValidationError("规则名称必须为字符串")
    name = value.strip()
    if not name:
        raise ModValidationError("规则名称不能为空")
    if len(name) > MAX_NAME_LEN:
        raise ModValidationError("规则名称长度不能超过 %d 个字符" % MAX_NAME_LEN)
    if any(ch in name for ch in ("\r", "\n", "\t")):
        raise ModValidationError("规则名称不能包含换行或制表符")
    return name


def _validate_description(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ModValidationError("description 必须为字符串")
    text = value.strip()
    if len(text) > MAX_DESCRIPTION_LEN:
        raise ModValidationError("description 长度不能超过 %d 个字符" % MAX_DESCRIPTION_LEN)
    return text


def _normalize_cron(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ModValidationError("cron_expr 必须为字符串")
    text = value.strip()
    if not text:
        return ""
    if len(text) > 255:
        raise ModValidationError("cron_expr 过长（上限 255 字符）")
    try:
        scheduler_module.validate_cron(text)
    except scheduler_module.CronError as exc:
        raise ModValidationError("cron_expr 无效: %s" % exc)
    return text


def _coerce_json_field(value: Any, expected_type: type, label: str, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, expected_type):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise ModValidationError("%s 不是合法 JSON: %s" % (label, str(exc)[:120]))
        if isinstance(parsed, expected_type):
            return parsed
    kind_text = "对象" if expected_type is dict else "数组"
    raise ModValidationError("%s 必须为 JSON %s" % (label, kind_text))


def _check_json(value: Any, label: str, limit: int) -> None:
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, TypeError) as exc:
        raise ModValidationError("%s 必须为合法 JSON（不能包含 NaN/Infinity 或不可序列化值）: %s" % (label, str(exc)[:120]))
    if len(text.encode("utf-8")) > limit:
        raise ModValidationError("%s 过大（上限 %d 字节）" % (label, limit))


def _validate_config_object(value: Any) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ModValidationError("config 必须为 JSON 对象")
    _check_json(value, "config", MAX_CONFIG_BYTES)
    return value


def _validate_script(script: Any) -> str:
    if script is None:
        script = ""
    if not isinstance(script, str):
        raise ModValidationError("script 必须为字符串")
    if len(script) > MAX_SCRIPT_CHARS:
        raise ModValidationError("script 过长（上限 %d 字符）" % MAX_SCRIPT_CHARS)
    try:
        jssandbox.validate_script(script)
    except JSSandboxError as exc:
        raise ModValidationError("script 无效: %s" % exc)
    return script


# ---------------------------------------------------------------------------
# Normalization / validation of a full custom rule
# ---------------------------------------------------------------------------

def _normalize_candidate(data: Dict[str, Any]) -> Dict[str, Any]:
    """Validate every field of a custom (declarative/javascript) rule."""
    name = _validate_name(data.get("name"))
    description = _validate_description(data.get("description"))
    kind = _normalize_kind(data.get("kind", "declarative"), creating=False)
    enabled = _parse_enabled(1 if data.get("enabled") is None else data.get("enabled"))
    priority_raw = data.get("priority")
    priority = (
        DEFAULT_PRIORITY
        if priority_raw is None
        else _int_field(priority_raw, "priority", 0, 1000, "priority 必须为 0–1000 的整数")
    )
    trigger = _normalize_trigger(data.get("trigger"))
    scope = _normalize_scope(data.get("scope"))
    schedule_raw = data.get("schedule_every")
    schedule_every = (
        0
        if schedule_raw is None
        else _int_field(
            schedule_raw,
            "schedule_every",
            0,
            MAX_SCHEDULE_EVERY,
            "schedule_every 必须为 0 或 ≥5 的整数（秒）",
        )
    )
    if schedule_every != 0 and schedule_every < MIN_SCHEDULE_EVERY:
        raise ModValidationError("schedule_every 必须为 0 或 ≥5 的整数（秒；当前 %s）" % schedule_every)
    cron_expr = _normalize_cron(data.get("cron_expr"))
    config = _validate_config_object(data.get("config", {}))
    script_raw = data.get("script")
    script = "" if script_raw is None else script_raw
    if not isinstance(script, str):
        raise ModValidationError("script 必须为字符串")
    when_raw = data.get("when")
    when = {} if when_raw is None else when_raw
    then_raw = data.get("then")
    then = [] if then_raw is None else then_raw

    # --- trigger / schedule consistency (both kinds) ---------------------
    if schedule_every > 0 and cron_expr:
        raise ModValidationError("schedule_every 与 cron_expr 只能二选一，请清空其中一个")
    if trigger == "request":
        if schedule_every > 0 or cron_expr:
            raise ModValidationError(
                "trigger='request' 的规则不能设置 schedule_every 或 cron_expr（如需定时请把 trigger 设为 schedule 或 both）"
            )
    else:
        if schedule_every == 0 and not cron_expr:
            raise ModValidationError(
                "trigger 为 schedule/both 的规则必须设置 schedule_every（≥5 秒）或 5 段 cron_expr"
            )

    if kind == "declarative":
        if script.strip():
            raise ModValidationError("声明式规则不使用 script；如需 JS 脚本请把 kind 设为 javascript")
        if not isinstance(when, dict):
            raise ModValidationError("when 必须是 JSON 对象")
        if not isinstance(then, list):
            raise ModValidationError("then 必须是动作数组")
        if trigger == "request":
            if scope != "request":
                raise ModValidationError("声明式规则 trigger='request' 时 scope 必须为 'request'（当前 %r）" % scope)
        else:
            if scope not in ("tokens", "channels", "subscriptions"):
                raise ModValidationError(
                    "声明式规则 trigger='schedule' 或 'both' 时 scope 必须为 tokens、channels 或 subscriptions（当前 %r）；"
                    "声明式定时规则只在调度器运行（请求钩子仅处理 scope='request' 的规则）" % scope
                )
        try:
            declarative.validate_when(when)
        except DeclarativeError as exc:
            raise ModValidationError("when 无效: %s" % exc)
        try:
            declarative.validate_then(then, trigger=trigger, scope=scope)
        except DeclarativeError as exc:
            raise ModValidationError("then 无效: %s" % exc)
        _check_json(when, "when", MAX_WHEN_BYTES)
        _check_json(then, "then", MAX_THEN_BYTES)
        script = ""
    else:  # javascript
        if not isinstance(when, dict) or when:
            raise ModValidationError("JS 规则不使用 when，请在脚本中实现条件判断（when 需为 {}）")
        if not isinstance(then, list) or then:
            raise ModValidationError("JS 规则不使用 then，请在脚本中实现动作（then 需为 []）")
        when = {}
        then = []
        script = _validate_script(script)

    return {
        "name": name,
        "description": description,
        "kind": kind,
        "enabled": enabled,
        "priority": priority,
        "trigger": trigger,
        "scope": scope,
        "schedule_every": schedule_every,
        "cron_expr": cron_expr,
        "when": when,
        "then": then,
        "script": script,
        "config": config,
    }


def _coerce_rule_json_fields(payload: Dict[str, Any], base_when: Any, base_then: Any, base_config: Any) -> Tuple[Any, Any, Any]:
    """Extract when/then/config from a create payload (accepts *_json aliases)."""
    if "when" in payload:
        when = _coerce_json_field(payload.get("when"), dict, "when", {})
    elif "when_json" in payload:
        when = _coerce_json_field(payload.get("when_json"), dict, "when", {})
    else:
        when = base_when
    if "then" in payload:
        then = _coerce_json_field(payload.get("then"), list, "then", [])
    elif "then_json" in payload:
        then = _coerce_json_field(payload.get("then_json"), list, "then", [])
    else:
        then = base_then
    if "config" in payload:
        config = _coerce_json_field(payload.get("config"), dict, "config", {})
    elif "config_json" in payload:
        config = _coerce_json_field(payload.get("config_json"), dict, "config", {})
    else:
        config = base_config
    return when, then, config


def _validate_builtin_patch(existing: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate a PATCH for a builtin mod; returns the fields to persist."""
    key = existing["builtin_key"]
    ignore_keys = {"id", "kind_label", "last_run_at", "last_status", "last_message", "last_duration_ms", "created_at", "updated_at"}
    compare_equal = {
        "name": existing["name"],
        "description": existing["description"],
        "kind": "builtin",
        "priority": existing["priority"],
        "trigger": existing["trigger"],
        "scope": existing["scope"],
        "cron_expr": existing["cron_expr"],
        "script": existing["script"],
        "when": existing["when"],
        "then": existing["then"],
        "config": existing["config"],  # only reached if not allowed? config is allowed
    }
    for field, value in payload.items():
        if field in ("enabled", "config", "config_json", "schedule_every"):
            continue
        if field in ignore_keys:
            continue
        if field == "builtin_key":
            if value not in (None, "", existing["builtin_key"]):
                raise ModValidationError("不允许修改内置规则的 builtin_key")
            continue
        if field in ("when_json", "then_json"):
            target = field[: -len("_json")]
            try:
                coerced = _coerce_json_field(value, dict if target == "when" else list, field, {} if target != "then" else [])
            except ModValidationError:
                raise ModValidationError("内置规则仅允许修改 enabled、config、schedule_every（不能修改 %s）" % field)
            if coerced != existing[target]:
                raise ModValidationError("内置规则仅允许修改 enabled、config、schedule_every（不能修改 %s）" % field)
            continue
        if field in compare_equal:
            expected = compare_equal[field]
            if field == "name" and isinstance(value, str):
                same = value.strip() == expected
            elif field == "description":
                same = ("" if value is None else str(value).strip()) == expected
            elif field == "cron_expr":
                same = ("" if value is None else str(value).strip()) == expected
            elif field == "script":
                same = ("" if value is None else value) == expected
            elif field == "kind":
                same = isinstance(value, str) and value.strip().lower() == "builtin"
            else:
                same = value == expected
            if not same:
                raise ModValidationError(
                    "内置规则仅允许修改 enabled、config、schedule_every（不能修改 %s）" % field
                )
            continue
        raise ModValidationError(
            "内置规则仅允许修改 enabled、config、schedule_every（不能修改 %s）" % field
        )

    out: Dict[str, Any] = {
        "enabled": existing["enabled"],
        "schedule_every": existing["schedule_every"],
        "config": existing["config"],
    }
    if "enabled" in payload and payload.get("enabled") is not None:
        out["enabled"] = _parse_enabled(payload.get("enabled"))
    if "schedule_every" in payload and payload.get("schedule_every") is not None:
        every = _int_field(
            payload.get("schedule_every"),
            "schedule_every",
            0,
            MAX_SCHEDULE_EVERY,
            "schedule_every 必须为 0 或 ≥5 的整数（秒）",
        )
        if every != 0 and every < MIN_SCHEDULE_EVERY:
            raise ModValidationError("schedule_every 必须为 0 或 ≥5 的整数（秒；当前 %s）" % every)
        out["schedule_every"] = every
    if "config" in payload or "config_json" in payload:
        raw = payload.get("config") if "config" in payload else payload.get("config_json")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError) as exc:
                raise ModValidationError("config 不是合法 JSON: %s" % str(exc)[:120])
        if raw is None:
            raw = {}
        if not isinstance(raw, dict):
            raise ModValidationError("config 必须为 JSON 对象")
        # Builtin config PATCH semantics: shallow-merge over defaults + existing.
        base: Dict[str, Any] = {}
        if key == "daily_cap":
            # daily_cap has no user-editable threshold any more: budgets live on
            # employees' active day subscriptions.  Only the optional mode
            # marker is accepted; never merge a legacy threshold_quota back in
            # (so an explicit config:{} cleanly resets an un-migrated row).
            base = dict(builtin.DEFAULT_DAILY_CAP_CONFIG)
        elif key == "minimax_priority":
            base = dict(builtin.DEFAULT_MINIMAX_CONFIG)
            base.update(existing["config"] if isinstance(existing["config"], dict) else {})
        else:
            base.update(existing["config"] if isinstance(existing["config"], dict) else {})
        base.update(raw)
        try:
            merged = builtin.validate_builtin_config(key, base)
        except ValueError as exc:
            raise ModValidationError("config 无效: %s" % exc)
        _check_json(merged, "config", MAX_CONFIG_BYTES)
        out["config"] = merged
    return out


# ---------------------------------------------------------------------------
# Queries / serialization
# ---------------------------------------------------------------------------

def _run_to_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    detail: Any = {}
    raw_detail = row.get("detail")
    if isinstance(raw_detail, str) and raw_detail.strip():
        try:
            parsed = json.loads(raw_detail)
            if isinstance(parsed, dict):
                detail = parsed
        except (ValueError, TypeError):
            detail = {}
    return {
        "id": int(row.get("id") or 0),
        "mod_id": int(row.get("mod_id") or 0),
        "mod_name": str(row.get("mod_name") or ""),
        "trigger": str(row.get("trigger") or ""),
        "status": str(row.get("status") or ""),
        "summary": str(row.get("summary") or ""),
        "detail": detail,
        "duration_ms": int(row.get("duration_ms") or 0),
        "created_at": int(row.get("created_at") or 0),
    }


def _query_runs(db: Database, limit: int, mod_id: Optional[int] = None) -> List[Dict[str, Any]]:
    try:
        limit_i = int(limit)
    except (TypeError, ValueError, OverflowError):
        limit_i = 30
    if limit_i <= 0:
        return []
    if mod_id is None:
        rows = db.query(
            "SELECT r.*, COALESCE(m.name, '(已删除规则)') AS mod_name FROM mod_runs r "
            "LEFT JOIN mods m ON m.id = r.mod_id ORDER BY r.id DESC LIMIT ?",
            (limit_i,),
        )
    else:
        rows = db.query(
            "SELECT r.*, COALESCE(m.name, '(已删除规则)') AS mod_name FROM mod_runs r "
            "LEFT JOIN mods m ON m.id = r.mod_id WHERE r.mod_id=? ORDER BY r.id DESC LIMIT ?",
            (int(mod_id), limit_i),
        )
    return [_run_to_dict(r) for r in rows]


def get_mod(db: Database, mod_id: Any) -> Optional[Dict[str, Any]]:
    """Return a mod dict (API shape) or None when it does not exist."""
    try:
        mid = int(mod_id)
    except (TypeError, ValueError, OverflowError):
        return None
    row = db.query_one("SELECT * FROM mods WHERE id=?", (mid,))
    if row is None:
        return None
    mod = _row_to_mod(row)
    mod["kind_label"] = KIND_LABELS.get(mod.get("kind") or "", mod.get("kind") or "")
    return mod


def list_mods(
    db: Database, runs_limit: int = 30, scheduler: Any = None
) -> Dict[str, Any]:
    """Payload for ``GET /api/admin/mods``: items + runs + meta."""
    try:
        limit = int(runs_limit)
    except (TypeError, ValueError, OverflowError):
        limit = 30
    limit = max(0, min(100, limit))
    rows = db.query("SELECT * FROM mods ORDER BY priority ASC, id ASC")
    items: List[Dict[str, Any]] = []
    for row in rows:
        mod = _row_to_mod(row)
        mod["kind_label"] = KIND_LABELS.get(mod.get("kind") or "", mod.get("kind") or "")
        items.append(mod)
    runs = _query_runs(db, limit) if limit > 0 else []
    if scheduler is not None and hasattr(scheduler, "status"):
        try:
            sched_status = scheduler.status()
        except Exception:
            sched_status = scheduler_module.get_scheduler_status()
    else:
        sched_status = scheduler_module.get_scheduler_status()
    # Read-only employee daily-budget snapshot for the rule center: daily_cap
    # follows each employee's active day subscription, so show who has which
    # budget next to the rule instead of a misleading fixed ¥50 threshold.
    try:
        budget_overview = builtin.daily_budget_overview(db)
    except Exception:
        logger.exception("failed to build daily_budget_overview for list_mods")
        budget_overview = {
            "mode": builtin.DAILY_CAP_MODE,
            "employees": 0,
            "budgets": [],
            "custom_count": 0,
            "counts_by_budget": {},
            "error": "overview_unavailable",
        }
    meta: Dict[str, Any] = {
        "scheduler": sched_status,
        "condition_help": CONDITION_HELP,
        "action_help": ACTION_HELP,
        "js_template": JS_TEMPLATE,
        "js_sandbox": jssandbox.describe(),
        "daily_budget_overview": budget_overview,
        "limits": {
            "min_schedule_every": MIN_SCHEDULE_EVERY,
            "max_runs": MAX_MOD_RUNS,
            "max_script_chars": MAX_SCRIPT_CHARS,
            "max_when_bytes": MAX_WHEN_BYTES,
            "max_then_bytes": MAX_THEN_BYTES,
            "max_config_bytes": MAX_CONFIG_BYTES,
        },
    }
    return {"items": items, "runs": runs, "meta": meta}


def list_mod_runs(db: Database, mod_id: Any, limit: int = 50) -> Dict[str, Any]:
    """Payload for ``GET /api/admin/mods/{id}/runs``: ``{"runs": [...]}``."""
    try:
        mid = int(mod_id)
    except (TypeError, ValueError, OverflowError):
        raise ModNotFoundError("规则不存在")
    if db.query_one("SELECT id FROM mods WHERE id=?", (mid,)) is None:
        raise ModNotFoundError("规则不存在")
    try:
        limit_i = int(limit)
    except (TypeError, ValueError, OverflowError):
        limit_i = 50
    limit_i = max(1, min(200, limit_i))
    return {"runs": _query_runs(db, limit_i, mod_id=mid)}


# Alias kept for callers that prefer the "get" naming.
get_mod_runs = list_mod_runs


# ---------------------------------------------------------------------------
# Builtin seeding
# ---------------------------------------------------------------------------

# Pre-v1.4.4 staff wording (escaped so the retired term isn't embedded in code
# listings); only used to refresh generated last_message text on upgrade.
_LEGACY_STAFF_TERM = "\u5458\u5de5"

def ensure_builtin_mods(db: Database) -> None:
    """Seed the remaining builtin rule(s) and retire the old budget rules.

    Matching is by ``builtin_key`` first, and an existing mod with the same
    name (user-created) is left untouched.  Existing builtin rows keep their
    runtime state (``enabled`` / ``schedule_every`` / ``last_run_at`` / ...);
    only system-owned wording is synced.

    v1.5.0 migration (idempotent): ``daily_cap`` and ``subscription_reset`` are
    retired because budgets are enforced solely by the request gate and no
    longer auto-disable tokens.  Their rows and run history are removed, and
    tokens still flagged ``auto_disabled=1`` by the old budget rules are
    restored (``status=1, auto_disabled=0``).  Custom rules named like the old
    builtins are untouched.
    """
    now = _now()
    inserted = 0
    migrated = 0
    retired = 0
    restored_tokens = 0
    with db.transaction() as conn:
        placeholders = ",".join("?" for _ in RETIRED_BUILTIN_KEYS)
        retired_rows = conn.execute(
            "SELECT id FROM mods WHERE builtin_key IN (%s)" % placeholders,
            RETIRED_BUILTIN_KEYS,
        ).fetchall()
        for row in retired_rows:
            mid = int(row["id"])
            conn.execute("DELETE FROM mod_runs WHERE mod_id=?", (mid,))
            conn.execute("DELETE FROM mods WHERE id=?", (mid,))
            retired += 1
        cur = conn.execute(
            "UPDATE tokens SET status=1, auto_disabled=0, updated_at=? WHERE auto_disabled=1",
            (now,),
        )
        restored_tokens = int(cur.rowcount or 0)
        for definition in builtin.BUILTIN_MODS:
            key = definition["builtin_key"]
            try:
                existing_key = conn.execute(
                    "SELECT id FROM mods WHERE builtin_key=? LIMIT 1", (key,)
                ).fetchone()
                if existing_key is not None:
                    row = conn.execute(
                        "SELECT id, name, description, config_json, last_message FROM mods WHERE id=?",
                        (existing_key["id"],),
                    ).fetchone()
                    if row is None:
                        continue
                    # v1.4.4 terminology rename: the last-run summary shown on
                    # the rule card is generated text, not user content — move
                    # legacy staff wording (escaped below so the old term is not
                    # carried around in listings) to "成员" so an idle/disabled
                    # rule does not keep showing it until it runs again.
                    # Historical mod_runs.summary rows are left untouched.
                    old_last_message = str(row["last_message"] or "")
                    new_last_message = (
                        old_last_message.replace(_LEGACY_STAFF_TERM, "成员")
                        if _LEGACY_STAFF_TERM in old_last_message
                        else None
                    )
                    if key == "daily_cap":
                        # Legacy row = old name / old description / old config
                        # ({"threshold_quota": 50000000}) or anything that is not
                        # exactly the new default config (e.g. demo-seed residue).
                        cfg = builtin._as_dict(row["config_json"])
                        is_new = (
                            cfg == definition["config"]
                            and str(row["name"] or "") == definition["name"]
                            and str(row["description"] or "") == definition["description"]
                        )
                        if not is_new:
                            conn.execute(
                                "UPDATE mods SET name=?, description=?, config_json=?, updated_at=? WHERE id=?",
                                (
                                    definition["name"],
                                    definition["description"],
                                    json.dumps(definition["config"], ensure_ascii=False, separators=(",", ":")),
                                    now,
                                    int(row["id"]),
                                ),
                            )
                            migrated += 1
                        if new_last_message is not None:
                            conn.execute(
                                "UPDATE mods SET last_message=?, updated_at=? WHERE id=?",
                                (new_last_message, now, int(row["id"])),
                            )
                        continue
                    # Descriptions are system-owned for builtin rules (the admin
                    # API only allows enabled/config/schedule edits), so keep
                    # existing installations in sync with the current wording.
                    if str(row["description"] or "") != definition["description"]:
                        conn.execute(
                            "UPDATE mods SET description=?, updated_at=? WHERE id=?",
                            (definition["description"], now, existing_key["id"]),
                        )
                    if new_last_message is not None:
                        conn.execute(
                            "UPDATE mods SET last_message=?, updated_at=? WHERE id=?",
                            (new_last_message, now, int(row["id"])),
                        )
                    continue
                existing_name = conn.execute(
                    "SELECT id FROM mods WHERE name=? LIMIT 1", (definition["name"],)
                ).fetchone()
                if existing_name is not None:
                    logger.warning(
                        "ensure_builtin_mods: name %r is already used by mod #%s; skipping builtin seed %r",
                        definition["name"],
                        existing_name["id"],
                        key,
                    )
                    continue
                conn.execute(
                    "INSERT INTO mods(name, description, kind, enabled, priority, trigger, schedule_every, "
                    "cron_expr, scope, when_json, then_json, script, config_json, builtin_key, created_at, updated_at) "
                    "VALUES(?, ?, 'builtin', 1, ?, 'schedule', ?, '', ?, '{}', '[]', '', ?, ?, ?, ?)",
                    (
                        definition["name"],
                        definition["description"],
                        int(definition["priority"]),
                        int(definition["schedule_every"]),
                        definition["scope"],
                        json.dumps(definition["config"], ensure_ascii=False, separators=(",", ":")),
                        key,
                        now,
                        now,
                    ),
                )
                inserted += 1
            except sqlite3.IntegrityError:
                logger.warning("ensure_builtin_mods: concurrent insert conflict for %r; skipped", key)
    if inserted or migrated or retired or restored_tokens:
        bump_mods_revision()
    if migrated:
        logger.info("ensure_builtin_mods: migrated %d legacy daily_cap builtin row(s)", migrated)
    if retired or restored_tokens:
        logger.info(
            "ensure_builtin_mods: retired %d budget builtin rule(s) and restored %d auto-disabled token(s)",
            retired, restored_tokens,
        )


# Alias name (some callers refer to seeding as seed_builtin_mods).
seed_builtin_mods = ensure_builtin_mods


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

def create_mod(db: Database, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Create a custom declarative/javascript rule; returns the API mod dict."""
    if not isinstance(payload, dict):
        raise ModValidationError("请求体必须是 JSON 对象")
    raw: Dict[str, Any] = {
        "name": payload.get("name"),
        "description": payload.get("description", ""),
        "kind": payload.get("kind", "declarative"),
        "enabled": payload.get("enabled", True),
        "priority": payload.get("priority", DEFAULT_PRIORITY),
        "trigger": payload.get("trigger", "request"),
        "scope": payload.get("scope", "request"),
        "schedule_every": payload.get("schedule_every", 0),
        "cron_expr": payload.get("cron_expr", ""),
        "script": payload.get("script", ""),
    }
    if raw["enabled"] is None:
        raw["enabled"] = True
    if raw["priority"] is None:
        raw["priority"] = DEFAULT_PRIORITY
    if raw["trigger"] is None:
        raw["trigger"] = "request"
    if raw["scope"] is None:
        raw["scope"] = "request"
    if raw["schedule_every"] is None:
        raw["schedule_every"] = 0
    if raw["cron_expr"] is None:
        raw["cron_expr"] = ""
    if raw["script"] is None:
        raw["script"] = ""
    kind = _normalize_kind(raw["kind"], creating=True)
    raw["kind"] = kind
    when, then, config = _coerce_rule_json_fields(payload, {}, [], {})
    raw["when"] = when
    raw["then"] = then
    raw["config"] = config
    # Reject builtin_key provisioning from API payloads.
    if payload.get("builtin_key"):
        raise ModValidationError("不允许设置 builtin_key（内置规则由系统种子维护）")
    norm = _normalize_candidate(raw)
    if db.query_one("SELECT id FROM mods WHERE name=?", (norm["name"],)) is not None:
        raise ModValidationError("规则名称已存在: %s" % norm["name"])
    now = _now()
    row_id = db.execute(
        "INSERT INTO mods(name, description, kind, enabled, priority, trigger, schedule_every, cron_expr, scope, "
        "when_json, then_json, script, config_json, builtin_key, created_at, updated_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?)",
        (
            norm["name"],
            norm["description"],
            norm["kind"],
            norm["enabled"],
            norm["priority"],
            norm["trigger"],
            norm["schedule_every"],
            norm["cron_expr"],
            norm["scope"],
            json.dumps(norm["when"], ensure_ascii=False, separators=(",", ":")),
            json.dumps(norm["then"], ensure_ascii=False, separators=(",", ":")),
            norm["script"],
            json.dumps(norm["config"], ensure_ascii=False, separators=(",", ":")),
            now,
            now,
        ),
    )
    bump_mods_revision()
    created = get_mod(db, row_id)
    if created is None:  # pragma: no cover - defensive
        raise ModValidationError("规则创建失败")
    return created


def _update_builtin(db: Database, existing: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    patch = _validate_builtin_patch(existing, payload)
    now = _now()
    db.execute(
        "UPDATE mods SET enabled=?, schedule_every=?, config_json=?, updated_at=? WHERE id=?",
        (
            int(patch["enabled"]),
            int(patch["schedule_every"]),
            json.dumps(patch["config"], ensure_ascii=False, separators=(",", ":")),
            now,
            int(existing["id"]),
        ),
    )
    bump_mods_revision()
    updated = get_mod(db, existing["id"])
    if updated is None:  # pragma: no cover
        raise ModNotFoundError("规则不存在")
    return updated


def _update_custom(db: Database, existing: Dict[str, Any], payload: Dict[str, Any]) -> Dict[str, Any]:
    if payload.get("builtin_key") not in (None, ""):
        raise ModValidationError("不允许修改 builtin_key")
    candidate: Dict[str, Any] = {
        "name": existing["name"],
        "description": existing["description"],
        "kind": existing["kind"],
        "enabled": existing["enabled"],
        "priority": existing["priority"],
        "trigger": existing["trigger"],
        "scope": existing["scope"],
        "schedule_every": existing["schedule_every"],
        "cron_expr": existing["cron_expr"],
        "script": existing["script"],
        "when": existing["when"],
        "then": existing["then"],
        "config": existing["config"],
    }
    if "name" in payload and payload.get("name") is not None:
        candidate["name"] = payload.get("name")
    if "description" in payload:
        candidate["description"] = payload.get("description")
    if "enabled" in payload and payload.get("enabled") is not None:
        candidate["enabled"] = payload.get("enabled")
    if "priority" in payload and payload.get("priority") is not None:
        candidate["priority"] = payload.get("priority")
    if "trigger" in payload and payload.get("trigger") is not None:
        candidate["trigger"] = payload.get("trigger")
    if "scope" in payload and payload.get("scope") is not None:
        candidate["scope"] = payload.get("scope")
    if "schedule_every" in payload and payload.get("schedule_every") is not None:
        candidate["schedule_every"] = payload.get("schedule_every")
    if "cron_expr" in payload and payload.get("cron_expr") is not None:
        candidate["cron_expr"] = payload.get("cron_expr")
    if "script" in payload:
        candidate["script"] = "" if payload.get("script") is None else payload.get("script")
    when, then, config = _coerce_rule_json_fields(
        payload, candidate["when"], candidate["then"], candidate["config"]
    )
    candidate["when"] = when
    candidate["then"] = then
    candidate["config"] = config

    new_kind = _normalize_kind(
        payload.get("kind") if payload.get("kind") is not None else existing["kind"], creating=False
    )
    kind_changed = new_kind != existing["kind"]
    candidate["kind"] = new_kind
    if kind_changed:
        if new_kind == "javascript":
            # Clear declarative-only fields; keep/provided script is validated below.
            candidate["when"] = {}
            candidate["then"] = []
            if "script" not in payload:
                candidate["script"] = existing.get("script") or ""
        else:
            candidate["script"] = ""

    norm = _normalize_candidate(candidate)
    dup = db.query_one(
        "SELECT id FROM mods WHERE name=? AND id<>?", (norm["name"], int(existing["id"]))
    )
    if dup is not None:
        raise ModValidationError("规则名称已存在: %s" % norm["name"])
    now = _now()
    db.execute(
        "UPDATE mods SET name=?, description=?, kind=?, enabled=?, priority=?, trigger=?, schedule_every=?, "
        "cron_expr=?, scope=?, when_json=?, then_json=?, script=?, config_json=?, updated_at=? WHERE id=?",
        (
            norm["name"],
            norm["description"],
            norm["kind"],
            norm["enabled"],
            norm["priority"],
            norm["trigger"],
            norm["schedule_every"],
            norm["cron_expr"],
            norm["scope"],
            json.dumps(norm["when"], ensure_ascii=False, separators=(",", ":")),
            json.dumps(norm["then"], ensure_ascii=False, separators=(",", ":")),
            norm["script"],
            json.dumps(norm["config"], ensure_ascii=False, separators=(",", ":")),
            now,
            int(existing["id"]),
        ),
    )
    bump_mods_revision()
    updated = get_mod(db, existing["id"])
    if updated is None:  # pragma: no cover
        raise ModNotFoundError("规则不存在")
    return updated


def update_mod(db: Database, mod_id: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    """PATCH a mod.  Builtin rules only accept enabled/config/schedule_every."""
    if not isinstance(payload, dict):
        raise ModValidationError("请求体必须是 JSON 对象")
    try:
        mid = int(mod_id)
    except (TypeError, ValueError, OverflowError):
        raise ModNotFoundError("规则不存在")
    row = db.query_one("SELECT * FROM mods WHERE id=?", (mid,))
    if row is None:
        raise ModNotFoundError("规则不存在")
    existing = _row_to_mod(row)
    if existing["kind"] == "builtin":
        return _update_builtin(db, existing, payload)
    return _update_custom(db, existing, payload)


def delete_mod(db: Database, mod_id: Any) -> None:
    """Delete a custom mod and its runs.  Builtin rules cannot be deleted."""
    try:
        mid = int(mod_id)
    except (TypeError, ValueError, OverflowError):
        raise ModNotFoundError("规则不存在")
    row = db.query_one("SELECT id, name, kind, builtin_key FROM mods WHERE id=?", (mid,))
    if row is None:
        raise ModNotFoundError("规则不存在")
    if str(row.get("kind") or "") == "builtin" or row.get("builtin_key"):
        raise ModValidationError("内置规则不允许删除（仅可停用或调整配置）")
    with db.transaction() as conn:
        conn.execute("DELETE FROM mod_runs WHERE mod_id=?", (mid,))
        conn.execute("DELETE FROM mods WHERE id=?", (mid,))
    bump_mods_revision()
    return None


def toggle_mod(db: Database, mod_id: Any, enabled: Any) -> Dict[str, Any]:
    """Enable/disable a mod (builtin allowed); returns the updated mod dict."""
    try:
        mid = int(mod_id)
    except (TypeError, ValueError, OverflowError):
        raise ModNotFoundError("规则不存在")
    row = db.query_one("SELECT id FROM mods WHERE id=?", (mid,))
    if row is None:
        raise ModNotFoundError("规则不存在")
    if isinstance(enabled, str):
        low = enabled.strip().lower()
        if low in ("true", "1", "yes", "on"):
            flag = 1
        elif low in ("false", "0", "no", "off"):
            flag = 0
        else:
            raise ModValidationError("enabled 必须为布尔值 true/false")
    else:
        flag = _parse_enabled(enabled)
    db.execute("UPDATE mods SET enabled=?, updated_at=? WHERE id=?", (flag, _now(), mid))
    bump_mods_revision()
    updated = get_mod(db, mid)
    if updated is None:  # pragma: no cover
        raise ModNotFoundError("规则不存在")
    return updated


__all__ = [
    "ModValidationError",
    "ModNotFoundError",
    "KIND_LABELS",
    "CONDITION_HELP",
    "ACTION_HELP",
    "JS_TEMPLATE",
    "ensure_builtin_mods",
    "seed_builtin_mods",
    "list_mods",
    "get_mod",
    "get_mod_runs",
    "list_mod_runs",
    "create_mod",
    "update_mod",
    "delete_mod",
    "toggle_mod",
]
