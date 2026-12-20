"""Provider registry.

Add a new upstream subscription by subclassing
``myapi.providers.base.Provider`` and registering an instance below.  Simple
OpenAI- or Anthropic-compatible services can use the generic providers instead
of writing code.
"""

from __future__ import annotations

from typing import Dict, List

from .base import (
    ENDPOINT_ANTHROPIC,
    ENDPOINT_OPENAI,
    Provider,
    ProviderError,
    normalize_endpoint,
)
from .deepseek import DeepSeekProvider
from .generic import GenericAnthropicProvider, GenericOpenAIProvider
from .minimax import MiniMaxProvider

# Insertion order is the display order in the admin provider dropdown.
PROVIDERS: Dict[str, Provider] = {
    "deepseek": DeepSeekProvider(),
    "minimax": MiniMaxProvider(),
    "generic-openai": GenericOpenAIProvider(),
    "generic-anthropic": GenericAnthropicProvider(),
}


def register_provider(provider: Provider) -> Provider:
    """Register (or replace) a provider instance and return it."""
    if not isinstance(provider, Provider):
        raise ProviderError("provider 必须是 Provider 实例")
    if not getattr(provider, "key", ""):
        raise ProviderError("provider 缺少 key")
    PROVIDERS[str(provider.key)] = provider
    return provider


def get_provider(key: str) -> Provider:
    """Return the provider for ``key``; raise :class:`ProviderError` if unknown."""
    name = str(key or "").strip()
    provider = PROVIDERS.get(name)
    if provider is None:
        raise ProviderError("未知的渠道 Provider: %s" % (name or "(空)"))
    return provider


def has_provider(key: str) -> bool:
    return str(key or "").strip() in PROVIDERS


def provider_catalog() -> List[Dict[str, object]]:
    """Catalogue entries for the admin provider dropdown (fresh copies)."""
    return [provider.catalog_entry() for provider in PROVIDERS.values()]


__all__ = [
    "ENDPOINT_ANTHROPIC",
    "ENDPOINT_OPENAI",
    "Provider",
    "ProviderError",
    "PROVIDERS",
    "get_provider",
    "has_provider",
    "register_provider",
    "provider_catalog",
    "normalize_endpoint",
    "DeepSeekProvider",
    "MiniMaxProvider",
    "GenericOpenAIProvider",
    "GenericAnthropicProvider",
]
