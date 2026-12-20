"""Provider abstraction for upstream LLM services.

A provider knows how to turn a public model request into an upstream HTTP
request (URL, authentication headers, model name and small body adjustments).
All methods are synchronous and free of database / FastAPI dependencies, so a
new upstream can be added by subclassing :class:`Provider` and registering an
instance in ``myapi.providers.PROVIDERS``.
"""

from __future__ import annotations

import copy
from abc import ABC
from collections.abc import Mapping
from typing import Any, Dict, Optional

ENDPOINT_ANTHROPIC = "anthropic"
ENDPOINT_OPENAI = "openai"

ANTHROPIC_DEFAULT_VERSION = "2023-06-01"
USER_AGENT = "MyAPI/1.0"

_ANTHROPIC_ALIASES = {
    "anthropic",
    "/anthropic",
    "messages",
    "/messages",
    "anthropic_messages",
    "/v1/messages",
    "v1/messages",
    "claude",
}
_OPENAI_ALIASES = {
    "openai",
    "/openai",
    "openai_chat",
    "openai_chat_completions",
    "chat",
    "chat/completions",
    "/chat/completions",
    "completions",
    "/v1/chat/completions",
    "v1/chat/completions",
}


class ProviderError(ValueError):
    """Raised when a provider/channel is misconfigured or unsupported."""


def normalize_endpoint(endpoint: Any) -> str:
    """Return ``"anthropic"`` or ``"openai"`` for a path / protocol alias."""
    text = str(endpoint or "").strip().lower()
    if text in _ANTHROPIC_ALIASES:
        return ENDPOINT_ANTHROPIC
    if text in _OPENAI_ALIASES:
        return ENDPOINT_OPENAI
    raise ProviderError("未知的转发接口类型: %r" % (endpoint,))


def _join_url(base_url: str, path: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ProviderError("渠道未配置 base_url")
    if not (base.lower().startswith("http://") or base.lower().startswith("https://")):
        raise ProviderError("渠道 base_url 必须以 http:// 或 https:// 开头")
    # Tolerate bases that already end in /v1 (common for OpenAI-compatible
    # gateways) so we never produce ".../v1/v1/...".
    if base.endswith("/v1") and "/v1/" in path:
        base = base[:-3]
    return base + path


def _clean_header_name(name: Any) -> str:
    text = str(name or "").strip()
    if not text or any(ch in text for ch in "\r\n:"):
        return ""
    return text


def _clean_header_value(value: Any) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ").strip()
    return text


def merge_header_sets(base: Mapping[str, str], extra: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """Case-insensitively merge ``extra`` headers over ``base``.

    Invalid header names / CRLF-injected values are ignored rather than raising
    so a bad mod header can never break the upstream request.
    """
    result: Dict[str, str] = {}
    index: Dict[str, str] = {}
    for name, value in (base or {}).items():
        clean = _clean_header_name(name)
        if not clean or value is None:
            continue
        result[clean] = _clean_header_value(value)
        index[clean.lower()] = clean
    if extra:
        try:
            items = list(extra.items())
        except AttributeError:
            items = []
        for name, value in items:
            clean = _clean_header_name(name)
            if not clean or value is None:
                continue
            low = clean.lower()
            if low in index and index[low] != clean:
                result.pop(index[low], None)
            result[clean] = _clean_header_value(value)
            index[low] = clean
    return result


class Provider(ABC):
    """Base provider. Subclasses normally only override class attributes and,
    when needed, :meth:`transform_request` / :meth:`map_model`."""

    key: str = ""
    label: str = ""
    description: str = ""
    default_base_url: str = ""
    supports_anthropic: bool = False
    supports_openai: bool = False
    requires_base_url: bool = False
    auth_style: str = "bearer"  # "bearer" | "x-api-key"
    anthropic_path: str = "/anthropic/v1/messages"
    openai_path: str = "/v1/chat/completions"

    # -- capabilities / URLs -------------------------------------------------

    def supports_endpoint(self, endpoint: Any) -> bool:
        try:
            kind = normalize_endpoint(endpoint)
        except ProviderError:
            return False
        return self.supports_anthropic if kind == ENDPOINT_ANTHROPIC else self.supports_openai

    def resolve_base_url(self, base_url: str = "") -> str:
        """Return the effective base URL (default for built-ins, required for
        generic providers) after validating its scheme."""
        base = (base_url or "").strip() or self.default_base_url
        if not base:
            raise ProviderError("渠道 %s 必须配置 base_url" % (self.label or self.key))
        if not (base.lower().startswith("http://") or base.lower().startswith("https://")):
            raise ProviderError("渠道 base_url 必须以 http:// 或 https:// 开头")
        return base.rstrip("/")

    # Alias with a validation-flavoured name for admin callers.
    def validate_base_url(self, base_url: str = "") -> str:
        return self.resolve_base_url(base_url)

    def anthropic_url(self, base_url: str = "") -> str:
        if not self.supports_anthropic:
            raise ProviderError("%s 不支持 Anthropic 协议" % (self.label or self.key))
        return _join_url(self.resolve_base_url(base_url), self.anthropic_path)

    def openai_url(self, base_url: str = "") -> str:
        if not self.supports_openai:
            raise ProviderError("%s 不支持 OpenAI 协议" % (self.label or self.key))
        return _join_url(self.resolve_base_url(base_url), self.openai_path)

    def url_for(self, endpoint: Any, base_url: str = "") -> str:
        kind = normalize_endpoint(endpoint)
        if kind == ENDPOINT_ANTHROPIC:
            return self.anthropic_url(base_url)
        return self.openai_url(base_url)

    # -- authentication ------------------------------------------------------

    def build_headers(
        self,
        key: str,
        is_anthropic: bool = True,
        endpoint: Optional[Any] = None,
        extra: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, str]:
        """Build upstream request headers.

        ``endpoint`` (path or protocol alias) takes precedence over the
        ``is_anthropic`` boolean for backwards compatibility with the original
        ``build_headers(key, is_anthropic)`` sketch.
        """
        if endpoint is not None:
            is_anthropic = normalize_endpoint(endpoint) == ENDPOINT_ANTHROPIC
        api_key = (key or "").strip()
        if not api_key:
            raise ProviderError("渠道未配置 API Key")
        headers: Dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self.auth_style == "x-api-key":
            headers["x-api-key"] = api_key
        else:
            headers["Authorization"] = "Bearer " + api_key
        if is_anthropic:
            headers["anthropic-version"] = ANTHROPIC_DEFAULT_VERSION
        return merge_header_sets(headers, extra)

    # -- model mapping / body transformation ---------------------------------

    def map_model(self, model: str, mapping: Optional[Mapping[str, Any]] = None) -> str:
        """Map a public model name through ``channel.model_mapping``.

        Subclasses may override for provider-specific naming rules.
        """
        if isinstance(mapping, Mapping):
            mapped = mapping.get(model)
            if isinstance(mapped, str) and mapped.strip():
                return mapped.strip()
        return model

    def transform_request(
        self,
        body: Dict[str, Any],
        *,
        endpoint: Any,
        upstream_model: str,
        channel: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Return a new request body addressed to the mapped upstream model.

        For OpenAI streaming requests ``stream_options.include_usage`` is forced
        to ``true`` so the upstream reports token usage in the final SSE chunk.
        A channel may opt out with ``config.inject_stream_options = false``.
        """
        kind = normalize_endpoint(endpoint)
        new_body: Dict[str, Any] = copy.deepcopy(body) if isinstance(body, dict) else {}
        if upstream_model:
            new_body["model"] = upstream_model
        if kind == ENDPOINT_OPENAI and new_body.get("stream") is True:
            config = {}
            if isinstance(channel, Mapping):
                raw = channel.get("config")
                if isinstance(raw, Mapping):
                    config = raw
                elif isinstance(raw, str) and raw.strip():
                    import json

                    try:
                        parsed = json.loads(raw)
                    except (ValueError, TypeError):
                        parsed = {}
                    if isinstance(parsed, dict):
                        config = parsed
            if config.get("inject_stream_options", True) is not False:
                existing = new_body.get("stream_options")
                options: Dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
                options["include_usage"] = True
                new_body["stream_options"] = options
        return new_body

    def transform_response(
        self,
        payload: Any,
        *,
        endpoint: Any = None,
        channel: Optional[Mapping[str, Any]] = None,
    ) -> Any:
        """Optional response hook; identity by default."""
        return payload

    # -- usage ----------------------------------------------------------------

    def extract_usage(self, payload: Any, protocol: Optional[Any] = None) -> Dict[str, int]:
        """Extract normalized usage from a non-streaming response body."""
        from ..usage import normalize_usage  # local import: avoids import cycle

        if protocol is None:
            if isinstance(payload, dict):
                usage = payload.get("usage")
                if isinstance(usage, dict) and (
                    "input_tokens" in usage or "cache_read_input_tokens" in usage
                ):
                    protocol = ENDPOINT_ANTHROPIC
                else:
                    protocol = ENDPOINT_OPENAI
            else:
                protocol = ENDPOINT_OPENAI
        return normalize_usage(protocol, payload)

    # -- catalogue ------------------------------------------------------------

    def catalog_entry(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "description": self.description,
            "default_base_url": self.default_base_url,
            "supports_anthropic": bool(self.supports_anthropic),
            "supports_openai": bool(self.supports_openai),
        }


__all__ = [
    "ENDPOINT_ANTHROPIC",
    "ENDPOINT_OPENAI",
    "ANTHROPIC_DEFAULT_VERSION",
    "ProviderError",
    "Provider",
    "normalize_endpoint",
    "merge_header_sets",
]
