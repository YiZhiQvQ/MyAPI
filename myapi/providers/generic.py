"""Generic providers for any OpenAI- or Anthropic-compatible endpoint."""

from __future__ import annotations

from .base import Provider


class GenericOpenAIProvider(Provider):
    key = "generic-openai"
    label = "OpenAI 兼容（自定义）"
    description = "任意 OpenAI Chat Completions 兼容服务；base_url 必填（如 https://host/v1）；Bearer 鉴权"
    default_base_url = ""
    supports_anthropic = False
    supports_openai = True
    requires_base_url = True
    auth_style = "bearer"
    openai_path = "/v1/chat/completions"


class GenericAnthropicProvider(Provider):
    key = "generic-anthropic"
    label = "Anthropic 兼容（自定义）"
    description = "任意 Anthropic Messages 兼容服务；base_url 为完整 Anthropic 根（如 https://host/anthropic）；x-api-key 鉴权"
    default_base_url = ""
    supports_anthropic = True
    supports_openai = False
    requires_base_url = True
    auth_style = "x-api-key"
    anthropic_path = "/v1/messages"


__all__ = ["GenericOpenAIProvider", "GenericAnthropicProvider"]
