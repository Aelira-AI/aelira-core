"""Cross-model blind consensus and MathML completeness guard for printed equations."""

from __future__ import annotations

import hashlib
import io
import json
from types import SimpleNamespace
from typing import Any

import pytest
from latex2mathml.converter import convert
from PIL import Image
from pydantic import ValidationError

from src.education.math_contracts import IMAGE_EQUATION_ISSUE_TYPE
from src.education.printed_equation_policy import (
    PRINTED_REQUIRED_AGREEMENT_COUNT,
    PRINTED_VERIFIER_POLICY_SHA256,
    PRINTED_VERIFIER_POLICY_VERSION,
    PRINTED_VERIFIER_PROMPT_SHA256,
)
from src.education.remediation.equation_verifier import (
    RENDERER_DIMENSION_LIMIT,
    EquationVerificationRejected,
    canonicalize_mathml,
)
from src.education.remediation.math_fixer import (
    PRINTED_EQUATION_INCOMPLETE_EXPRESSION_ERROR,
    MathFixer,
    PendingEquationAssociation,
)
from src.education.remediation.printed_equation_verifier import (
    INCOMPLETE_EXPRESSION,
    PrintedEquationConsensusEvidence,
    PrintedEquationSecondReader,
    PrintedEquationSecondReading,
    PrintedEquationVerificationRejected,
    consensus_is_cross_model,
    is_complete_mathml,
    printed_equation_agreement,
)
from src.education.visual_semantic_contract import (
    PrintedEquationConsensusEvidenceV1,
    PrintedEquationContract,
    VisualSemanticContractAdapter,
    canonical_sha256,
)
from src.services.scan_fix_service import (
    valid_image_equation_evidence,
    visual_semantic_disposition,
)
from tests.printed_equation_fixtures import primary_reading, sha256_text

METADATA = {
    "issue_type": IMAGE_EQUATION_ISSUE_TYPE,
    "page_number": 1,
    "image_xref": 7,
    "image_index": 0,
    "occurrence_ordinal": 0,
    "bbox": (1.0, 2.0, 3.0, 4.0),
    "occurrence_id": "occ-1",
}


def _jpeg() -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (64, 24), "white").save(output, "JPEG", quality=95)
    return output.getvalue()


JPEG = _jpeg()
JPEG_SHA256 = hashlib.sha256(JPEG).hexdigest()


def _raster() -> SimpleNamespace:
    return SimpleNamespace(
        jpeg_bytes=JPEG,
        mime_type="image/jpeg",
        normalized_sha256=JPEG_SHA256,
        source_sha256="c" * 64,
        identity=SimpleNamespace(
            page_number=1,
            image_xref=7,
            image_index=0,
            occurrence_ordinal=0,
            bbox=(1.0, 2.0, 3.0, 4.0),
            occurrence_id="occ-1",
        ),
    )


class _AltTextClient:
    purpose = "alt_text"

    def __init__(self, *, provider: str, model: str, latex: str) -> None:
        self.provider = provider
        self.model = model
        self.latex = latex
        self.calls: list[dict[str, Any]] = []

    def analyze_image_sync(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {
            "success": True,
            "provider": self.provider,
            "model": self.model,
            "content": json.dumps(
                {"classification": "printed_equation", "latex": self.latex}
            ),
        }


class _FailingVisualVerifier:
    def __init__(self, reason: str = "ink_iou_below_threshold") -> None:
        self.reason = reason

    def verify(self, source: Any, latex: str) -> Any:
        raise EquationVerificationRejected(self.reason)

    def canonicalize_mathml(self, mathml: str) -> str:
        return canonicalize_mathml(mathml)


class _StubImageSource:
    def extract(self, document: Any, metadata: dict[str, Any]) -> Any:
        return _raster()


class _StubRecognizer:
    def __init__(
        self,
        latex: str,
        *,
        provider: str = "ollama",
        model: str = "qwen3.5:9b",
    ) -> None:
        self.latex = latex
        self.provider = provider
        self.model = model

    def recognize(self, source: Any) -> Any:
        return primary_reading(
            self.latex,
            provider=self.provider,
            model=self.model,
        )


def _issue() -> SimpleNamespace:
    return SimpleNamespace(
        id="issue-1",
        issue_type=IMAGE_EQUATION_ISSUE_TYPE,
        metadata=dict(METADATA),
    )


def _fixer(
    *,
    primary_latex: str,
    secondary_client: Any = None,
    primary_provider: str = "ollama",
    primary_model: str = "qwen3.5:9b",
    allow_cross_model_consensus: bool = False,
    visual_reason: str = "ink_iou_below_threshold",
) -> MathFixer:
    return MathFixer(
        pdf=SimpleNamespace(pages=[object()]),
        fitz_doc=SimpleNamespace(),
        struct_tree=SimpleNamespace(),
        image_source=_StubImageSource(),
        equation_recognizer=_StubRecognizer(
            primary_latex,
            provider=primary_provider,
            model=primary_model,
        ),
        equation_verifier=_FailingVisualVerifier(visual_reason),
        secondary_alt_text_client=secondary_client,
        allow_cross_model_consensus=allow_cross_model_consensus,
    )


# ---------------------------------------------------------------------------
# Completeness guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "latex",
    [
        r"x^2 + 1 = 0",
        r"\frac{a}{b} = c",
        r"\int_{0}^{1} x \, dx = \frac{1}{2}",
        r"\lim_{n \to \infty} \frac{1}{n} = 0",
        r"(\omega)^l > 23",
        r"Y \approx \cosh\left(\frac{3.61}{8}\right)",
    ],
)
def test_complete_mathml_accepts_well_formed_equations(latex: str):
    canonical = canonicalize_mathml(convert(latex))
    assert is_complete_mathml(canonical) is True


@pytest.mark.parametrize(
    "latex",
    [
        r"p =",
        r"\frac{dQ}{dt} =",
        r"B_{v}^{4} >",
        r"\sqrt{9} \approx",
        r"X < \frac{8}{\phi} + (",
        r"Y \approx \cosh",
        r"\lim_{n \to \infty}",
        r"\sum_{k=1}^{N}",
        r"\int_{a}^{b}",
    ],
)
def test_complete_mathml_rejects_truncated_expressions(latex: str):
    canonical = canonicalize_mathml(convert(latex))
    assert is_complete_mathml(canonical) is False


def test_printed_equation_agreement_rejects_truncated_agreement():
    primary = primary_reading(r"p =", provider="ollama", model="qwen3.5:9b")
    second = PrintedEquationSecondReading(
        classification="printed_equation",
        latex=r"p =",
        source_sha256=JPEG_SHA256,
        provider="ollama",
        model="ovisocr2",
        response_sha256=sha256_text(
            '{"classification":"printed_equation","latex":"p ="}'
        ),
        latex_sha256=sha256_text(r"p ="),
        prompt_sha256=PRINTED_VERIFIER_PROMPT_SHA256,
    )
    with pytest.raises(
        PrintedEquationVerificationRejected, match=INCOMPLETE_EXPRESSION
    ):
        printed_equation_agreement(primary, second)


# ---------------------------------------------------------------------------
# Cross-model identity check
# ---------------------------------------------------------------------------


def test_consensus_is_cross_model_enforces_distinct_provider_or_model():
    def _evidence(p_prov: str, p_mod: str, v_prov: str, v_mod: str) -> SimpleNamespace:
        return SimpleNamespace(
            primary_provider=p_prov,
            primary_model=p_mod,
            verifier_provider=v_prov,
            verifier_model=v_mod,
        )

    assert consensus_is_cross_model(
        _evidence("ollama", "qwen3.5:9b", "ollama", "ovisocr2")
    )
    assert consensus_is_cross_model(
        _evidence("ollama", "qwen3.5:9b", "gemini", "gemini-2.5-flash")
    )
    assert not consensus_is_cross_model(
        _evidence("ollama", "qwen3.5:9b", "ollama", "qwen3.5:9b")
    )
    assert not consensus_is_cross_model(
        _evidence("Ollama", "Qwen3.5:9B", "ollama", "qwen3.5:9b")
    )
    assert not consensus_is_cross_model(_evidence("ollama", "", "ollama", "ovisocr2"))


# ---------------------------------------------------------------------------
# MathFixer opt-in cross-model consensus fallback
# ---------------------------------------------------------------------------


def test_default_math_fixer_refuses_when_visual_verification_fails():
    secondary = _AltTextClient(provider="ollama", model="ovisocr2", latex="x^2 + 1 = 0")
    fixer = _fixer(
        primary_latex="x^2 + 1 = 0",
        secondary_client=secondary,
        allow_cross_model_consensus=False,
    )
    result = fixer.fix([_issue()])[0]
    assert result.error == "equation_verification_failed"
    assert result.pending_association is None
    assert secondary.calls == []


def test_opt_in_cross_model_consensus_stages_pending_when_distinct_models_agree():
    secondary = _AltTextClient(provider="ollama", model="ovisocr2", latex="x^2 + 1 = 0")
    fixer = _fixer(
        primary_latex="x^2 + 1 = 0",
        secondary_client=secondary,
        allow_cross_model_consensus=True,
    )
    result = fixer.fix([_issue()])[0]
    assert result.error == "image_equation_association_pending"
    assert isinstance(result.pending_association, PendingEquationAssociation)
    assert isinstance(result.verification_evidence, PrintedEquationConsensusEvidence)
    assert result.verification_evidence == result.consensus_evidence
    assert result.consensus_evidence.primary_model == "qwen3.5:9b"
    assert result.consensus_evidence.verifier_model == "ovisocr2"
    assert len(secondary.calls) == 1


def test_opt_in_cross_model_consensus_refuses_same_model_self_approval():
    same_model_secondary = _AltTextClient(
        provider="ollama", model="qwen3.5:9b", latex="x^2 + 1 = 0"
    )
    fixer = _fixer(
        primary_latex="x^2 + 1 = 0",
        secondary_client=same_model_secondary,
        primary_provider="ollama",
        primary_model="qwen3.5:9b",
        allow_cross_model_consensus=True,
    )
    result = fixer.fix([_issue()])[0]
    assert result.error == "equation_verification_failed"
    assert result.pending_association is None


def test_opt_in_cross_model_consensus_never_bypasses_dimension_limit():
    secondary = _AltTextClient(provider="ollama", model="ovisocr2", latex="x^2 + 1 = 0")
    fixer = _fixer(
        primary_latex="x^2 + 1 = 0",
        secondary_client=secondary,
        allow_cross_model_consensus=True,
        visual_reason=RENDERER_DIMENSION_LIMIT,
    )
    result = fixer.fix([_issue()])[0]
    assert result.error == "equation_too_large_for_verification"
    assert result.pending_association is None
    assert secondary.calls == []


def test_opt_in_cross_model_consensus_rejects_truncated_agreement():
    secondary = _AltTextClient(provider="ollama", model="ovisocr2", latex="p =")
    fixer = _fixer(
        primary_latex="p =",
        secondary_client=secondary,
        allow_cross_model_consensus=True,
    )
    result = fixer.fix([_issue()])[0]
    assert result.error == PRINTED_EQUATION_INCOMPLETE_EXPRESSION_ERROR
    assert result.pending_association is None


def test_secondary_client_without_alt_text_purpose_is_ignored():
    class _UnboundClient:
        purpose = "remediation"
        provider = "ollama"
        model = "ovisocr2"

    fixer = MathFixer(
        pdf=object(),
        fitz_doc=object(),
        struct_tree=object(),
        alt_text_client=None,
        secondary_alt_text_client=_UnboundClient(),
        allow_cross_model_consensus=True,
    )
    assert fixer.secondary_alt_text_client is None
    assert fixer.printed_equation_second_reader is None


def test_second_reader_uses_secondary_client_when_provided():
    primary_client = _AltTextClient(provider="ollama", model="qwen3.5:9b", latex="x^2")
    secondary_client = _AltTextClient(provider="ollama", model="ovisocr2", latex="x^2")
    fixer = MathFixer(
        pdf=object(),
        fitz_doc=object(),
        struct_tree=object(),
        alt_text_client=primary_client,
        secondary_alt_text_client=secondary_client,
    )
    assert isinstance(fixer.printed_equation_second_reader, PrintedEquationSecondReader)
    assert fixer.printed_equation_second_reader.alt_text_client is secondary_client


# ---------------------------------------------------------------------------
# Contract & scan_fix_service validation for cross-model consensus contracts
# ---------------------------------------------------------------------------


def _build_consensus_contract(
    *,
    primary_provider: str,
    primary_model: str,
    verifier_provider: str,
    verifier_model: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    canonical = canonicalize_mathml(convert("x^2 + 1 = 0"))
    mathml_sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    alt_text = "x squared plus 1 equals 0"
    alt_sha = hashlib.sha256(alt_text.encode("utf-8")).hexdigest()
    consensus = {
        "evidence_kind": "printed_equation_consensus_v1",
        "passed": True,
        "source_sha256": JPEG_SHA256,
        "mathml_sha256": mathml_sha,
        "policy_version": PRINTED_VERIFIER_POLICY_VERSION,
        "policy_sha256": PRINTED_VERIFIER_POLICY_SHA256,
        "agreement_count": PRINTED_REQUIRED_AGREEMENT_COUNT,
        "required_agreement_count": PRINTED_REQUIRED_AGREEMENT_COUNT,
        "primary_mathml_sha256": mathml_sha,
        "verifier_mathml_sha256": mathml_sha,
        "primary_response_sha256": "1" * 64,
        "verifier_response_sha256": "2" * 64,
        "primary_latex_sha256": sha256_text("x^2 + 1 = 0"),
        "verifier_latex_sha256": sha256_text("x^2 + 1 = 0"),
        "primary_provider": primary_provider,
        "primary_model": primary_model,
        "verifier_provider": verifier_provider,
        "verifier_model": verifier_model,
        "verifier_prompt_sha256": PRINTED_VERIFIER_PROMPT_SHA256,
    }
    saved = {
        "evidence_kind": "standalone_formula_saved_v1",
        "passed": True,
        "saved_file_sha256": "a" * 64,
        "page_number": 1,
        "image_xref": 7,
        "occurrence_ordinal": 0,
        "struct_parent": 0,
        "mcid": 0,
        "mathml_sha256": mathml_sha,
        "alt_text_sha256": alt_sha,
        "image_stream_sha256": "c" * 64,
    }
    occurrence_material = "1|7|0|0|1.000000,2.000000,3.000000,4.000000"
    locator = {
        "source_kind": "embedded_image_occurrence",
        "page_number": 1,
        "image_xref": 7,
        "image_index": 0,
        "occurrence_ordinal": 0,
        "bbox": [1.0, 2.0, 3.0, 4.0],
        "image_stream_sha256": "c" * 64,
        "occurrence_id": "imgocc-v1-"
        + hashlib.sha256(occurrence_material.encode("utf-8")).hexdigest()[:24],
    }
    semantic = {
        "semantic_kind": "mathml_expression_v1",
        "mathml": canonical,
        "mathml_sha256": mathml_sha,
        "alt_text": alt_text,
    }
    specialist = {
        "contract_kind": "printed_equation",
        "locator": locator,
        "semantic_output": semantic,
        "normalized_source_sha256": JPEG_SHA256,
    }
    specialist_sha = canonical_sha256(specialist)
    material = {
        **specialist,
        "verification_evidence": [consensus, saved],
        "specialist_sha256": specialist_sha,
    }
    contract = {
        **material,
        "contract_sha256": canonical_sha256(material),
    }
    return contract, consensus


def test_cross_model_printed_contract_validates_end_to_end():
    contract, consensus = _build_consensus_contract(
        primary_provider="ollama",
        primary_model="qwen3.5:9b",
        verifier_provider="ollama",
        verifier_model="ovisocr2",
    )
    validated = PrintedEquationContract.model_validate(contract)
    assert len(validated.verification_evidence) == 2
    assert isinstance(
        validated.verification_evidence[0], PrintedEquationConsensusEvidenceV1
    )
    assert VisualSemanticContractAdapter.validate_python(contract) == validated
    assert valid_image_equation_evidence(consensus) is True
    row = SimpleNamespace(
        source_kind="image_equation",
        page_number=1,
        visual_semantic_contract=contract,
        verification_evidence=consensus,
        source_locator=None,
        fixed_content=contract["semantic_output"]["alt_text"],
    )
    assert visual_semantic_disposition(row) == "complete"


def test_same_model_printed_contract_without_roundtrip_fails_closed():
    contract, consensus = _build_consensus_contract(
        primary_provider="ollama",
        primary_model="qwen3.5:9b",
        verifier_provider="ollama",
        verifier_model="qwen3.5:9b",
    )
    with pytest.raises(ValidationError, match="cross-model consensus"):
        PrintedEquationContract.model_validate(contract)
    assert valid_image_equation_evidence(consensus) is False
    row = SimpleNamespace(
        source_kind="image_equation",
        page_number=1,
        visual_semantic_contract=contract,
        verification_evidence=consensus,
        source_locator=None,
        fixed_content=contract["semantic_output"]["alt_text"],
    )
    assert visual_semantic_disposition(row) == "invalid"
