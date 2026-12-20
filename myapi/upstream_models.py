"""Fetch the live model list from an upstream provider (admin UI helper).

The model-management and channel dialogs use this to populate the "上游模型"
choices instead of relying on a hard-coded provider catalogue.  Only model
names/display names are returned; credentials never leave the server.

Provider model-list endpoints (tried in order, 404/405 fall through):

* DeepSeek      ``GET {base}/models``      (OpenAI-compatible ``data[].id``)
* MiniMax       ``GET {base}/v1/models`` then ``{base}/models``
* generic-openai ``GET {base}/v1/models`` then ``{base}/models`` (base may end in /v1)
* generic-anthropic ``GET {base}/v1/models`` (Anthropic ``data[].id/display_name``)

Failures raise :class:`UpstreamModelsError` with an operator-readable Chinese
message; secrets are never interpolated into messages.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .providers import get_provider
from .providers.base import ProviderError

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 300
FETCH_TIMEOUT_SECONDS = 10.0
MAX_MODELS = 500
MAX_BODY_BYTES = 2 * 1024 * 1024

_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_cache_lock = threading.Lock()
_last_error: Dict[str, Tuple[float, str, str, int]] = {}


class UpstreamModelsError(Exception):
    """Raised when the upstream model list cannot be fetched/parsed."""

    def __init__(self, message: str, code: str = "upstream_models_failed", status: int = 502):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = int(status)


def _join_url(base: str, path: str) -> str:
    """Join a base URL and an absolute-ish model path without duplicating /v1."""
    b = (base or "").strip().rstrip("/")
    if b.endswith("/v1") and path.startswith("/v1/"):
        return b + path[3:]
    return b + path


def candidate_model_urls(provider_key: str, base_url: str) -> List[str]:
    """Return the model-list URLs to try for a provider, in order."""
    provider = get_provider(str(provider_key or "").strip())
    resolved = provider.resolve_base_url(base_url or "")
    key = provider.key
    if key == "deepseek":
        paths = ["/models", "/v1/models"]
    elif key == "minimax":
        paths = ["/v1/models", "/models"]
    elif key == "generic-openai":
        paths = ["/v1/models", "/models"]
    elif key == "generic-anthropic":
        paths = ["/v1/models"]
    else:  # future providers: first supported protocol wins
        paths = ["/v1/models", "/models"] if provider.supports_openai else ["/v1/models"]
    out: List[str] = []
    for path in paths:
        url = _join_url(resolved, path)
        if url not in out:
            out.append(url)
    return out


def _entry_to_model(item: Any) -> Optional[Dict[str, str]]:
    if isinstance(item, str):
        name = item.strip()
        return {"id": name, "display_name": name} if name else None
    if not isinstance(item, dict):
        return None
    raw_id = item.get("id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raw_id = item.get("model") or item.get("name") or item.get("model_name")
    if not isinstance(raw_id, str) or not raw_id.strip():
        return None
    model_id = raw_id.strip()
    display = item.get("display_name") or item.get("displayName") or item.get("name")
    display_name = display.strip() if isinstance(display, str) and display.strip() else model_id
    owned_by = item.get("owned_by") or item.get("ownedBy") or ""
    return {
        "id": model_id,
        "display_name": display_name,
        "owned_by": owned_by.strip() if isinstance(owned_by, str) else "",
    }


def parse_models_payload(payload: Any) -> Optional[List[Dict[str, str]]]:
    """Extract models from common OpenAI/Anthropic-ish list payloads.

    Returns ``None`` when the payload shape is not recognised (so the caller can
    try another URL / report a clear error), or a de-duplicated list otherwise.
    """
    entries: Any = None
    if isinstance(payload, list):
        entries = payload
    elif isinstance(payload, dict):
        for key in ("data", "models", "items", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                entries = value
                break
    if entries is None:
        return None
    out: List[Dict[str, str]] = []
    seen = set()
    for item in entries:
        model = _entry_to_model(item)
        if model is None or model["id"] in seen:
            continue
        seen.add(model["id"])
        out.append(model)
        if len(out) >= MAX_MODELS:
            break
    return out


def _status_message(status: int) -> Tuple[str, bool]:
    """Return (message, stop_trying_other_urls)."""
    if status == 401:
        return "上游鉴权失败（401）：请检查 API Key 是否正确、是否有权限读取模型列表", True
    if status == 403:
        return "上游拒绝访问（403）：当前 Key 无权读取模型列表，可手动输入上游模型名", True
    if status == 429:
        return "上游限流（429）：请稍后重试，或手动输入上游模型名", True
    if status in (404, 405):
        return "该路径不存在（%d）" % status, False
    if 500 <= status <= 599:
        return "上游服务异常（%d）：请稍后重试" % status, True
    return "上游返回错误（%d），可手动输入上游模型名" % status, True


def _short_host(url: str) -> str:
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        return parts.netloc + parts.path
    except Exception:
        return url


async def fetch_upstream_models(
    provider_key: str,
    base_url: str,
    api_key: str,
    *,
    http_client: Optional[httpx.AsyncClient] = None,
    timeout: float = FETCH_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Fetch the model list from upstream; raise UpstreamModelsError on failure."""
    try:
        provider = get_provider(str(provider_key or "").strip())
        urls = candidate_model_urls(provider_key, base_url)
    except ProviderError as exc:
        raise UpstreamModelsError("无法获取上游模型列表：%s" % str(exc), "invalid_provider", 400)

    api_key = (api_key or "").strip()
    if not api_key:
        raise UpstreamModelsError("请先填写 API Key 再获取上游模型", "missing_api_key", 400)

    endpoint = "anthropic" if provider.auth_style == "x-api-key" else "openai"
    try:
        headers = provider.build_headers(api_key, endpoint=endpoint)
    except ProviderError as exc:
        raise UpstreamModelsError("无法获取上游模型列表：%s" % str(exc), "invalid_provider", 400)
    headers = dict(headers)
    headers["Accept"] = "application/json"
    headers.pop("Content-Type", None)

    own_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False)
    failures: List[str] = []
    try:
        for url in urls:
            try:
                resp = await client.get(url, headers=headers, timeout=timeout)
            except httpx.TimeoutException:
                raise UpstreamModelsError(
                    "无法获取上游模型列表：请求上游超时（%ss），请检查网络/代理后重试，或手动输入" % timeout,
                    "upstream_models_timeout",
                )
            except httpx.HTTPError as exc:
                name = type(exc).__name__
                raise UpstreamModelsError(
                    "无法获取上游模型列表：无法连接上游（%s），请检查 Base URL、网络或代理设置；也可手动输入上游模型名" % name,
                    "upstream_models_unreachable",
                )
            if resp.status_code == 200:
                raw = resp.content or b""
                if len(raw) > MAX_BODY_BYTES:
                    failures.append("%s 响应过大" % _short_host(url))
                    continue
                try:
                    payload = resp.json()
                except ValueError:
                    failures.append("%s 返回了非 JSON 内容" % _short_host(url))
                    continue
                items = parse_models_payload(payload)
                if items is None:
                    failures.append("%s 返回格式无法识别" % _short_host(url))
                    continue
                return {
                    "items": items,
                    "count": len(items),
                    "endpoint": url,
                    "provider": provider.key,
                }
            message, stop = _status_message(resp.status_code)
            if stop:
                raise UpstreamModelsError("无法获取上游模型列表：" + message, "upstream_models_failed")
            failures.append("%s 返回 %d" % (_short_host(url), resp.status_code))
        detail = "；".join(failures) if failures else "上游未提供模型列表接口"
        raise UpstreamModelsError(
            "无法获取上游模型列表：%s。该上游可能未提供模型列表接口，请直接手动输入上游模型名" % detail,
            "upstream_models_unsupported",
        )
    finally:
        if own_client:
            await client.aclose()


def _cache_key(provider_key: str, base_url: str, api_key: str) -> str:
    secret_hash = hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:16]
    return "%s|%s|%s" % (provider_key, (base_url or "").strip().rstrip("/"), secret_hash)


def clear_model_cache() -> None:
    """Clear the in-memory model-list cache (tests / admin diagnostics)."""
    with _cache_lock:
        _cache.clear()
        _last_error.clear()


async def get_upstream_models(
    provider_key: str,
    base_url: str,
    api_key: str,
    *,
    http_client: Optional[httpx.AsyncClient] = None,
    refresh: bool = False,
    timeout: float = FETCH_TIMEOUT_SECONDS,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Cached wrapper around :func:`fetch_upstream_models`.

    Successes are cached for ``CACHE_TTL_SECONDS`` keyed by provider/base/key
    (so editing the channel invalidates automatically).  Failures are not
    cached, but a short cooldown avoids hammering an upstream that just failed
    for the same configuration.
    """
    resolved_base = ""
    try:
        resolved_base = get_provider(str(provider_key or "").strip()).resolve_base_url(base_url or "")
    except ProviderError:
        resolved_base = (base_url or "").strip()
    key = _cache_key(str(provider_key or "").strip(), resolved_base, api_key or "")
    stamp = float(now) if now is not None else time.time()
    with _cache_lock:
        cached = _cache.get(key)
        if not refresh and cached and stamp - cached[0] < CACHE_TTL_SECONDS:
            data = dict(cached[1])
            data["cached"] = True
            data["fetched_at"] = int(cached[0])
            return data
        recent_err = _last_error.get(key)
        if not refresh and recent_err and stamp - recent_err[0] < 5:
            raise UpstreamModelsError(recent_err[1], recent_err[2], recent_err[3])
    try:
        result = await fetch_upstream_models(
            provider_key, base_url, api_key, http_client=http_client, timeout=timeout
        )
    except UpstreamModelsError as exc:
        with _cache_lock:
            _last_error[key] = (stamp, exc.message, exc.code, exc.status)
        raise
    result = dict(result)
    result["cached"] = False
    result["fetched_at"] = int(stamp)
    with _cache_lock:
        _cache[key] = (stamp, dict(result))
        _last_error.pop(key, None)
    return result
