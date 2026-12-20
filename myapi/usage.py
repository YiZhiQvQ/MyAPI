"""Token usage normalization, SSE incremental parsing and atomic usage recording.

Canonical usage dictionary (see docs/ARCHITECTURE.md §2):

    {"prompt_tokens": int, "completion_tokens": int,
     "cache_read_tokens": int, "cache_creation_tokens": int}

``prompt_tokens`` is the *non-cached* input:

* Anthropic: ``input_tokens + cache_creation_input_tokens`` (cache writes are
  folded into prompt tokens; cache reads are reported separately).
* OpenAI: ``prompt_tokens - cached_tokens`` (cached reads are split out and
  billed separately via ``cache_read_tokens``).
"""

from __future__ import annotations

import codecs
import json
import logging
import math
from collections.abc import Mapping
from typing import Any, AsyncIterator, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from .timeutil import next_period_start_ts, now_ts, period_start_ts

logger = logging.getLogger("myapi.usage")

USAGE_KEYS = ("prompt_tokens", "completion_tokens", "cache_read_tokens", "cache_creation_tokens")

_ANTHROPIC_PROTOCOLS = {
    "anthropic",
    "/anthropic",
    "messages",
    "/messages",
    "anthropic_messages",
    "/v1/messages",
    "v1/messages",
    "claude",
}
_OPENAI_PROTOCOLS = {
    "openai",
    "/openai",
    "openai_chat",
    "openai_chat_completions",
    "chat",
    "chat/completions",
    "/chat/completions",
    "/v1/chat/completions",
    "v1/chat/completions",
}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _to_int(value: Any) -> int:
    """Best-effort non-negative int coercion (never raises)."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        number = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return number if number > 0 else 0


def _first_present(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def normalize_protocol(protocol: Any) -> str:
    """Return ``"anthropic"`` or ``"openai"`` for a protocol / path alias."""
    text = str(protocol or "").strip().lower()
    if text in _ANTHROPIC_PROTOCOLS:
        return "anthropic"
    if text in _OPENAI_PROTOCOLS:
        return "openai"
    if "anthropic" in text or "message" in text:
        return "anthropic"
    return "openai"


def empty_usage() -> Dict[str, int]:
    return {key: 0 for key in USAGE_KEYS}


def coerce_usage(usage: Any) -> Dict[str, int]:
    """Return a clean canonical usage dict from arbitrary input."""
    out = empty_usage()
    if isinstance(usage, Mapping):
        for key in USAGE_KEYS:
            out[key] = _to_int(usage.get(key))
    return out


def usage_has_tokens(usage: Any) -> bool:
    """True when any billable/recorded token count is non-zero."""
    data = coerce_usage(usage)
    return any(data[key] > 0 for key in USAGE_KEYS)


def usage_total(usage: Any) -> int:
    """Displayed token total: prompt + completion + cache reads."""
    data = coerce_usage(usage)
    return data["prompt_tokens"] + data["completion_tokens"] + data["cache_read_tokens"]


# ---------------------------------------------------------------------------
# Usage normalization
# ---------------------------------------------------------------------------

def _usage_block(payload: Any) -> Mapping[str, Any]:
    """Locate the usage mapping inside a protocol payload."""
    if not isinstance(payload, Mapping):
        return {}
    usage = payload.get("usage")
    if isinstance(usage, Mapping):
        return usage
    message = payload.get("message")
    if isinstance(message, Mapping):
        nested = message.get("usage")
        if isinstance(nested, Mapping):
            return nested
    return payload


def normalize_usage(protocol: Any, payload: Any) -> Dict[str, int]:
    """Normalize Anthropic or OpenAI usage into the canonical dict.

    Accepts a full response body, an SSE event payload (``message_start`` etc.)
    or a bare usage mapping.  Never raises: missing / malformed values become 0.
    """
    kind = normalize_protocol(protocol)
    block = _usage_block(payload)
    if not isinstance(block, Mapping) or not block:
        return empty_usage()

    if kind == "anthropic":
        raw_keys = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
        if not any(key in block for key in raw_keys):
            # Tolerate an already-normalized canonical mapping (idempotent).
            if "prompt_tokens" in block or "cache_read_tokens" in block or "cache_creation_tokens" in block:
                return coerce_usage(block)
            return empty_usage()
        input_tokens = _to_int(_first_present(block, ("input_tokens",)))
        output_tokens = _to_int(_first_present(block, ("output_tokens",)))
        cache_read = _to_int(
            _first_present(block, ("cache_read_input_tokens", "cache_read_tokens"))
        )
        cache_creation = _to_int(
            _first_present(block, ("cache_creation_input_tokens", "cache_creation_tokens"))
        )
        return {
            "prompt_tokens": input_tokens + cache_creation,
            "completion_tokens": output_tokens,
            "cache_read_tokens": cache_read,
            "cache_creation_tokens": cache_creation,
        }

    # OpenAI Chat Completions (also tolerates DeepSeek prompt_cache_hit_tokens).
    # Already-canonical mapping (idempotent call with our own output keys): do
    # not subtract cache_read_tokens again.
    if (
        "prompt_tokens" in block
        and "cache_read_tokens" in block
        and "cache_creation_tokens" in block
        and "prompt_tokens_details" not in block
        and "cached_tokens" not in block
        and "prompt_cache_hit_tokens" not in block
    ):
        return coerce_usage(block)
    prompt_total = _to_int(_first_present(block, ("prompt_tokens", "input_tokens")))
    completion = _to_int(_first_present(block, ("completion_tokens", "output_tokens")))
    cached = 0
    prompt_details = block.get("prompt_tokens_details")
    if isinstance(prompt_details, Mapping):
        cached = _to_int(
            _first_present(prompt_details, ("cached_tokens", "cache_read_tokens", "cache_read_input_tokens"))
        )
    if not cached:
        input_details = block.get("input_tokens_details")
        if isinstance(input_details, Mapping):
            cached = _to_int(input_details.get("cached_tokens"))
    if not cached:
        cached = _to_int(
            _first_present(
                block,
                ("cached_tokens", "cache_read_input_tokens", "cache_read_tokens", "prompt_cache_hit_tokens"),
            )
        )
    cache_creation = _to_int(
        _first_present(block, ("cache_creation_input_tokens", "cache_creation_tokens"))
    )
    # Hostile/buggy upstream: cached reads cannot exceed the reported total prompt.
    # Clamp so cache_read_tokens <= prompt_total and prompt + cache_read == prompt_total.
    if cached > prompt_total:
        cached = prompt_total
    prompt_tokens = prompt_total - cached
    if prompt_tokens < 0:
        prompt_tokens = 0
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion,
        "cache_read_tokens": cached,
        "cache_creation_tokens": cache_creation,
    }


# ---------------------------------------------------------------------------
# Incremental SSE framing
# ---------------------------------------------------------------------------

class SSEBuffer:
    """Incremental Server-Sent-Events framer.

    Feed raw bytes/text chunks as they arrive; the returned list contains
    complete ``(event_name_or_None, data_text)`` tuples.  Handles arbitrary
    chunk boundaries, CR/LF/CRLF line endings, multi-line ``data:`` fields,
    comments and the UTF-8 split-across-chunks case.  Call :meth:`flush` at EOF.
    """

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._buffer = ""
        self._event_name = ""
        self._data_lines: List[str] = []

    def feed(self, chunk: Union[bytes, bytearray, memoryview, str, None]) -> List[Tuple[Optional[str], str]]:
        if isinstance(chunk, (bytes, bytearray, memoryview)):
            text = self._decoder.decode(bytes(chunk))
        elif chunk is None:
            text = ""
        else:
            text = str(chunk)
        return self._consume(text)

    def flush(self) -> List[Tuple[Optional[str], str]]:
        events: List[Tuple[Optional[str], str]] = []
        try:
            tail = self._decoder.decode(b"", final=True)
        except Exception:
            tail = ""
        if tail:
            events.extend(self._consume(tail))
        remaining = self._buffer
        self._buffer = ""
        if remaining:
            remaining = remaining.replace("\r\n", "\n").replace("\r", "\n")
            for line in remaining.split("\n"):
                self._handle_line(line, events)
        self._dispatch(events)
        return events

    # -- internals -----------------------------------------------------------

    def _consume(self, text: str) -> List[Tuple[Optional[str], str]]:
        events: List[Tuple[Optional[str], str]] = []
        if not text:
            return events
        data = self._buffer + text
        # Hold a trailing CR: the following chunk may start with LF (CRLF split).
        hold_cr = data.endswith("\r")
        if hold_cr:
            data = data[:-1]
        data = data.replace("\r\n", "\n").replace("\r", "\n")
        lines = data.split("\n")
        remainder = lines.pop()
        self._buffer = remainder + ("\r" if hold_cr else "")
        for line in lines:
            self._handle_line(line, events)
        return events

    def _handle_line(self, line: str, events: List[Tuple[Optional[str], str]]) -> None:
        if line == "":
            self._dispatch(events)
            return
        if line.startswith(":"):
            return  # comment / keep-alive
        if ":" in line:
            field, value = line.split(":", 1)
            if value.startswith(" "):
                value = value[1:]
        else:
            field, value = line, ""
        if field == "event":
            self._event_name = value
        elif field == "data":
            self._data_lines.append(value)
        # "id" and "retry" fields are irrelevant for relayed streams.

    def _dispatch(self, events: List[Tuple[Optional[str], str]]) -> None:
        has_data = bool(self._data_lines)
        had_name = bool(self._event_name)
        name = self._event_name or None
        data = "\n".join(self._data_lines)
        self._event_name = ""
        self._data_lines = []
        if has_data or had_name:
            events.append((name, data))


def parse_sse(chunk: Union[bytes, str]) -> List[Tuple[Optional[str], str]]:
    """Parse a complete SSE payload (all at once)."""
    buf = SSEBuffer()
    events = buf.feed(chunk)
    events.extend(buf.flush())
    return events


async def iter_sse_events(chunks: AsyncIterator[Union[bytes, str]]) -> AsyncIterator[Tuple[Optional[str], str]]:
    """Async helper: yield SSE events from an async iterator of raw chunks."""
    buf = SSEBuffer()
    async for chunk in chunks:
        for event in buf.feed(chunk):
            yield event
    for event in buf.flush():
        yield event


# ---------------------------------------------------------------------------
# Accumulator used while streaming
# ---------------------------------------------------------------------------

class UsageAccumulator:
    """Accumulate normalized usage from SSE events.

    * Anthropic: ``message_start`` carries the initial usage snapshot and
      ``message_delta`` carries the cumulative final usage.  Both DeepSeek and
      MiniMax document "use the final ``message_delta.usage``; do not add
      ``message_start``".  A ``message_delta`` that carries input/cache fields
      (or a full message payload) is therefore treated as a **new cumulative
      snapshot that replaces the previous one**; a ``message_delta`` carrying
      only ``output_tokens`` (standard Anthropic SDK streams) updates only the
      completion count and keeps the start snapshot's input/cache fields.
      A per-field ``max()`` is wrong: e.g. MiniMax can send
      ``message_start.usage = {input_tokens: 0, cache_read_input_tokens: 1365}``
      and ``message_delta.usage = {input_tokens: 1251, cache_read_input_tokens:
      114, output_tokens: 264}`` (total input 1251 + 114 = 1365); max() would
      report prompt=1251 and cache_read=1365, double counting 1251 tokens.
    * OpenAI: the last chunk that carries a ``usage`` object wins (normally the
      final chunk enabled by ``stream_options.include_usage``).
    """

    _ANTHROPIC_FIELDS = (
        ("input_tokens", ("input_tokens",)),
        ("output_tokens", ("output_tokens",)),
        ("cache_read_input_tokens", ("cache_read_input_tokens", "cache_read_tokens")),
        ("cache_creation_input_tokens", ("cache_creation_input_tokens", "cache_creation_tokens")),
    )
    _ANTHROPIC_SNAPSHOT_KEYS = (
        "input_tokens",
        "cache_read_input_tokens",
        "cache_read_tokens",
        "cache_creation_input_tokens",
        "cache_creation_tokens",
    )

    def __init__(self, protocol: Any = "anthropic") -> None:
        self.protocol = normalize_protocol(protocol)
        self._anthropic = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
        self._openai_block: Optional[Dict[str, Any]] = None
        self._saw_usage = False
        self.saw_error = False
        self.error: Optional[Dict[str, str]] = None

    @property
    def saw_usage(self) -> bool:
        return self._saw_usage

    def feed(self, event_name: Optional[str], data: Any) -> Dict[str, int]:
        payload = data
        if isinstance(payload, (bytes, bytearray, memoryview)):
            payload = bytes(payload).decode("utf-8", "replace")
        if isinstance(payload, str):
            text = payload.strip()
            if not text or text == "[DONE]":
                return self.snapshot()
            try:
                payload = json.loads(text)
            except (ValueError, TypeError):
                return self.snapshot()
        if not isinstance(payload, Mapping):
            return self.snapshot()

        name = str(event_name or "").strip()
        dtype = payload.get("type") if isinstance(payload.get("type"), str) else ""
        err_obj = payload.get("error")
        base_resp = payload.get("base_resp")
        base_resp_code = 0
        if isinstance(base_resp, Mapping):
            try:
                base_resp_code = int(base_resp.get("status_code") or 0)
            except (TypeError, ValueError, OverflowError):
                base_resp_code = 0
        if name == "error" or dtype == "error" or isinstance(err_obj, Mapping) or base_resp_code != 0:
            self.saw_error = True
            if isinstance(err_obj, Mapping):
                self.error = {
                    "type": str(err_obj.get("type") or err_obj.get("code") or "upstream_error"),
                    "message": str(err_obj.get("message") or ""),
                }
            else:
                self.error = {
                    "type": "upstream_error",
                    "message": str(payload.get("message") or err_obj or ""),
                }
            if base_resp_code != 0 and isinstance(base_resp, Mapping):
                self.error = {
                    "type": "base_resp_%d" % base_resp_code,
                    "message": str(base_resp.get("status_msg") or "") or (self.error or {}).get("message", ""),
                }

        if self.protocol == "anthropic":
            block: Optional[Mapping[str, Any]] = None
            from_message_start = False
            usage = payload.get("usage")
            message = payload.get("message")
            if isinstance(usage, Mapping):
                block = usage
            elif isinstance(message, Mapping) and isinstance(message.get("usage"), Mapping):
                block = message["usage"]
                from_message_start = True
            elif any(
                key in payload
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_input_tokens",
                    "cache_read_tokens",
                    "cache_creation_input_tokens",
                    "cache_creation_tokens",
                )
            ):
                block = payload
            if block is not None:
                self._saw_usage = True
                is_start = from_message_start or name == "message_start" or dtype == "message_start"
                is_delta = name == "message_delta" or dtype == "message_delta"
                has_input_snapshot = any(key in block for key in self._ANTHROPIC_SNAPSHOT_KEYS)
                is_full_message = bool(
                    not is_start
                    and not is_delta
                    and (dtype == "message" or "content" in payload)
                )
                if is_start:
                    # Initial snapshot; a later cumulative message_delta replaces it.
                    for target, keys in self._ANTHROPIC_FIELDS:
                        value = _first_present(block, keys)
                        self._anthropic[target] = _to_int(value) if value is not None else 0
                elif has_input_snapshot or is_full_message:
                    # Cumulative final snapshot (message_delta with input/cache fields
                    # or a full message object): replace the previous snapshot.
                    # Missing input/cache fields mean 0; a missing output_tokens keeps
                    # the previously known completion count.
                    prev_output = self._anthropic["output_tokens"]
                    new_values: Dict[str, int] = {}
                    for target, keys in self._ANTHROPIC_FIELDS:
                        value = _first_present(block, keys)
                        if target == "output_tokens" and value is None:
                            new_values[target] = prev_output
                        else:
                            new_values[target] = _to_int(value) if value is not None else 0
                    self._anthropic = new_values
                else:
                    # Standard Anthropic output-only delta: cumulative final output.
                    value = _first_present(block, ("output_tokens",))
                    if value is not None:
                        self._anthropic["output_tokens"] = _to_int(value)
        else:
            block = None
            usage = payload.get("usage")
            if isinstance(usage, Mapping):
                block = usage
            elif "prompt_tokens" in payload or "completion_tokens" in payload:
                block = payload
            if block is not None and ("prompt_tokens" in block or "completion_tokens" in block):
                self._saw_usage = True
                self._openai_block = dict(block)
        return self.snapshot()

    def snapshot(self) -> Dict[str, int]:
        if self.protocol == "anthropic":
            raw = self._anthropic
            return {
                "prompt_tokens": raw["input_tokens"] + raw["cache_creation_input_tokens"],
                "completion_tokens": raw["output_tokens"],
                "cache_read_tokens": raw["cache_read_input_tokens"],
                "cache_creation_tokens": raw["cache_creation_input_tokens"],
            }
        if self._openai_block is not None:
            return normalize_usage("openai", {"usage": self._openai_block})
        return empty_usage()

    # Friendly aliases for callers that prefer explicit names.
    def finalize(self) -> Dict[str, int]:
        return self.snapshot()

    def result(self) -> Dict[str, int]:
        return self.snapshot()

    @property
    def usage(self) -> Dict[str, int]:
        return self.snapshot()


# ---------------------------------------------------------------------------
# Atomic usage recording
# ---------------------------------------------------------------------------

def _text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    text = str(value)
    if len(text) > limit:
        return text[:limit]
    return text


def _json_text(other: Any) -> str:
    if other is None:
        return "{}"
    if isinstance(other, str):
        text = other.strip()
        if not text:
            return "{}"
        try:
            json.loads(text)
            return text
        except (ValueError, TypeError):
            return json.dumps({"message": _text(other, 2000)}, ensure_ascii=False, separators=(",", ":"))
    if not isinstance(other, (Mapping, list, tuple)):
        return "{}"
    try:
        return json.dumps(other, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return "{}"


def _status_flag(value: Any) -> int:
    """Normalize a status-ish value: "0"/"false"/False/None are failures."""
    if isinstance(value, bool):
        return 1 if value else 0
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return 1 if value else 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("", "0", "false", "no", "off", "failed", "failure", "error"):
            return 0
        return 1
    return 1 if value else 0


def _conn_timezone_offset(conn: Any) -> int:
    try:
        row = conn.execute("SELECT value FROM options WHERE key='timezone_offset'").fetchone()
        if row is None or row[0] is None:
            return 8
        value = int(str(row[0]).strip())
    except Exception:
        return 8
    if value < -12 or value > 14:
        return 8
    return value


def record_usage(
    db: Any,
    *,
    user_id: int,
    token_id: Optional[int] = None,
    channel_id: Optional[int] = None,
    model_name: str = "",
    upstream_model: str = "",
    usage: Optional[Mapping[str, Any]] = None,
    quota: int = 0,
    tier: str = "",
    use_time: float = 0.0,
    first_token_ms: Optional[int] = None,
    status: Any = 1,
    error_code: str = "",
    error_message: str = "",
    endpoint: str = "",
    stream: Any = False,
    request_id: str = "",
    other: Any = None,
    created_at: Optional[int] = None,
) -> int:
    """Atomically write one log row and apply all quota counters.

    In a single ``BEGIN IMMEDIATE`` transaction this:

    1. inserts the ``logs`` row (failed requests are logged too);
    2. adds ``quota`` to the user's currently active subscription
       ``amount_used`` -- deliberately **without capping**, so overspend is
       still recorded truthfully; a subscription whose local reset period has
       rolled over is reset first so the charge lands in the current period;
    3. adds ``quota`` to ``users.used_quota``;
    4. adds ``quota`` to ``tokens.used_quota`` and sets ``tokens.accessed_at``;
    5. sets ``channels.last_used_at``.

    Returns the new log id.
    """
    now = int(created_at) if created_at is not None else now_ts()
    norm = coerce_usage(usage)
    try:
        quota_int = int(round(float(quota or 0)))
    except (TypeError, ValueError, OverflowError):
        quota_int = 0
    if quota_int < 0:
        quota_int = 0
    try:
        use_time_f = float(use_time or 0.0)
    except (TypeError, ValueError):
        use_time_f = 0.0
    if not math.isfinite(use_time_f) or use_time_f < 0:
        use_time_f = 0.0
    first_ms: Optional[int]
    if first_token_ms is None:
        first_ms = None
    else:
        try:
            first_ms = max(0, int(first_token_ms))
        except (TypeError, ValueError, OverflowError):
            first_ms = None
    status_i = _status_flag(status)
    uid = int(user_id)
    tid = int(token_id) if token_id is not None else None
    cid = int(channel_id) if channel_id is not None else None
    other_text = _json_text(other)

    sql = (
        "INSERT INTO logs(user_id, token_id, channel_id, model_name, upstream_model, "
        "prompt_tokens, completion_tokens, cache_read_tokens, cache_creation_tokens, "
        "quota, use_time, first_token_ms, status, error_code, error_message, "
        "endpoint, stream, tier, request_id, other, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    params = (
        uid,
        tid,
        cid,
        _text(model_name, 200),
        _text(upstream_model, 200),
        norm["prompt_tokens"],
        norm["completion_tokens"],
        norm["cache_read_tokens"],
        norm["cache_creation_tokens"],
        quota_int,
        use_time_f,
        first_ms,
        status_i,
        _text(error_code, 100),
        _text(error_message, 2000),
        _text(endpoint, 100),
        1 if stream else 0,
        _text(tier, 64),
        _text(request_id, 128),
        other_text,
        now,
    )

    with db.transaction() as conn:
        cur = conn.execute(sql, params)
        log_id = int(cur.lastrowid or 0)

        # Active subscription: latest status=1 row covering `now`.
        sub = conn.execute(
            "SELECT id, amount_total, amount_used, quota_reset_period, last_reset_at "
            "FROM user_subscriptions WHERE user_id=? AND status=1 "
            "AND start_time<=? AND (end_time=0 OR end_time>?) "
            "ORDER BY id DESC LIMIT 1",
            (uid, now, now),
        ).fetchone()
        if sub is not None:
            sub_id = int(sub["id"])
            period = str(sub["quota_reset_period"] or "day").lower()
            try:
                last_reset = int(sub["last_reset_at"] or 0)
            except (TypeError, ValueError):
                last_reset = 0
            if period not in ("never", ""):
                tz_offset = _conn_timezone_offset(conn)
                period_start = period_start_ts(now, period, tz_offset)
                if last_reset < period_start:
                    next_reset = next_period_start_ts(now, period, tz_offset)
                    conn.execute(
                        "UPDATE user_subscriptions SET amount_used=0, last_reset_at=?, "
                        "next_reset_at=?, updated_at=? WHERE id=?",
                        # last_reset_at must be the period start (not `now`), so the
                        # effective "spend since reset" window matches the whole local
                        # period and does not undercount earlier same-period logs.
                        (period_start, next_reset, now, sub_id),
                    )
            # Overspend is allowed and recorded as-is (no MIN(amount_total, ...)).
            conn.execute(
                "UPDATE user_subscriptions SET amount_used = amount_used + ?, updated_at=? WHERE id=?",
                (quota_int, now, sub_id),
            )

        conn.execute(
            "UPDATE users SET used_quota = used_quota + ? WHERE id=?",
            (quota_int, uid),
        )
        if tid is not None:
            conn.execute(
                "UPDATE tokens SET used_quota = used_quota + ?, accessed_at=? WHERE id=?",
                (quota_int, now, tid),
            )
        if cid is not None:
            conn.execute(
                "UPDATE channels SET last_used_at=? WHERE id=?",
                (now, cid),
            )
    return log_id


__all__ = [
    "USAGE_KEYS",
    "empty_usage",
    "coerce_usage",
    "usage_has_tokens",
    "usage_total",
    "normalize_protocol",
    "normalize_usage",
    "SSEBuffer",
    "parse_sse",
    "iter_sse_events",
    "UsageAccumulator",
    "record_usage",
]
