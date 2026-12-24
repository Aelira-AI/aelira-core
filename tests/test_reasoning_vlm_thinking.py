"""Regression tests for reasoning VLM thinking-token suppression and stripping (#1180)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.ai.providers.ollama_provider import OllamaProvider
from src.ai.providers.openai_provider import OpenAIProvider
from src.ai.providers.types import ProviderConfig, ProviderType
from src.ai.thinking import (
    is_openai_hosted_endpoint,
    requires_no_think,
    strip_thinking_blocks,
)
from src.education.remediation.equation_reading_parser import (
    EquationReadingRejected,
    parse_equation_reading,
)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("qwen3.5:4b", True),
        ("qwen3.5:9b", True),
        ("Qwen/Qwen3.5-9B", True),
        ("qwen3:8b", True),
        ("deepseek-r1:7b", True),
        ("qwen2.5vl:3b", False),
        ("gemma4:e4b", False),
        ("gpt-4o", False),
        ("", False),
        (None, False),
    ],
)
def test_requires_no_think_matches_reasoning_families(
    model: str | None, expected: bool
) -> None:
    assert requires_no_think(model) is expected


def test_strip_thinking_blocks_preserves_json_and_fails_closed_on_truncated() -> None:
    raw = '<think>Let me inspect the exponent carefully.\nLooks like x squared.</think>\n{"classification": "printed_equation", "latex": "x^2"}'
    cleaned = strip_thinking_blocks(raw)
    assert cleaned == '{"classification": "printed_equation", "latex": "x^2"}'
    classification, latex = parse_equation_reading(
        cleaned,
        equation_classification="printed_equation",
        null_classifications=frozenset({"not_equation"}),
        max_latex_chars=4096,
        max_response_chars=8192,
    )
    assert (classification, latex) == ("printed_equation", "x^2")

    assert strip_thinking_blocks("<THINK>draft</THINK>  ok  ") == "ok"
    assert strip_thinking_blocks("<think>truncated reasoning without close") == ""
    assert strip_thinking_blocks(None) == ""
    with pytest.raises(EquationReadingRejected):
        parse_equation_reading(
            strip_thinking_blocks("<think>cut off mid thought"),
            equation_classification="printed_equation",
            null_classifications=frozenset({"not_equation"}),
            max_latex_chars=4096,
            max_response_chars=8192,
        )


@pytest.mark.parametrize(
    ("api_base", "hosted"),
    [
        ("https://api.openai.com/v1", True),
        ("https://my-inst.openai.azure.com/openai/v1", True),
        ("", True),
        (None, True),
        ("http://127.0.0.1:8001/v1", False),
        ("http://localhost:11434/v1", False),
        ("http://dgx-spark.local:8000/v1", False),
    ],
)
def test_is_openai_hosted_endpoint(api_base: str | None, hosted: bool) -> None:
    assert is_openai_hosted_endpoint(api_base) is hosted


@pytest.mark.asyncio
async def test_ollama_provider_passes_think_false_for_qwen35_and_strips_tags() -> None:
    calls: list[dict[str, Any]] = []

    class FakeClient:
        def chat(self, **kwargs: Any) -> dict[str, Any]:
            calls.append(kwargs)
            return {
                "message": {
                    "content": '<think>checking</think>{"classification":"printed_equation","latex":"x+1"}'
                }
            }

    provider = OllamaProvider(
        ProviderConfig(
            provider_type=ProviderType.OLLAMA,
            vision_model="qwen3.5:9b",
        )
    )
    provider._client = FakeClient()

    content, _ = await provider._call_ollama(
        "qwen3.5:9b", [{"role": "user", "content": "read"}], max_tokens=500
    )
    assert calls[0]["think"] is False
    assert content == '{"classification":"printed_equation","latex":"x+1"}'

    calls.clear()
    await provider._call_ollama(
        "qwen2.5vl:3b", [{"role": "user", "content": "read"}], max_tokens=500
    )
    assert "think" not in calls[0]


@pytest.mark.asyncio
async def test_ollama_provider_falls_back_when_client_rejects_think_kwarg() -> None:
    class LegacyClient:
        def chat(
            self, model: str, messages: list[dict[str, Any]], options: dict[str, Any]
        ) -> dict[str, Any]:
            return {"message": {"content": "<think>hi</think>done"}}

    provider = OllamaProvider(
        ProviderConfig(provider_type=ProviderType.OLLAMA, vision_model="qwen3.5:4b")
    )
    provider._client = LegacyClient()

    content, _ = await provider._call_ollama(
        "qwen3.5:4b", [{"role": "user", "content": "read"}]
    )
    assert content == "done"


@pytest.mark.asyncio
async def test_openai_provider_sends_enable_thinking_false_only_for_local_endpoints() -> (
    None
):
    captured_payloads: list[dict[str, Any]] = []

    def fake_post_factory(response_content: str | None) -> AsyncMock:
        async def _post(
            _url: str, *, headers: dict[str, str], json: dict[str, Any], timeout: float
        ) -> MagicMock:
            captured_payloads.append(json)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {
                "choices": [{"message": {"content": response_content}}],
                "usage": {"total_tokens": 10},
            }
            return resp

        return AsyncMock(side_effect=_post)

    local_provider = OpenAIProvider(
        ProviderConfig(
            provider_type=ProviderType.OPENAI,
            api_key="local-key",
            api_base="http://127.0.0.1:8001/v1",
            vision_model="Qwen/Qwen3.5-9B",
        )
    )
    with patch("src.ai.providers.openai_provider.httpx.AsyncClient") as mock_client_cls:
        mock_client_cls.return_value.__aenter__.return_value.post = fake_post_factory(
            '<think>step 1</think>{"classification":"printed_equation","latex":"a+b"}'
        )
        content, _, _ = await local_provider._call_api(
            "Qwen/Qwen3.5-9B", [{"role": "user", "content": "read"}]
        )
    assert captured_payloads[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    assert content == '{"classification":"printed_equation","latex":"a+b"}'

    # Hosted OpenAI endpoint must never receive unknown chat_template_kwargs.
    hosted_provider = OpenAIProvider(
        ProviderConfig(
            provider_type=ProviderType.OPENAI,
            api_key="sk-test",
            api_base="https://api.openai.com/v1",
            vision_model="gpt-4o",
        )
    )
    with patch("src.ai.providers.openai_provider.httpx.AsyncClient") as mock_client_cls:
        mock_client_cls.return_value.__aenter__.return_value.post = fake_post_factory(
            None
        )
        content, _, _ = await hosted_provider._call_api(
            "qwen3.5:9b", [{"role": "user", "content": "read"}]
        )
    assert "chat_template_kwargs" not in captured_payloads[-1]
    assert content == ""
