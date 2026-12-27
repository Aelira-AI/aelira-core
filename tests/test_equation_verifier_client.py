"""Tests for opt-in operator config wiring of cross-model printed-equation verifier."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src.ai.equation_verifier_client import (
    SecondaryEquationVerifierClient,
    build_secondary_equation_verifier_client,
    cross_model_consensus_enabled,
)
from src.ai.providers.base import LLMResponse
from src.ai.providers.types import ProviderConfig, ProviderType


class _FakeProvider:
    def __init__(self, provider_type: ProviderType, config: ProviderConfig) -> None:
        self.provider_type = provider_type
        self.config = config
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    async def analyze_image(
        self,
        *,
        image_data: bytes,
        prompt: str,
        max_tokens: int = 500,
    ) -> LLMResponse:
        self.calls.append(
            {"image_data": image_data, "prompt": prompt, "max_tokens": max_tokens}
        )
        return LLMResponse.success_response(
            content='{"classification":"printed_equation","latex":"x^2"}',
            provider=self.provider_type.value,
            model=str(self.config.vision_model),
            inference_time=0.01,
        )

    async def close(self) -> None:
        self.closed = True


def test_cross_model_consensus_disabled_by_default():
    assert cross_model_consensus_enabled({}) is False
    assert (
        build_secondary_equation_verifier_client(
            {
                "AELIRA_EQUATION_VERIFIER_PROVIDER": "ollama",
                "AELIRA_EQUATION_VERIFIER_MODEL": "ovisocr2",
            }
        )
        is None
    )


@pytest.mark.parametrize(
    "env",
    [
        {"AELIRA_ALLOW_CROSS_MODEL_CONSENSUS": "true"},
        {
            "AELIRA_ALLOW_CROSS_MODEL_CONSENSUS": "true",
            "AELIRA_EQUATION_VERIFIER_PROVIDER": "unknown-provider",
            "AELIRA_EQUATION_VERIFIER_MODEL": "ovisocr2",
        },
        {
            "AELIRA_ALLOW_CROSS_MODEL_CONSENSUS": "true",
            "AELIRA_EQUATION_VERIFIER_PROVIDER": "ollama",
            "AELIRA_EQUATION_VERIFIER_MODEL": "bad model with spaces",
        },
        # Cloud provider without explicit verifier API key must fail closed
        # and never borrow ambient primary GEMINI_API_KEY.
        {
            "AELIRA_ALLOW_CROSS_MODEL_CONSENSUS": "true",
            "AELIRA_EQUATION_VERIFIER_PROVIDER": "gemini",
            "AELIRA_EQUATION_VERIFIER_MODEL": "gemini-2.5-flash",
            "GEMINI_API_KEY": "ambient-key-must-be-ignored",
        },
        # Hosted OpenAI without API key or self-hosted base URL fails closed.
        {
            "AELIRA_ALLOW_CROSS_MODEL_CONSENSUS": "true",
            "AELIRA_EQUATION_VERIFIER_PROVIDER": "openai",
            "AELIRA_EQUATION_VERIFIER_MODEL": "gpt-4o",
            "OPENAI_API_KEY": "ambient-key-must-be-ignored",
        },
    ],
)
def test_builder_fails_closed_on_incomplete_or_invalid_config(env: dict[str, str]):
    assert build_secondary_equation_verifier_client(env) is None


def test_builder_creates_immutable_alt_text_client_for_ollama_and_closes_instance():
    created: list[_FakeProvider] = []

    def factory(provider_type: ProviderType, config: ProviderConfig) -> _FakeProvider:
        inst = _FakeProvider(provider_type, config)
        created.append(inst)
        return inst

    client = build_secondary_equation_verifier_client(
        {
            "AELIRA_ALLOW_CROSS_MODEL_CONSENSUS": "true",
            "AELIRA_EQUATION_VERIFIER_PROVIDER": "ollama",
            "AELIRA_EQUATION_VERIFIER_MODEL": "ovisocr2:latest",
            "AELIRA_EQUATION_VERIFIER_BASE_URL": "http://127.0.0.1:11434",
        },
        provider_factory=factory,
    )
    assert isinstance(client, SecondaryEquationVerifierClient)
    assert client.purpose == "alt_text"
    assert client.provider == "ollama"
    assert client.model == "ovisocr2:latest"

    with pytest.raises(AttributeError):
        client.purpose = "other"  # type: ignore[misc]

    response = client.analyze_image_sync(
        image_data=b"\xff\xd8test",
        prompt="transcribe",
        max_tokens=256,
    )
    assert response["success"] is True
    assert response["provider"] == "ollama"
    assert response["model"] == "ovisocr2:latest"
    assert len(created) == 1
    assert created[0].closed is True
    assert created[0].config.host == "http://127.0.0.1:11434"


def test_builder_supports_self_hosted_openai_compatible_endpoint_without_key():
    client = build_secondary_equation_verifier_client(
        {
            "AELIRA_ALLOW_CROSS_MODEL_CONSENSUS": "1",
            "AELIRA_EQUATION_VERIFIER_PROVIDER": "openai",
            "AELIRA_EQUATION_VERIFIER_MODEL": "AIDC-AI/Ovis2.5-9B",
            "AELIRA_EQUATION_VERIFIER_BASE_URL": "http://127.0.0.1:8000/v1",
        }
    )
    assert client is not None
    assert client.provider == "openai"
    assert client.model == "AIDC-AI/Ovis2.5-9B"
    assert client._config.base_url == "http://127.0.0.1:8000/v1"
    assert client._config.api_key is None


def test_builder_supports_cloud_gemini_with_explicit_verifier_key():
    client = build_secondary_equation_verifier_client(
        {
            "AELIRA_ALLOW_CROSS_MODEL_CONSENSUS": "yes",
            "AELIRA_EQUATION_VERIFIER_PROVIDER": "gemini",
            "AELIRA_EQUATION_VERIFIER_MODEL": "gemini-2.5-flash",
            "AELIRA_EQUATION_VERIFIER_API_KEY": "explicit-verifier-key",
        }
    )
    assert client is not None
    assert client.provider == "gemini"
    assert client.model == "gemini-2.5-flash"
    assert client._config.api_key == "explicit-verifier-key"


def test_remediation_subprocess_wires_secondary_verifier_only_when_alt_text_authorized(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from src.jobs import remediation_subprocess

    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-1.4\n")
    captured: dict[str, Any] = {}

    class _FakePdfRemediator:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    fake_secondary = SimpleNamespace(
        purpose="alt_text", provider="ollama", model="ovisocr2"
    )
    monkeypatch.setattr(
        "src.education.remediation.pdf_remediator.PdfRemediator",
        _FakePdfRemediator,
    )
    monkeypatch.setattr(
        "src.ai.equation_verifier_client.build_secondary_equation_verifier_client",
        lambda: fake_secondary,
    )
    monkeypatch.setattr(
        remediation_subprocess,
        "_purpose_clients",
        lambda binding: (
            SimpleNamespace(purpose="remediation"),
            SimpleNamespace(purpose="alt_text"),
        ),
    )

    remediation_subprocess._build_remediator(
        {
            "scan_type": "PDF",
            "lms_binding": {"provider": "canvas"},
            "issues": [],
            "options": {},
        },
        source,
        tmp_path,
    )
    assert captured["secondary_alt_text_client"] is fake_secondary
    assert captured["allow_cross_model_consensus"] is True
    assert captured["config"].allow_cross_model_consensus is True

    # When alt_text_client is absent (unauthorized), secondary verifier is NEVER wired.
    captured.clear()
    monkeypatch.setattr(
        remediation_subprocess,
        "_purpose_clients",
        lambda binding: (SimpleNamespace(purpose="remediation"), None),
    )
    remediation_subprocess._build_remediator(
        {
            "scan_type": "PDF",
            "lms_binding": {"provider": "canvas"},
            "issues": [],
            "options": {},
        },
        source,
        tmp_path,
    )
    assert "secondary_alt_text_client" not in captured
    assert "allow_cross_model_consensus" not in captured
    assert captured["config"].allow_cross_model_consensus is False
