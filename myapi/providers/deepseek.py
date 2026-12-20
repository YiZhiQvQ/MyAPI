"""DeepSeek official API provider (Anthropic + OpenAI compatible endpoints)."""

from __future__ import annotations

from .base import Provider


class DeepSeekProvider(Provider):
    key = "deepseek"
    label = "DeepSeek"
    description = "DeepSeek 官方 API，支持 Anthropic /v1/messages 与 OpenAI /v1/chat/completions；Bearer 鉴权"
    default_base_url = "https://api.deepseek.com"
    supports_anthropic = True
    supports_openai = True
    requires_base_url = False
    auth_style = "bearer"
    anthropic_path = "/anthropic/v1/messages"
    openai_path = "/v1/chat/completions"


__all__ = ["DeepSeekProvider"]
