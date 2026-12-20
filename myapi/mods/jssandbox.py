"""Sandboxed JavaScript execution for MyAPI mods.

Design notes
------------
* Backends (in priority order):
    1. ``quickjs`` — the ``quickjs`` Python package: on the deployment host (Python 3.8)
       that is ``quickjs==1.19.4``; on local Python >= 3.10 it is
       ``quickjs-ng``.  Both expose ``import quickjs`` and ``Context``.
    2. ``py_mini_racer`` — optional V8 fallback.
    3. none — every JS rule reports a clear error ("JS 沙箱不可用") at run
       time; importing the module or running other mods never fails.
* The quickjs bindings refuse Python callbacks while a time limit is armed
  ("Can not call into Python with a time limit set"), so the host API is NOT
  implemented with ``add_callable``.  Instead each execution receives a
  read-only-ish JSON snapshot of options/channels/tokens/users and records
  host writes into a journal.  The engine applies the journal to SQLite after
  the hook returned successfully.  This gives us hard time/memory limits and
  a small, auditable host API surface.
* Nothing here raises to the caller of :func:`run_hook`; all failures are
  returned as a structured result dict.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from typing import Any, Dict, List, Optional

logger = logging.getLogger("myapi.mods.jssandbox")

HOOKS = ("onRequest", "onRoute", "onResponse", "onUsage", "onSchedule")
DEFAULT_TIMEOUT_MS = 300
DEFAULT_MEMORY_LIMIT_MB = 32
DEFAULT_MAX_STACK_KB = 512
MAX_SCRIPT_CHARS = 65536
MAX_LOGS = 200
MAX_CALLS = 200

_HOOK_RE = re.compile(r"\bon(?:Request|Route|Response|Usage|Schedule)\b")


class JSSandboxError(ValueError):
    """Raised by :func:`validate_script` for invalid scripts."""


# ---------------------------------------------------------------------------
# Backend detection (optional imports)
# ---------------------------------------------------------------------------

_quickjs: Any = None
_mini_racer_cls: Any = None
_QUICKJS_IMPORT_ERROR = ""
_RACER_IMPORT_ERROR = ""

try:  # preferred: quickjs / quickjs-ng
    import quickjs as _quickjs_mod  # type: ignore

    if (
        hasattr(_quickjs_mod, "Context")
        and hasattr(_quickjs_mod.Context, "eval")
        and hasattr(_quickjs_mod.Context, "set_time_limit")
    ):
        _quickjs = _quickjs_mod
    else:
        _QUICKJS_IMPORT_ERROR = "quickjs 模块缺少 Context.eval/set_time_limit"
        _quickjs = None
except Exception as exc:  # pragma: no cover - depends on environment
    _QUICKJS_IMPORT_ERROR = str(exc) or exc.__class__.__name__
    _quickjs = None

if _quickjs is None:
    try:  # optional fallback: mini-racer
        from py_mini_racer import MiniRacer as _MiniRacer  # type: ignore

        _mini_racer_cls = _MiniRacer
    except Exception as exc:  # pragma: no cover - depends on environment
        _RACER_IMPORT_ERROR = str(exc) or exc.__class__.__name__
        _mini_racer_cls = None

_BACKEND = "quickjs" if _quickjs is not None else ("mini-racer" if _mini_racer_cls is not None else "")


def available() -> bool:
    """True when a JS engine backend is importable."""
    return bool(_BACKEND)


def backend_name() -> str:
    """``"quickjs"``, ``"mini-racer"`` or ``""`` when unavailable."""
    return _BACKEND


def unavailable_reason() -> str:
    if _BACKEND:
        return ""
    parts = []
    if _QUICKJS_IMPORT_ERROR:
        parts.append("quickjs: " + _QUICKJS_IMPORT_ERROR)
    if _RACER_IMPORT_ERROR:
        parts.append("py_mini_racer: " + _RACER_IMPORT_ERROR)
    return "; ".join(parts) or "未安装 quickjs 或 py_mini_racer"


def describe() -> Dict[str, Any]:
    return {"available": available(), "backend": backend_name(), "error": unavailable_reason()}


# ---------------------------------------------------------------------------
# JS sources
# ---------------------------------------------------------------------------

# The prelude defines ``api`` inside the sandbox.  It only touches the JSON
# snapshot and the local journal; no Python callback happens during eval.
_PRELUDE_BODY = r"""
(function(){
  var state = __MYAPI_STATE__;
  var env = (typeof __MYAPI_ENV__ !== 'undefined' && __MYAPI_ENV__) ? __MYAPI_ENV__ : {};
  var options = env.options || {};
  var channels = env.channels || {};
  var tokens = env.tokens || {};
  var users = env.users || {};
  var G = (typeof globalThis !== 'undefined') ? globalThis : this;
  function str(v) { return String(v); }
  function intVal(v, name) {
    var n = Number(v);
    if (!isFinite(n) || Math.floor(n) !== n) { throw new Error('api.' + name + ': 参数必须是整数'); }
    return n;
  }
  function pushCall(c) {
    if (state.calls.length >= __MAX_CALLS__) { throw new Error('宿主 API 调用次数超过上限（' + __MAX_CALLS__ + '）'); }
    state.calls.push(c);
  }
  function log(msg) {
    state.logs.push(str(msg));
    if (state.logs.length > __MAX_LOGS__) state.logs.shift();
    return true;
  }
  var api = {
    log: function(msg) { return log(msg); },
    notify: function(msg) { return log('[notify] ' + str(msg)); },
    getOption: function(key) {
      key = str(key);
      if (key === 'system.secret_key') return null;
      return Object.prototype.hasOwnProperty.call(options, key) ? options[key] : null;
    },
    getOptions: function() {
      var out = {};
      for (var k in options) { if (Object.prototype.hasOwnProperty.call(options, k)) out[k] = options[k]; }
      return out;
    },
    setOption: function(key, value) {
      key = str(key);
      if (key === 'system.secret_key') { throw new Error('api.setOption: 禁止修改 system.secret_key'); }
      var stored;
      if (typeof value === 'string') stored = value;
      else if (value === null || value === undefined) stored = '';
      else if (typeof value === 'number' || typeof value === 'boolean') stored = String(value);
      else {
        try { stored = JSON.stringify(value); } catch (e) { throw new Error('api.setOption: value 无法序列化'); }
        if (typeof stored === 'undefined') stored = '';
      }
      pushCall(['setOption', key, stored]);
      options[key] = stored;
      return true;
    },
    setChannelPriority: function(id, priority) {
      id = intVal(id, 'setChannelPriority');
      priority = intVal(priority, 'setChannelPriority');
      if (priority < -1000 || priority > 1000) throw new Error('api.setChannelPriority: priority 超出范围 -1000..1000');
      pushCall(['setChannelPriority', id, priority]);
      if (channels[id]) channels[id].priority = priority;
      return true;
    },
    setTokenStatus: function(id, status) {
      id = intVal(id, 'setTokenStatus');
      status = intVal(status, 'setTokenStatus');
      if (status !== 1 && status !== 2) throw new Error('api.setTokenStatus: status 只能为 1 或 2');
      pushCall(['setTokenStatus', id, status]);
      if (tokens[id]) { tokens[id].status = status; if (status === 1) tokens[id].auto_disabled = 0; }
      return true;
    },
    getChannel: function(id) { id = intVal(id, 'getChannel'); return channels[id] || null; },
    getToken: function(id) { id = intVal(id, 'getToken'); return tokens[id] || null; },
    getUser: function(id) { id = intVal(id, 'getUser'); return users[id] || null; },
    addAudit: function() {
      var rec;
      if (arguments.length === 1 && arguments[0] && typeof arguments[0] === 'object') {
        var o = arguments[0];
        rec = {action: str(o.action || 'mod.audit'), summary: str(o.summary || ''), target_type: str(o.target_type || ''), target_id: str(o.target_id || '')};
      } else {
        rec = {action: str(arguments[0] || 'mod.audit'), summary: str(arguments[1] || ''), target_type: arguments.length > 2 ? str(arguments[2]) : '', target_id: arguments.length > 3 ? str(arguments[3]) : ''};
      }
      pushCall(['addAudit', rec]);
      return true;
    }
  };
  Object.freeze(api);
  try {
    Object.defineProperty(G, 'api', {value: api, writable: false, configurable: false, enumerable: true});
  } catch (e) {
    G.api = api;
  }
})();
"""


def _js_json(value: Any) -> str:
    """Serialize to a JS literal; escape U+2028/2029 for older engines."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _dispatch_source(hook: str, payload: Dict[str, Any]) -> str:
    ctx_json = _js_json(payload.get("ctx") if isinstance(payload.get("ctx"), dict) else {})
    extra_vars: List[str] = []
    call_args = "__ctx"
    if hook == "onRoute":
        extra_vars.append(
            "var __channels = %s;" % _js_json(payload.get("channels") if isinstance(payload.get("channels"), list) else [])
        )
        call_args = "__ctx, __channels"
    elif hook == "onResponse":
        extra_vars.append(
            "var __resp = %s;" % _js_json(payload.get("resp") if isinstance(payload.get("resp"), dict) else {})
        )
        call_args = "__ctx, __resp"
    elif hook == "onUsage":
        extra_vars.append(
            "var __usageArg = %s;" % _js_json(payload.get("usage") if isinstance(payload.get("usage"), dict) else {})
        )
        extra_vars.append("if (!__ctx.usage || typeof __ctx.usage !== 'object') { __ctx.usage = __usageArg; }")
        call_args = "__ctx, __ctx.usage"
    lines = [
        "(function(){",
        "  var __state = __MYAPI_STATE__;",
        "  var __ctx = " + ctx_json + ";",
    ]
    lines.extend("  " + line for line in extra_vars)
    lines.extend(
        [
            "  if (typeof " + hook + " !== 'function') {",
            "    return JSON.stringify({ok: true, missing: true, logs: __state.logs.slice(0, 50), calls: []});",
            "  }",
            "  var __ret, __hasRet = false, __err = null;",
            "  try {",
            "    __ret = " + hook + "(" + call_args + ");",
            "    __hasRet = (typeof __ret !== 'undefined');",
            "  } catch (e) {",
            "    try { __err = (e && e.name ? String(e.name) : 'Error') + ': ' + ((e && e.message !== undefined) ? String(e.message) : String(e)); } catch (e2) { __err = 'JS 异常'; }",
            "  }",
            "  if (__err !== null) {",
            "    var __errOut = {ok: false, error: __err, logs: __state.logs.slice(0, 100), calls: []};",
            "    try { return JSON.stringify(__errOut); } catch (e3) { return '{\"ok\":false,\"error\":\"JS 异常\",\"logs\":[],\"calls\":[]}'; }",
            "  }",
            "  var __out = {ok: true, missing: false, has_ret: __hasRet, logs: __state.logs.slice(0, 100)};",
            "  try { __out.ret = (__hasRet && typeof __ret !== 'undefined') ? JSON.parse(JSON.stringify(__ret)) : null; } catch (e) { __out.ret = null; }",
            "  try { __out.ctx = JSON.parse(JSON.stringify(__ctx)); } catch (e) { __out.ctx = null; }",
            "  try { __out.calls = JSON.parse(JSON.stringify(__state.calls)); } catch (e) { __out.calls = []; }",
            "  return JSON.stringify(__out);",
            "})()",
        ]
    )
    return "\n".join(lines)


def _build_source(script: str, hook: str, payload: Dict[str, Any], env: Dict[str, Any]) -> str:
    prelude = (
        _PRELUDE_BODY.replace("__MAX_CALLS__", str(MAX_CALLS)).replace("__MAX_LOGS__", str(MAX_LOGS))
    )
    parts = [
        "var __MYAPI_STATE__ = {logs: [], calls: []};",
        "var __MYAPI_ENV__ = " + _js_json(env) + ";",
        prelude,
        "\n;\n" + script + "\n;\n",
        _dispatch_source(hook, payload),
    ]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Result helpers
# ---------------------------------------------------------------------------

def _blank_result() -> Dict[str, Any]:
    return {
        "ok": False,
        "missing": False,
        "error": "",
        "error_type": "",
        "ret": None,
        "has_ret": False,
        "ctx": None,
        "logs": [],
        "calls": [],
    }


def _first_line(exc: Any, limit: int = 300) -> str:
    text = str(exc) or exc.__class__.__name__
    line = text.strip().splitlines()[0].strip() if text.strip() else exc.__class__.__name__
    return line[:limit]


def _classify_error(exc: Any) -> tuple:
    """Return (error_type, message) for a sandbox-level exception."""
    text = str(exc) or exc.__class__.__name__
    low = text.lower()
    name = exc.__class__.__name__
    if "interrupted" in low or "timeout" in low or "timed out" in low or "timeout" in name.lower():
        return "timeout", "JS 执行超时"
    if (
        "out of memory" in low
        or "memory limit" in low
        or "allocation failed" in low
        or "oom" in name.lower()
    ):
        return "memory", "JS 超出内存限制"
    if "maximum call stack" in low or "stack overflow" in low or "stackoverflow" in name.lower():
        return "stack", "JS 栈溢出"
    if "syntaxerror" in low or "unexpected token" in low or "unexpected end" in low or "parse" in name.lower():
        return "syntax", "JS 语法错误: " + _first_line(exc)
    return "runtime", "JS 执行异常: " + _first_line(exc)


def _decode_result(raw: Any, base: Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    if not isinstance(raw, str):
        json_attr = getattr(raw, "json", None)
        if callable(json_attr):
            try:
                raw = json_attr()
            except Exception:
                raw = None
    data: Any = None
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except Exception:
            data = None
    elif isinstance(raw, dict):
        data = raw
    if not isinstance(data, dict):
        base["ok"] = False
        base["error_type"] = "runtime"
        base["error"] = "JS 返回结果无效"
        return base
    base["ok"] = bool(data.get("ok"))
    base["missing"] = bool(data.get("missing"))
    base["has_ret"] = bool(data.get("has_ret", False))
    base["ret"] = data.get("ret")
    ctx_out = data.get("ctx")
    base["ctx"] = ctx_out if isinstance(ctx_out, dict) else None
    logs = data.get("logs")
    if isinstance(logs, list):
        base["logs"] = [str(item)[:500] for item in logs[:50]]
    calls = data.get("calls")
    base["calls"] = calls if isinstance(calls, list) else []
    if not base["ok"] and not base["missing"]:
        err = str(data.get("error") or "JS 执行异常")[:500]
        low = err.lower()
        if "maximum call stack" in low or "stack overflow" in low:
            base["error_type"] = "stack"
            base["error"] = "JS 栈溢出: " + err
        elif "out of memory" in low or "memory limit" in low:
            base["error_type"] = "memory"
            base["error"] = "JS 超出内存限制"
        else:
            base["error_type"] = "runtime"
            base["error"] = err
    return base


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------

def _run_quickjs(source: str, timeout_s: float, memory_bytes: int, stack_bytes: int) -> Dict[str, Any]:
    base = _blank_result()
    ctx = None
    try:
        ctx = _quickjs.Context()
        try:
            ctx.set_memory_limit(int(memory_bytes))
        except Exception:
            pass
        try:
            ctx.set_max_stack_size(int(stack_bytes))
        except Exception:
            pass
        ctx.set_time_limit(float(timeout_s))
        raw = ctx.eval(source)
        try:
            ctx.gc()
        except Exception:
            pass
        return _decode_result(raw, base)
    except Exception as exc:
        etype, msg = _classify_error(exc)
        base = _blank_result()
        base["error_type"] = etype
        base["error"] = msg
        return base


def _run_racer_sync(source: str, timeout_ms: int, memory_bytes: int) -> Dict[str, Any]:
    base = _blank_result()
    mr = None
    try:
        mr = _mini_racer_cls()
        try:
            mr.set_hard_memory_limit(int(memory_bytes))
        except Exception:
            pass
        mr.eval("function __myapi_run(__src){ return eval(__src); }")
        raw = mr.call("__myapi_run", source, timeout=int(max(10, timeout_ms)))
        return _decode_result(raw, base)
    except Exception as exc:
        etype, msg = _classify_error(exc)
        base = _blank_result()
        base["error_type"] = etype
        base["error"] = msg
        return base
    finally:
        if mr is not None:
            try:
                mr.close()
            except Exception:
                pass


def _run_racer(source: str, timeout_ms: int, memory_bytes: int) -> Dict[str, Any]:
    """Run the mini-racer fallback, working around its asyncio-based timeout.

    ``py_mini_racer`` implements ``call(timeout=...)`` with ``asyncio.wait_for``
    (it fails immediately when called inside an already running event loop), so
    when we are inside asyncio we execute it in a short-lived worker thread
    where its timeout machinery gets its own loop.  The worker is daemonized and
    joined with the timeout + grace; a stuck worker is reported as a timeout.
    """
    try:
        asyncio.get_running_loop()
        in_loop = True
    except RuntimeError:
        in_loop = False
    except Exception:
        in_loop = False
    if not in_loop:
        return _run_racer_sync(source, timeout_ms, memory_bytes)
    box: Dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["result"] = _run_racer_sync(source, timeout_ms, memory_bytes)
        except BaseException as exc:  # pragma: no cover - defensive
            box["exc"] = exc

    worker = threading.Thread(target=_worker, name="myapi-js-racer", daemon=True)
    worker.start()
    worker.join(timeout=max(1.0, timeout_ms / 1000.0 + 3.0))
    if worker.is_alive():
        out = _blank_result()
        out["error_type"] = "timeout"
        out["error"] = "JS 执行超时"
        return out
    result = box.get("result")
    if isinstance(result, dict):
        return result
    out = _blank_result()
    out["error_type"] = "runtime"
    out["error"] = "JS 执行失败: " + _first_line(box.get("exc") or "unknown")
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def run_hook(
    script: str,
    hook: str,
    *,
    ctx: Optional[Dict[str, Any]] = None,
    env: Optional[Dict[str, Any]] = None,
    channels: Optional[List[Any]] = None,
    resp: Optional[Dict[str, Any]] = None,
    usage: Optional[Dict[str, Any]] = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    memory_limit_mb: int = DEFAULT_MEMORY_LIMIT_MB,
    max_stack_kb: int = DEFAULT_MAX_STACK_KB,
) -> Dict[str, Any]:
    """Execute ``hook`` from ``script`` in a fresh sandbox.

    Never raises.  Returns a dict::

        {"ok": bool, "missing": bool, "error": str, "error_type": str,
         "ret": Any, "has_ret": bool, "ctx": dict|None,
         "logs": [str], "calls": [list]}
    """
    base = _blank_result()
    try:
        if hook not in HOOKS:
            base["error_type"] = "internal"
            base["error"] = "未知 JS 钩子: %s" % hook
            return base
        if not _BACKEND:
            base["error_type"] = "unavailable"
            base["error"] = "JS 沙箱不可用：未安装 quickjs 或 py-mini-racer（%s）" % unavailable_reason()
            return base
        if not isinstance(script, str) or not script.strip():
            base["error_type"] = "syntax"
            base["error"] = "JS 脚本为空"
            return base
        payload = {
            "ctx": ctx if isinstance(ctx, dict) else {},
            "channels": channels if isinstance(channels, list) else [],
            "resp": resp if isinstance(resp, dict) else {},
            "usage": usage if isinstance(usage, dict) else {},
        }
        try:
            source = _build_source(script, hook, payload, env if isinstance(env, dict) else {})
        except Exception as exc:
            base["error_type"] = "internal"
            base["error"] = "构造 JS 执行环境失败: %s" % _first_line(exc)
            return base
        try:
            tmo = max(10, int(timeout_ms))
        except Exception:
            tmo = DEFAULT_TIMEOUT_MS
        try:
            mem_mb = max(1, int(memory_limit_mb))
        except Exception:
            mem_mb = DEFAULT_MEMORY_LIMIT_MB
        try:
            stack_kb = max(16, int(max_stack_kb))
        except Exception:
            stack_kb = DEFAULT_MAX_STACK_KB
        if _BACKEND == "quickjs":
            return _run_quickjs(source, tmo / 1000.0, mem_mb * 1024 * 1024, stack_kb * 1024)
        return _run_racer(source, tmo, mem_mb * 1024 * 1024)
    except Exception as exc:  # last-resort safety net: never propagate
        logger.exception("unexpected JS sandbox failure")
        out = _blank_result()
        out["error_type"] = "internal"
        out["error"] = "JS 沙箱内部错误: %s" % _first_line(exc)
        return out


def validate_script(script: Any) -> None:
    """Validate a JS mod script before it is saved.

    Raises :class:`JSSandboxError` with a user-facing Chinese message.
    When no JS backend is installed only the structural checks run (the rule
    can still be saved; at run time it reports a clear sandbox error).
    """
    if not isinstance(script, str) or not script.strip():
        raise JSSandboxError("JS 规则必须提供非空 script")
    if len(script) > MAX_SCRIPT_CHARS:
        raise JSSandboxError("JS 脚本过长（上限 %d 字符）" % MAX_SCRIPT_CHARS)
    if not _HOOK_RE.search(script):
        raise JSSandboxError(
            "JS 脚本必须定义 onRequest / onRoute / onResponse / onUsage / onSchedule 中至少一个钩子函数"
        )
    if not _BACKEND:
        return
    if _BACKEND == "quickjs":
        c = None
        try:
            c = _quickjs.Context()
            try:
                c.set_memory_limit(16 * 1024 * 1024)
                c.set_time_limit(1.0)
            except Exception:
                pass
            c.eval("new Function(" + _js_json(script) + ")")
        except Exception as exc:
            raise JSSandboxError("JS 语法错误: " + _first_line(exc))
        return
    mr = None
    try:
        mr = _mini_racer_cls()
        try:
            mr.set_hard_memory_limit(32 * 1024 * 1024)
        except Exception:
            pass
        # ``eval`` (unlike ``call(timeout=...)``) does not spin up asyncio, so
        # this works both inside and outside a running event loop; the final
        # expression returns a plain string that py_mini_racer can marshal.
        mr.eval("new Function(" + _js_json(script) + "); 'ok'")
    except Exception as exc:
        raise JSSandboxError("JS 语法错误: " + _first_line(exc))
    finally:
        if mr is not None:
            try:
                mr.close()
            except Exception:
                pass
