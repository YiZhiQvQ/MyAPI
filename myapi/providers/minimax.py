"""MiniMax (M Plan subscription) provider."""

from __future__ import annotations

from .base import Provider


class MiniMaxProvider(Provider):
    key = "minimax"
    label = "MiniMax"
    description = "MiniMax M Plan 订阅，支持 Anthropic /anthropic/v1/messages 与 OpenAI /v1/text/chatcompletion_v2；Bearer 鉴权"
    default_base_url = "https://api.minimaxi.com"
    supports_anthropic = True
    supports_openai = True
    requires_base_url = False
    auth_style = "bearer"
    anthropic_path = "/anthropic/v1/messages"
    openai_path = "/v1/text/chatcompletion_v2"


__all__ = ["MiniMaxProvider"]
