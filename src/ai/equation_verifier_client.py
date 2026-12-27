"""Disposable, purpose-bound secondary client for cross-model equation consensus.

This module is strictly opt-in via explicit operator environment variables and
never consults process-global provider state or ambient primary API keys.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

from src.ai.providers.types import ProviderConfig, ProviderType
from src.ai.workspace_provider_config import (
    ProviderFactory,
    _safe_model_identifier,
    create_provider_instance,
)
from src.utils.async_helpers import run_async_from_sync

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def cross_model_consensus_enabled(
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True only when the operator explicitly opts into cross-model consensus."""
    env = os.environ if environ is None else environ
    raw = str(env.get("AELIRA_ALLOW_CROSS_MODEL_CONSENSUS", "")).strip().casefold()
    return raw in _TRUTHY


class SecondaryEquationVerifierClient:
    """Immutable alt-text-purpose client for a disposable secondary verifier model."""

    def __init__(
        self,
        provider_type: ProviderType,
        config: ProviderConfig,
        *,
        provider_factory: ProviderFactory = create_provider_instance,
    ) -> None:
        if not isinstance(provider_type, ProviderType):
            raise TypeError("provider_type must be a ProviderType")
        if not isinstance(config, ProviderConfig) or not config.vision_model:
            raise ValueError("config must specify a vision_model")
        object.__setattr__(self, "_provider_type", provider_type)
        object.__setattr__(self, "_config", config)
        object.__setattr__(self, "_provider_factory", provider_factory)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("secondary equation verifier client is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("secondary equation verifier client is immutable")

    @property
    def purpose(self) -> str:
        return "alt_text"

    @property
    def provider(self) -> str:
        return self._provider_type.value

    @property
    def model(self) -> str:
        return str(self._config.vision_model)

    async def _analyze_image(
        self,
        *,
        image_data: bytes,
        prompt: str,
        max_tokens: int,
    ) -> dict[str, Any]:
        instance = self._provider_factory(self._provider_type, self._config)
        try:
            response = await instance.analyze_image(
                image_data=image_data,
                prompt=prompt,
                max_tokens=max_tokens,
            )
        finally:
            close = getattr(instance, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    pass
        return {
            "success": bool(getattr(response, "success", False)),
            "content": getattr(response, "content", "") or "",
            "provider": getattr(response, "provider", None) or self.provider,
            "model": getattr(response, "model", None) or self.model,
            "error": getattr(response, "error", None),
        }

    def analyze_image_sync(
        self,
        *,
        image_data: bytes,
        prompt: str,
        max_tokens: int = 500,
    ) -> dict[str, Any]:
        return run_async_from_sync(
            self._analyze_image(
                image_data=image_data,
                prompt=prompt,
                max_tokens=max_tokens,
            )
        )


def build_secondary_equation_verifier_client(
    environ: Mapping[str, str] | None = None,
    *,
    provider_factory: ProviderFactory = create_provider_instance,
) -> SecondaryEquationVerifierClient | None:
    """Build an opt-in secondary equation verifier client from operator env vars.

    Fails closed (returns ``None``) unless ``AELIRA_ALLOW_CROSS_MODEL_CONSENSUS``
    is truthy and both ``AELIRA_EQUATION_VERIFIER_PROVIDER`` and a safe
    ``AELIRA_EQUATION_VERIFIER_MODEL`` are configured with valid transport
    credentials (or a local host/base URL for Ollama or self-hosted
    OpenAI-compatible endpoints).
    """
    env = os.environ if environ is None else environ
    if not cross_model_consensus_enabled(env):
        return None
    raw_provider = (
        str(env.get("AELIRA_EQUATION_VERIFIER_PROVIDER", "")).strip().casefold()
    )
    if not raw_provider:
        return None
    try:
        provider_type = ProviderType(raw_provider)
    except ValueError:
        return None
    model = _safe_model_identifier(
        str(env.get("AELIRA_EQUATION_VERIFIER_MODEL", "")).strip()
    )
    if not model:
        return None

    base_url = str(env.get("AELIRA_EQUATION_VERIFIER_BASE_URL", "")).strip()
    api_key = str(env.get("AELIRA_EQUATION_VERIFIER_API_KEY", "")).strip()

    config = ProviderConfig.default_for_provider(provider_type)
    config.vision_model = model
    config.text_model = model

    if provider_type is ProviderType.OLLAMA:
        config.host = (
            base_url
            or str(
                env.get("OLLAMA_HOST", config.host or "http://localhost:11434")
            ).strip()
        )
        config.api_key = None
    elif provider_type is ProviderType.OPENAI:
        if base_url:
            config.base_url = base_url
            config.api_key = api_key or None
        elif api_key:
            config.api_key = api_key
        else:
            return None
    else:
        if not api_key:
            return None
        config.api_key = api_key
        if base_url:
            config.base_url = base_url

    return SecondaryEquationVerifierClient(
        provider_type,
        config,
        provider_factory=provider_factory,
    )


__all__ = [
    "SecondaryEquationVerifierClient",
    "build_secondary_equation_verifier_client",
    "cross_model_consensus_enabled",
]
