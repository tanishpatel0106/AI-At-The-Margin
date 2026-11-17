"""Provider adapters (BUILD_BRIEF §6.2)."""

from __future__ import annotations

import os
from typing import Any

from ..settings import Config
from .anthropic_adapter import AnthropicAdapter
from .base import ProviderAdapter, Transport
from .chat_completions import ChatCompletionsAdapter, DeepSeekAdapter, KimiAdapter
from .gemini_adapter import GeminiAdapter
from .openai_adapter import OpenAIAdapter

# Providers with bespoke behaviour; any other `api: chat_completions` provider uses the generic adapter.
NAMED_ADAPTERS: dict[str, type[ProviderAdapter]] = {
    "openai": OpenAIAdapter, "anthropic": AnthropicAdapter, "deepseek": DeepSeekAdapter, "kimi": KimiAdapter,
    "gemini": GeminiAdapter,
}


def make_adapter(provider: str, config: Config, transport: Transport, api_key: str | None) -> ProviderAdapter:
    if provider in NAMED_ADAPTERS:
        return NAMED_ADAPTERS[provider](config, transport, api_key)
    if config.provider(provider).get("api") == "chat_completions":
        return ChatCompletionsAdapter(config, transport, api_key, provider=provider)
    raise ValueError(f"unknown provider {provider!r}")


def api_key_for(provider: str, config: Config) -> str | None:
    """Key from ``env_key``, then each ``env_key_fallback`` (a name or a list of names)."""
    spec: dict[str, Any] = config.provider(provider)
    fallback = spec.get("env_key_fallback") or []
    names = [spec.get("env_key")] + (fallback if isinstance(fallback, list) else [fallback])
    for name in names:
        if name and os.environ.get(name, ""):
            return os.environ[name]
    return None


__all__ = ["ProviderAdapter", "Transport", "make_adapter", "api_key_for", "OpenAIAdapter", "AnthropicAdapter",
           "ChatCompletionsAdapter", "GeminiAdapter"]
