"""Shared helpers for reasoning-capable local models (Qwen3/3.5, DeepSeek-R1)."""

from __future__ import annotations

import re
from typing import Optional
from urllib.parse import urlparse

THINKING_MODE_MODELS: tuple[str, ...] = ("qwen3", "deepseek-r1")

_CLOSED_THINK_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_UNCLOSED_THINK_TAIL = re.compile(r"<think>.*$", re.DOTALL | re.IGNORECASE)


def requires_no_think(model_name: Optional[str]) -> bool:
    """Return True when the model defaults to emitting reasoning/thinking blocks."""
    if not isinstance(model_name, str) or not model_name.strip():
        return False
    lowered = model_name.lower()
    return any(marker in lowered for marker in THINKING_MODE_MODELS)


def strip_thinking_blocks(content: Optional[str]) -> str:
    """Remove closed or truncated ``<think>`` blocks before downstream parsing.

    An unclosed ``<think>`` block (e.g. truncated reasoning with no final answer)
    is stripped to the end of the string so strict parsers fail closed on ``""``.
    """
    if not isinstance(content, str):
        return ""
    cleaned = _CLOSED_THINK_BLOCK.sub("", content)
    cleaned = _UNCLOSED_THINK_TAIL.sub("", cleaned)
    return cleaned.strip()


def is_openai_hosted_endpoint(api_base: Optional[str]) -> bool:
    """Return True for hosted OpenAI / Azure OpenAI endpoints that reject extra fields."""
    if not isinstance(api_base, str) or not api_base.strip():
        return True
    host = (urlparse(api_base.strip()).hostname or "").lower()
    return (
        host == "api.openai.com"
        or host.endswith(".openai.com")
        or host.endswith(".openai.azure.com")
    )
