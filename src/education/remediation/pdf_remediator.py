"""
PDF Remediator for Aelira Auto-Remediation Engine.

This module provides automatic remediation for accessibility issues in
PDF documents using pikepdf for direct structure tree manipulation.

Supported auto-fixes:
- Add alt text directly to images (via pikepdf structure tree)
- Add document language (in PDF Catalog)
- Add heading structure tags (H1-H6)
- Create bookmarks/outline
- Bind verified table cells to real marked content and route ambiguity to review
- Set document title in metadata
- Generate accessible HTML version as fallback

Note: Uses pikepdf for structure tree manipulation (the key for PDF/UA
compliance) and PyMuPDF (fitz) for text/image extraction during analysis.
"""

import base64
import binascii
from collections import Counter
import hashlib
import html
import logging
import os
import re
import secrets
import shutil
import stat
import tempfile
import warnings
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from PIL import Image, UnidentifiedImageError

try:
    import pymupdf as fitz  # PyMuPDF - for reading/analyzing PDFs

    HAS_PYMUPDF = True
except ImportError:
    HAS_PYMUPDF = False

try:
    import pikepdf  # For structure tree manipulation

    HAS_PIKEPDF = True
except ImportError:
    HAS_PIKEPDF = False
    pikepdf = None

try:
    import ocrmypdf  # OCR engine for image-only (scanned) PDFs

    HAS_OCRMYPDF = True
except ImportError:
    HAS_OCRMYPDF = False
    ocrmypdf = None

from .base import (
    BaseRemediator,
    RemediationIssue,
    IssueCategory,
    RemediationConfig,
    RemediationResult,
)
from .confidence import ConfidenceCalculator, FixMethod
from .pdf_structure import PDFStructureTree
from .reading_order import HeuristicStrategy, ReadingOrderFixResult
from .content_tagger import ContentTagger
from .pdf_font_text import FontTextBindingError
from .pdf_ocr_form import OCRFormFlatteningError
from .pdf_verified_font_recovery import (
    FontRecoveryManifest,
    VerifiedFontRecoveryResult,
    recover_verified_font_maps,
)
from .pdf_reviewed_semantics import (
    ReviewedSemanticManifest,
    ReviewedSemanticResult,
    apply_reviewed_semantics,
)
from .content_tagger_v2 import (
    ContentTaggerV2,
    associate_image_formula,
    associate_scanned_region_formula,
    preflight_scanned_region_render_budget,
    verify_image_formula_association,
    verify_scanned_region_formula_association,
)
from .table_tagger import (
    MAX_TABLE_CELLS,
    MAX_TABLE_COLUMNS,
    MAX_TABLES,
    TABLE_STRUCTURE_NOT_VERIFIED,
    TABLE_STRUCTURE_TOO_COMPLEX,
    TableTagResult,
    TableTagger,
)
from .form_fixer import FormFixer
from .link_fixer import LinkFixer
from .role_mapping_fixer import RoleMappingFixer
from .math_fixer import (
    IMAGE_EQUATION_ALT_TEXT_AMBIGUOUS_ERROR,
    IMAGE_EQUATION_DRAW_UNRESOLVED_ERROR,
    IMAGE_EQUATION_EXISTING_OWNER_ERROR,
    IMAGE_EQUATION_PAGE_OWNERSHIP_UNRESOLVED_ERROR,
    PRINTED_EQUATION_SEMANTIC_DISAGREEMENT_ERROR,
    PRINTED_EQUATION_VERIFIER_DECLINED_ERROR,
    PRINTED_EQUATION_VERIFIER_FAILED_ERROR,
    PRINTED_EQUATION_VERIFIER_UNAVAILABLE_ERROR,
    MathFixer,
    PendingScannedRegionAssociation,
)
from .handwritten_equation_verifier import HandwrittenEquationVerificationEvidence
from .printed_equation_verifier import PrintedEquationConsensusEvidence
from .equation_image_source import WorkingEquationRegionOccurrence
from src.education.math_contracts import (
    CONCRETE_MATH_ISSUE_TYPES,
    IMAGE_EQUATION_ISSUE_TYPE,
)
from src.education.math_speech import (
    IMAGE_DESCRIPTION_MATH_NOT_SPEAKABLE_REASON,
    MATH_DESCRIPTION_RECOMMENDATION,
    SPOKEN_MATH_INSTRUCTION,
    refuse_math_markup,
)
from src.education.pdf_checks.image_checker import _displayed_image_occurrences
from src.education.visual_semantic_contract import (
    EmbeddedImageOccurrenceLocator,
    FrozenPageRasterRegionLocator,
    HandwrittenEquationConsensusEvidenceV1,
    HandwrittenEquationContract,
    MathMLExpressionV1,
    PrintedEquationConsensusEvidenceV1,
    PrintedEquationContract,
    PrintedEquationRoundtripEvidenceV1,
    ScannedRegionFormulaSavedEvidenceV1,
    StandaloneFormulaSavedEvidenceV1,
    canonical_sha256,
)

MATH_SPECIALIST_ISSUE_TYPES = CONCRETE_MATH_ISSUE_TYPES
from .contrast_flagger import ContrastFlagger
from .output_claim import DescriptorBoundOutputClaim

logger = logging.getLogger(__name__)

_MAX_SCANNED_REGION_ASSOCIATIONS = 32
_MAX_SCANNED_REGION_ASSOCIATIONS_PER_PAGE = 1
_MAX_SCANNED_REGION_PAGES = 8

# Version tag of the receipt recorded for each fix whose finding was shown to be
# resolved by rescanning the saved bytes.
_SAVED_FILE_RECEIPT_METHOD = "pdf-finding-presence-v1"

# Manual reason for the alt-text finding of an image that an equation fix is
# still waiting to claim in the saved file.
_EQUATION_ALT_TEXT_DEFERRED = "image_equation_alt_text_deferred"

# Manual reason for the alt-text finding of an image the specialist recognised as
# an equation that then failed verification or was rejected. No generic
# description is written for it, and the equation's own error stays on the
# equation finding.
_EQUATION_ALT_TEXT_WITHHELD = "image_equation_alt_text_withheld"

# Manual reasons for an image whose description cannot be bound to that image
# alone in a newly generated structure. Each is recorded before any Figure is
# written, so the finding is never credited and no description is placed.
# The draw is not one direct drawing operation the structure can mark.
_IMAGE_DRAW_UNRESOLVED = "image_draw_unresolved"
# Another image is drawn over it at nearly the same place, so a Figure for one
# fits both.
_IMAGE_DRAW_AMBIGUOUS = "image_draw_ambiguous"
# The draw already sits inside marked content, such as an artifact.
_IMAGE_IN_MARKED_CONTENT = "image_in_marked_content"
# The finding carries no occurrence identity and its page holds other images.
_IMAGE_OCCURRENCE_UNIDENTIFIED = "image_occurrence_unidentified"
# Nothing was written into the saved PDF: embedding in the structure failed,
# or there is no structure or no text to embed. The HTML alternative is not a
# fix the PDF itself carries, so the finding is refused rather than recorded,
# and no HTML sidecar is produced.
_ALT_TEXT_NOT_EMBEDDED = "alt_text_not_embedded"

# What a person should do next for each of those reasons.
_IMAGE_BINDING_RECOMMENDATIONS = {
    _IMAGE_DRAW_UNRESOLVED: (
        "This image could not be matched to exactly one drawing operation in "
        "the page content. Describe it manually in the source document, or "
        "re-export the document, then rescan."
    ),
    _IMAGE_DRAW_AMBIGUOUS: (
        "Another image is drawn over this one at nearly the same place, so a "
        "description could not be bound to this image alone. Describe the "
        "images manually, or separate the overlapping images in the source "
        "document and rescan."
    ),
    _IMAGE_IN_MARKED_CONTENT: (
        "This image is drawn inside a marked-content scope in the page "
        "content, such as an artifact or span, where a description cannot be "
        "attached to it. Describe it in the source document, or correct how it "
        "is marked, then rescan."
    ),
    _IMAGE_OCCURRENCE_UNIDENTIFIED: (
        "The finding does not say which image on its page it describes, and "
        "the page holds other images. Rescan the document so each image is "
        "reported with its own identity, then describe this image if it is "
        "still undescribed."
    ),
    _ALT_TEXT_NOT_EMBEDDED: (
        "The description could not be written into the saved PDF. Add it to "
        "the image in the source document or a PDF editor, then rescan."
    ),
}


class ReviewGatedContentError(RuntimeError):
    """Review-gated visual content was written without a verified gated fix."""


@dataclass
class _EquationOccurrenceHold:
    """One image draw the equation specialist has taken responsibility for.

    ``pending`` marks a verified reading awaiting its saved-file association.
    ``blocked`` marks an equation the specialist recognised but could not prove,
    so no generic image description may stand in for it. A draw refused before
    any classification, such as one with an existing owner, is not held at all.
    ``alt_text_issue`` is the alt-text finding for the same draw once the
    alt-text pass has held it back.
    """

    state: str
    alt_text_issue: Optional[RemediationIssue] = None


def _file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _descriptor_sha256(descriptor: int) -> str:
    """Hash one retained file identity without reopening its pathname."""
    duplicate = os.dup(descriptor)
    try:
        os.lseek(duplicate, 0, os.SEEK_SET)
        digest = hashlib.sha256()
        while chunk := os.read(duplicate, 1024 * 1024):
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(duplicate)


def _saved_embedded_occurrence(path: str | Path, pending: Any) -> Dict[str, Any]:
    """Resolve the exact occurrence identity from the serialized PDF bytes."""
    with fitz.open(str(path)) as document:
        occurrences = _displayed_image_occurrences(
            document[int(pending.page_number) - 1], int(pending.page_number)
        )
        matches = [
            occurrence
            for occurrence in occurrences
            if occurrence["image_index"] == int(pending.image_index)
            and occurrence["occurrence_ordinal"] == int(pending.occurrence_ordinal)
            and all(
                abs(float(left) - float(right)) <= 1e-6
                for left, right in zip(occurrence["bbox"], pending.bbox)
            )
        ]
        if len(matches) != 1:
            raise ValueError("saved occurrence identity is unavailable")
        occurrence = matches[0]
        image = document.extract_image(int(occurrence["image_xref"])).get("image")
        if not isinstance(image, bytes) or hashlib.sha256(image).hexdigest() != str(
            pending.image_stream_sha256
        ):
            raise ValueError("saved occurrence image digest changed")
        return occurrence


def _saved_scanned_occurrence(path: str | Path, pending: Any) -> Dict[str, Any]:
    """Resolve the serialized source image used by one scanned-region locator."""
    locator = pending.locator
    with fitz.open(str(path)) as document:
        infos = list(document[int(locator.page_number) - 1].get_image_info(xrefs=True))
        matching_xrefs = []
        for image_index, info in enumerate(infos):
            try:
                image_xref = int(info.get("xref") or 0)
                image = document.extract_image(image_xref).get("image")
            except Exception:
                continue
            if (
                image_index == int(locator.image_index)
                and isinstance(image, bytes)
                and hashlib.sha256(image).hexdigest() == locator.source_sha256
                and all(
                    abs(float(left) - float(right)) <= 1e-6
                    for left, right in zip(info.get("bbox", ()), pending.parent_bbox)
                )
            ):
                matching_xrefs.append(image_xref)
        if len(matching_xrefs) != 1:
            raise ValueError("saved scanned-region source identity is unavailable")
        occurrences = _displayed_image_occurrences(
            document[int(locator.page_number) - 1], int(locator.page_number)
        )
        matches = [
            occurrence
            for occurrence in occurrences
            if occurrence["image_xref"] == matching_xrefs[0]
            and occurrence["image_index"] == int(locator.image_index)
            and occurrence["occurrence_ordinal"] == int(locator.occurrence_ordinal)
            and all(
                abs(float(left) - float(right)) <= 1e-6
                for left, right in zip(occurrence["bbox"], pending.parent_bbox)
            )
        ]
        if len(matches) != 1:
            raise ValueError("saved scanned-region occurrence is unavailable")
        return matches[0]


def _visual_equation_contract_parts(
    path: str | Path, pending: Any, association: Any
) -> tuple[MathMLExpressionV1, Any, Any, str]:
    """Build shared semantic, locator, and saved evidence from reopened bytes."""
    semantic = MathMLExpressionV1(
        semantic_kind="mathml_expression_v1",
        mathml=str(pending.mathml_string),
        alt_text=str(pending.alt_text),
        mathml_sha256=hashlib.sha256(
            str(pending.mathml_string).encode("utf-8")
        ).hexdigest(),
    )
    saved_file_sha256 = _file_sha256(path)
    alt_text_sha256 = hashlib.sha256(str(pending.alt_text).encode("utf-8")).hexdigest()

    if isinstance(pending, PendingScannedRegionAssociation):
        saved_occurrence = _saved_scanned_occurrence(path, pending)
        locator = FrozenPageRasterRegionLocator.model_validate(
            pending.locator.model_dump(mode="json")
        )
        saved = ScannedRegionFormulaSavedEvidenceV1(
            evidence_kind="scanned_region_formula_saved_v1",
            passed=True,
            saved_file_sha256=saved_file_sha256,
            page_number=int(association.page_number),
            image_xref=int(saved_occurrence["image_xref"]),
            resource_name=str(association.resource_name),
            struct_parent=int(association.struct_parent),
            mcid=int(association.mcid),
            mathml_sha256=str(association.mathml_sha256),
            alt_text_sha256=alt_text_sha256,
            image_stream_sha256=str(pending.locator.source_sha256),
            formula_bbox=tuple(association.formula_bbox),
            render_signatures=tuple(association.render_signatures),
            ocr_resource_name=str(association.ocr_resource_name),
            ocr_struct_parent=int(association.ocr_struct_parent),
            ocr_group_owners=tuple(association.ocr_group_owners),
            ocr_before_mcids=tuple(association.ocr_before_mcids),
            ocr_after_mcids=tuple(association.ocr_after_mcids),
            ocr_payload_sha256=str(association.ocr_payload_sha256),
            ocr_font_sha256=str(association.ocr_font_sha256),
            page_text_sha256=str(association.page_text_sha256),
        )
        normalized_source_sha256 = str(pending.normalized_crop_sha256)
    else:
        occurrence = _saved_embedded_occurrence(path, pending)
        locator = EmbeddedImageOccurrenceLocator(
            source_kind="embedded_image_occurrence",
            page_number=int(occurrence["page_number"]),
            image_xref=int(occurrence["image_xref"]),
            image_index=int(occurrence["image_index"]),
            occurrence_ordinal=int(occurrence["occurrence_ordinal"]),
            bbox=tuple(occurrence["bbox"]),
            image_stream_sha256=str(pending.image_stream_sha256),
            occurrence_id=str(occurrence["occurrence_id"]),
        )
        saved = StandaloneFormulaSavedEvidenceV1(
            evidence_kind="standalone_formula_saved_v1",
            passed=True,
            saved_file_sha256=saved_file_sha256,
            page_number=int(occurrence["page_number"]),
            image_xref=int(occurrence["image_xref"]),
            occurrence_ordinal=int(occurrence["occurrence_ordinal"]),
            struct_parent=int(association.struct_parent),
            mcid=int(association.mcid),
            mathml_sha256=str(association.mathml_sha256),
            alt_text_sha256=alt_text_sha256,
            image_stream_sha256=str(pending.image_stream_sha256),
        )
        normalized_source_sha256 = str(pending.verification_evidence.source_sha256)
    return semantic, locator, saved, normalized_source_sha256


def _printed_equation_contract(
    path: str | Path, pending: Any, association: Any
) -> PrintedEquationContract:
    """Build a printed contract from bytes that passed reverse verification."""
    consensus_evidence = getattr(pending, "consensus_evidence", None)
    if consensus_evidence is None:
        raise ValueError("printed equation lacks its second-reading agreement")
    semantic, locator, saved, normalized_source_sha256 = (
        _visual_equation_contract_parts(path, pending, association)
    )
    consensus = PrintedEquationConsensusEvidenceV1(
        evidence_kind="printed_equation_consensus_v1",
        **asdict(consensus_evidence),
    )
    if isinstance(pending.verification_evidence, PrintedEquationConsensusEvidence):
        verification_evidence: tuple[Any, ...] = (consensus, saved)
    else:
        roundtrip = PrintedEquationRoundtripEvidenceV1(
            evidence_kind="printed_equation_roundtrip_v1",
            **asdict(pending.verification_evidence),
        )
        verification_evidence = (roundtrip, consensus, saved)

    specialist_material = {
        "contract_kind": "printed_equation",
        "locator": locator,
        "semantic_output": semantic,
        "normalized_source_sha256": normalized_source_sha256,
    }
    specialist_sha256 = canonical_sha256(specialist_material)
    contract_material = {
        **specialist_material,
        "verification_evidence": verification_evidence,
        "specialist_sha256": specialist_sha256,
    }
    return PrintedEquationContract(
        **contract_material,
        contract_sha256=canonical_sha256(contract_material),
    )


def _handwritten_equation_contract(
    path: str | Path, pending: Any, association: Any
) -> HandwrittenEquationContract:
    """Build an HMER contract from bytes that passed reverse verification."""
    semantic, locator, saved, normalized_source_sha256 = (
        _visual_equation_contract_parts(path, pending, association)
    )
    consensus = HandwrittenEquationConsensusEvidenceV1(
        evidence_kind="handwritten_equation_consensus_v1",
        **asdict(pending.verification_evidence),
    )
    specialist_material = {
        "contract_kind": "handwritten_equation",
        "locator": locator,
        "semantic_output": semantic,
        "normalized_source_sha256": normalized_source_sha256,
    }
    specialist_sha256 = canonical_sha256(specialist_material)
    contract_material = {
        **specialist_material,
        "verification_evidence": (consensus, saved),
        "specialist_sha256": specialist_sha256,
    }
    return HandwrittenEquationContract(
        **contract_material,
        contract_sha256=canonical_sha256(contract_material),
    )


def _visual_equation_contract(
    path: str | Path, pending: Any, association: Any
) -> PrintedEquationContract | HandwrittenEquationContract:
    """Dispatch contract construction from the exact staged verifier evidence."""
    if isinstance(
        pending.verification_evidence, HandwrittenEquationVerificationEvidence
    ):
        return _handwritten_equation_contract(path, pending, association)
    return _printed_equation_contract(path, pending, association)


_ALLOWED_PYMUPDF_HTML_TAGS = frozenset(
    {
        "a",
        "b",
        "br",
        "div",
        "em",
        "i",
        "img",
        "p",
        "span",
        "strong",
        "sub",
        "sup",
    }
)
_BLOCKED_PYMUPDF_HTML_CONTAINER_TAGS = frozenset(
    {"script", "style", "iframe", "object"}
)
_BLOCKED_PYMUPDF_HTML_VOID_TAGS = frozenset({"embed", "meta", "link"})
_VOID_PYMUPDF_HTML_TAGS = frozenset({"br", "img"})
_PAGE_ID_RE = re.compile(r"page[0-9]+\Z")
_IMAGE_DATA_RE = re.compile(
    r"data:image/(?P<format>png|jpeg);base64,(?P<payload>.*)\Z",
    re.IGNORECASE | re.DOTALL,
)
_BASE64_RE = re.compile(r"[A-Za-z0-9+/]+={0,2}\Z")
_BASE64_DECODE_ERRORS = (binascii.Error, ValueError)
_MAX_IMAGE_DATA_BYTES = 10 * 1024 * 1024
_MAX_IMAGE_WIDTH = 10_000
_MAX_IMAGE_HEIGHT = 10_000
_MAX_IMAGE_PIXELS = 25_000_000
_MAX_PDF_CANDIDATE_BYTES = 100 * 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PUBLICATION_DIR_FD_FUNCTIONS = {
    name: getattr(os, name, None)
    for name in ("open", "mkdir", "rename", "stat", "unlink", "rmdir")
}


def _is_complete_png_file(image_bytes: bytes) -> bool:
    """Require valid PNG chunk framing ending at a zero-length IEND."""
    if not image_bytes.startswith(_PNG_SIGNATURE):
        return False

    offset = len(_PNG_SIGNATURE)
    while offset < len(image_bytes):
        if len(image_bytes) - offset < 12:
            return False

        chunk_length = int.from_bytes(image_bytes[offset : offset + 4], "big")
        chunk_type = image_bytes[offset + 4 : offset + 8]
        chunk_end = offset + 12 + chunk_length
        if chunk_end > len(image_bytes):
            return False
        if chunk_type == b"IEND":
            return chunk_length == 0 and chunk_end == len(image_bytes)
        offset = chunk_end

    return False


def _is_complete_jpeg_file(image_bytes: bytes) -> bool:
    """Require a framed JPEG whose first real EOI marker is at exact EOF."""
    if (
        len(image_bytes) < 4
        or len(image_bytes) > _MAX_IMAGE_DATA_BYTES
        or image_bytes[:2] != b"\xff\xd8"
    ):
        return False

    offset = 2
    in_entropy_data = False
    while offset < len(image_bytes):
        marker_from_entropy = in_entropy_data
        if in_entropy_data:
            while offset < len(image_bytes) and image_bytes[offset] != 0xFF:
                offset += 1
            if offset == len(image_bytes):
                return False
        elif image_bytes[offset] != 0xFF:
            return False

        while offset < len(image_bytes) and image_bytes[offset] == 0xFF:
            offset += 1
        if offset == len(image_bytes):
            return False

        marker = image_bytes[offset]
        offset += 1
        if marker_from_entropy and (marker == 0x00 or 0xD0 <= marker <= 0xD7):
            continue
        if marker == 0x00 or marker == 0xD8:
            return False
        if marker == 0xD9:
            return offset == len(image_bytes)
        if 0xD0 <= marker <= 0xD7:
            return False
        if marker == 0x01:
            in_entropy_data = marker_from_entropy
            continue

        if offset + 2 > len(image_bytes):
            return False
        segment_length = int.from_bytes(image_bytes[offset : offset + 2], "big")
        if segment_length < 2:
            return False
        segment_end = offset + segment_length
        if segment_end > len(image_bytes):
            return False

        offset = segment_end
        in_entropy_data = marker == 0xDA

    return False


def _has_safe_image_dimensions(image: Image.Image) -> bool:
    """Return whether an opened image fits every configured dimension bound."""
    width, height = image.size
    return (
        width > 0
        and height > 0
        and width <= _MAX_IMAGE_WIDTH
        and height <= _MAX_IMAGE_HEIGHT
        and width * height <= _MAX_IMAGE_PIXELS
    )


def _is_verified_image(image_bytes: bytes, declared_format: str) -> bool:
    """Decode and structurally verify a bounded PNG or JPEG payload."""
    expected_format = {"png": "PNG", "jpeg": "JPEG"}[declared_format]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(image_bytes)) as image:
                if image.format != expected_format or not _has_safe_image_dimensions(
                    image
                ):
                    return False
                image.verify()

            with Image.open(BytesIO(image_bytes)) as image:
                if image.format != expected_format or not _has_safe_image_dimensions(
                    image
                ):
                    return False
                image.load()
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        EOFError,
        OSError,
        SyntaxError,
        ValueError,
    ):
        return False

    if declared_format == "png":
        return _is_complete_png_file(image_bytes)
    return _is_complete_jpeg_file(image_bytes)


def _embedded_image_data_url(document: Any, xref: int) -> Optional[str]:
    """Return a data URL for an image resource, or None when it cannot carry one.

    Only PNG and JPEG payloads that pass the same bounded structural
    verification the page-fragment sanitizer applies are embedded, so the
    appended image sequence never carries a picture the text fragment would
    have rejected.
    """
    try:
        extracted = document.extract_image(xref)
    except Exception:
        return None
    if not isinstance(extracted, dict):
        return None
    image_bytes = extracted.get("image")
    extension = str(extracted.get("ext", "")).lower()
    if extension not in ("png", "jpeg"):
        return None
    if not isinstance(image_bytes, (bytes, bytearray)):
        return None
    image_bytes = bytes(image_bytes)
    if len(image_bytes) > _MAX_IMAGE_DATA_BYTES:
        return None
    if not _is_verified_image(image_bytes, extension):
        return None
    payload = base64.b64encode(image_bytes).decode("ascii")
    return f"data:image/{extension};base64,{payload}"


def _normalize_untrusted_html_text(value: Any) -> str:
    """Replace characters that cannot safely occur in UTF-8 HTML."""
    return "".join(
        "\ufffd" if char == "\x00" or 0xD800 <= ord(char) <= 0xDFFF else char
        for char in str(value)
    )


def _escape_html_interpolation(value: Any, *, quote: bool) -> str:
    """Normalize untrusted text to valid UTF-8, then escape it for HTML."""
    return html.escape(_normalize_untrusted_html_text(value), quote=quote)


def _safe_fragment_href(value: str) -> Optional[str]:
    """Return a canonical passive link target, or None for unsafe input."""
    if not value or "\\" in value:
        return None
    if any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return None
    if value.startswith("#"):
        return value

    try:
        parsed = urlsplit(value)
        scheme = parsed.scheme.lower()
        if scheme in {"http", "https"}:
            if not value[len(parsed.scheme) :].startswith("://") or not parsed.hostname:
                return None
        elif scheme == "mailto":
            if not parsed.path:
                return None
        else:
            return None
    except ValueError:
        return None

    return scheme + value[len(parsed.scheme) :]


def _safe_image_data_source(value: str) -> Optional[str]:
    """Return a canonical PNG/JPEG data URL after strict base64 validation."""
    match = _IMAGE_DATA_RE.fullmatch(value)
    if not match:
        return None

    raw_payload = match.group("payload")
    max_encoded_length = 4 * ((_MAX_IMAGE_DATA_BYTES + 2) // 3)
    max_raw_payload_length = max_encoded_length + 2 * ((max_encoded_length + 75) // 76)
    if len(raw_payload) > max_raw_payload_length:
        return None

    payload = "".join(raw_payload.split())
    if not _BASE64_RE.fullmatch(payload) or len(payload) % 4:
        return None
    if len(payload) > max_encoded_length:
        return None

    try:
        decoded = base64.b64decode(payload, validate=True)
    except _BASE64_DECODE_ERRORS:
        return None
    if not decoded or len(decoded) > _MAX_IMAGE_DATA_BYTES:
        return None

    image_format = match.group("format").lower()
    if not _is_verified_image(decoded, image_format):
        return None

    canonical_payload = base64.b64encode(decoded).decode("ascii")
    return f"data:image/{image_format};base64,{canonical_payload}"


class _PyMuPdfHtmlFragmentSanitizer(HTMLParser):
    """Rebuild a PyMuPDF fragment from a small passive HTML allowlist."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._output: List[str] = []
        self._open_tags: List[str] = []
        self._blocked_tags: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if self._blocked_tags:
            if tag in _BLOCKED_PYMUPDF_HTML_CONTAINER_TAGS:
                self._blocked_tags.append(tag)
            return
        if tag in _BLOCKED_PYMUPDF_HTML_CONTAINER_TAGS:
            self._blocked_tags.append(tag)
            return
        if tag in _BLOCKED_PYMUPDF_HTML_VOID_TAGS:
            return
        if tag not in _ALLOWED_PYMUPDF_HTML_TAGS:
            return

        source_attributes: Dict[str, str] = {}
        for name, value in attrs:
            normalized_name = name.lower()
            if normalized_name not in source_attributes and value is not None:
                source_attributes[normalized_name] = _normalize_untrusted_html_text(
                    value
                )

        safe_attributes: Dict[str, str] = {}
        element_id = source_attributes.get("id")
        if element_id is not None and _PAGE_ID_RE.fullmatch(element_id):
            safe_attributes["id"] = element_id

        if tag == "a" and "href" in source_attributes:
            href = _safe_fragment_href(source_attributes["href"])
            if href is not None:
                safe_attributes["href"] = href

        if tag == "img":
            if "src" in source_attributes:
                src = _safe_image_data_source(source_attributes["src"])
                if src is not None:
                    safe_attributes["src"] = src
            for name in ("alt", "title"):
                if name in source_attributes:
                    safe_attributes[name] = source_attributes[name]

        attribute_order = (
            ("id", "href")
            if tag == "a"
            else ("id", "src", "alt", "title") if tag == "img" else ("id",)
        )
        rendered_attributes = "".join(
            f' {name}="{html.escape(safe_attributes[name], quote=True)}"'
            for name in attribute_order
            if name in safe_attributes
        )
        self._output.append(f"<{tag}{rendered_attributes}>")
        if tag not in _VOID_PYMUPDF_HTML_TAGS:
            self._open_tags.append(tag)

    def handle_startendtag(
        self, tag: str, attrs: List[tuple[str, Optional[str]]]
    ) -> None:
        if self._blocked_tags or tag.lower() in (
            _BLOCKED_PYMUPDF_HTML_CONTAINER_TAGS | _BLOCKED_PYMUPDF_HTML_VOID_TAGS
        ):
            return
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._blocked_tags:
            if tag in self._blocked_tags:
                blocked_index = (
                    len(self._blocked_tags) - 1 - self._blocked_tags[::-1].index(tag)
                )
                del self._blocked_tags[blocked_index:]
            return
        if tag in _VOID_PYMUPDF_HTML_TAGS or tag not in self._open_tags:
            return

        open_index = len(self._open_tags) - 1 - self._open_tags[::-1].index(tag)
        for open_tag in reversed(self._open_tags[open_index:]):
            self._output.append(f"</{open_tag}>")
        del self._open_tags[open_index:]

    def handle_data(self, data: str) -> None:
        if not self._blocked_tags:
            self._output.append(
                html.escape(_normalize_untrusted_html_text(data), quote=False)
            )

    def sanitized_html(self) -> str:
        for tag in reversed(self._open_tags):
            self._output.append(f"</{tag}>")
        self._open_tags.clear()
        return "".join(self._output)


def _sanitize_pymupdf_html_fragment(fragment: str) -> str:
    """Return canonical passive HTML rebuilt from an untrusted page fragment."""
    normalized = _normalize_untrusted_html_text(fragment)
    sanitizer = _PyMuPdfHtmlFragmentSanitizer()
    try:
        sanitizer.feed(normalized)
        sanitizer.close()
    except Exception:
        return html.escape(normalized, quote=False)
    return sanitizer.sanitized_html()


class PdfRemediator(BaseRemediator):
    """
    Remediator for PDF documents using pikepdf for direct structure manipulation.

    This remediator provides ACTUAL PDF fixes via structure tree manipulation:
    - Add alt text DIRECTLY in PDF (Figure elements with /Alt)
    - Create heading structure tags (H1-H6)
    - Set document language in Catalog (/Lang)
    - Set document title with display preference
    - Refuse table structure writes that lack verified content bindings
    - Create bookmarks from heading structure
    - Generate accessible HTML as fallback for edge cases

    Uses two libraries:
    - pikepdf: For structure tree manipulation (the key for accessibility)
    - PyMuPDF (fitz): For text/image extraction during analysis

    For heavily image-based PDFs (scanned documents), we generate
    an accessible HTML version with OCR text and alt text.

    Usage:
        issues = [{'type': 'heading', 'severity': 'high', ...}]
        remediator = PdfRemediator('document.pdf', issues)
        result = remediator.remediate()
    """

    DOCUMENT_TYPE = "pdf"
    SUPPORTED_EXTENSIONS = [".pdf"]

    AUTO_FIXABLE_CATEGORIES = [
        IssueCategory.LANGUAGE,
        IssueCategory.NAVIGATION,  # Bookmarks
        IssueCategory.STRUCTURE,  # Basic tagging + structure tree creation
        IssueCategory.ALT_TEXT,  # Direct in PDF structure tree
        IssueCategory.HEADING,  # H1-H6 structure tags
        IssueCategory.TITLE,  # Document title in metadata
        IssueCategory.READING_ORDER,  # Heuristic reading order reordering
        IssueCategory.TABLE,  # Verified Table/TR/TH/TD structure tags
        IssueCategory.LIST,  # L/LI/Lbl/LBody structure tags
        IssueCategory.FORM,  # Form field tooltips + tab order
        IssueCategory.LINK,  # Link annotation /Contents + vague text
    ]

    def __init__(
        self,
        file_path: str,
        issues: List[Dict[str, Any]],
        config: Optional[RemediationConfig] = None,
        ai_client: Optional[Any] = None,
        *,
        alt_text_client: Optional[Any] = None,
        secondary_alt_text_client: Optional[Any] = None,
        allow_cross_model_consensus: bool = False,
        font_recovery_manifest: Optional[FontRecoveryManifest] = None,
        semantic_recovery_manifest: Optional[ReviewedSemanticManifest] = None,
    ):
        """Initialize the PDF remediator."""
        if not HAS_PYMUPDF:
            raise ImportError(
                "PyMuPDF (fitz) is required for PDF remediation. "
                "Install with: pip install PyMuPDF"
            )
        if not HAS_PIKEPDF:
            logger.warning(
                "pikepdf not available - PDF structure manipulation disabled. "
                "Install with: pip install pikepdf"
            )
        super().__init__(
            file_path, issues, config, ai_client, alt_text_client=alt_text_client
        )
        self.secondary_alt_text_client = secondary_alt_text_client
        self.allow_cross_model_consensus = bool(allow_cross_model_consensus)
        # Working-copy state: every remediation runs against a staged copy in
        # a private temp directory so no in-place pass (TableTagger flushes,
        # reading-order rewrites) can ever mutate the original bytes.
        # self.file_path stays the immutable original for naming and backup;
        # image-only inputs additionally get an OCR'd searchable working copy
        # so the delivered output keeps a text layer.
        self._work_dir: Optional[str] = None
        self._working_file_path: Optional[str] = None
        self._ocr_applied: bool = False
        # OCR pages need usable recognized text; short direct-text pages
        # must preserve their source text without inventing extra content.
        self._require_output_text_layer: bool = False
        self._direct_text_pages: Dict[int, str] = {}
        self._pdf: Optional[Any] = None  # PyMuPDF document for reading
        self._pikepdf_doc: Optional[Any] = None  # pikepdf document for writing
        self._struct_tree: Optional[PDFStructureTree] = None  # Structure tree helper
        self._structure_modified: bool = False  # Track if we made structure changes
        self._html_output: Optional[str] = None
        self._pending_bookmarks: List[Dict[str, Any]] = (
            []
        )  # Bookmarks to add via pikepdf
        self._confidence = ConfidenceCalculator()
        # Stats from ContentTaggerV2, recorded by _save_document on success;
        # None means the tagger did not run (or fell back to v1/failed).
        self._content_tagger_stats: Optional[Dict[str, int]] = None
        self._pending_image_equations: List[tuple[Any, Any]] = []
        self._verified_image_equations: List[tuple[Any, Any, Any]] = []
        # Equation-claimed image draws keyed by displayed-occurrence identity.
        self._equation_holds: Dict[tuple[Any, ...], _EquationOccurrenceHold] = {}
        # Exact identity of a final PDF published by this remediator instance.
        # Cleanup must never infer ownership merely from the deterministic name.
        self._published_output_binding: Optional[tuple[str, int, int, str]] = None
        # Internal reviewed recovery only. The ordinary upload/API path must
        # never infer a mapping or treat a supplied label as source evidence.
        self._font_recovery_manifest = font_recovery_manifest
        self._font_recovery_evidence: Optional[VerifiedFontRecoveryResult] = None
        self._semantic_recovery_manifest = semantic_recovery_manifest
        self._semantic_recovery_evidence: Optional[ReviewedSemanticResult] = None

        # WCAG criteria mapping per issue category
        self._wcag_map: Dict[IssueCategory, str] = {
            IssueCategory.LANGUAGE: "3.1.1",
            IssueCategory.TITLE: "2.4.2",
            IssueCategory.STRUCTURE: "4.1.2",
            IssueCategory.ALT_TEXT: "1.1.1",
            IssueCategory.HEADING: "1.3.1",
            IssueCategory.NAVIGATION: "2.4.5",
            IssueCategory.READING_ORDER: "1.3.2",
            IssueCategory.TABLE: "1.3.1",
            IssueCategory.LIST: "1.3.1",
            IssueCategory.FORM: "4.1.2",
            IssueCategory.LINK: "2.4.4",
        }

    # ------------------------------------------------------------------
    # Two-phase remediation override
    # ------------------------------------------------------------------

    def remediate(self) -> "RemediationResult":
        """Execute two-phase remediation.

        Phase 1 — Document-level passes, ordered by dependency so that
        early passes (e.g. structure tree creation) set up the context
        that later passes (e.g. heading tags, table tags) rely on.

        Phase 2 — Content marking (ContentTagger v2) and finalization
        (contrast reporting, save, verify).
        """

        # Ownership is scoped to this invocation; a deterministic destination
        # left by an earlier call is caller-owned input, not cleanup material.
        self._published_output_binding = None
        try:
            logger.info("Starting two-phase remediation of %s", self.file_path)
            if self.config.use_supplied_fixes and any(
                issue.category
                not in {
                    IssueCategory.ALT_TEXT,
                    IssueCategory.LINK,
                    IssueCategory.READING_ORDER,
                }
                and not (
                    issue.category == IssueCategory.STRUCTURE
                    and issue.metadata.get("issue_type") == "missing_document_root"
                )
                for issue in self.issues
            ):
                for issue in self.issues:
                    self._add_manual_issue(
                        issue,
                        reason="Reviewed PDF replay does not support this change set.",
                        recommendation="Apply the reviewed changes in the source document or a PDF editor and rescan.",
                    )
                self.result.complete()
                return self.result

            # Table safety must be decided from the untouched input. Cache the
            # read-only document-wide outcome before backup creation, document
            # loading, or any non-table mutation.
            if any(issue.category == IssueCategory.TABLE for issue in self.issues):
                self._prepare_table_fixes()
                if self._table_batch_is_too_complex():
                    self._complete_table_complexity_refusal()
                    logger.info(
                        "Remediation refused before backup or document load: %s",
                        TABLE_STRUCTURE_TOO_COMPLEX,
                    )
                    return self.result

            # Create backup if configured
            if self.config.create_backup and not self._has_only_table_issues():
                self.result.backup_path = self._create_backup()

            # Stage a private working copy (and OCR it if the input is
            # image-only) so every in-place pass mutates the copy, never
            # the original. Fails closed on signed input or OCR failure.
            self._stage_working_copy()

            # Untagged sources bypass marked-content decoding during their
            # initial scan. Check the staged text with the strict verifier's
            # decoder before spending provider calls on an unverifiable PDF.
            from .pdf_text_mapping import require_decodable_pdf_text

            require_decodable_pdf_text(self._working_file_path or self.file_path)

            # Load the document
            document = self._load_document()

            if self.config.use_supplied_fixes and self._generated_structure:
                raise ValueError("reviewed_pdf_requires_existing_tagged_source")

            if self._semantic_recovery_evidence is not None:
                return self._complete_reviewed_recovery(document)

            # Group issues by category for efficient batch dispatch
            issues_by_category: Dict[IssueCategory, List[RemediationIssue]] = {}
            for issue in self.issues:
                issues_by_category.setdefault(issue.category, []).append(issue)

            # Also group STRUCTURE issues by specialist-relevant issue_type
            specialist_structure_types = {
                "missing_role_map": "role_mapping",
                "incomplete_role_map": "role_mapping",
                "missing_tounicode": "font_unicode",
                **{issue_type: "math" for issue_type in MATH_SPECIALIST_ISSUE_TYPES},
            }
            specialist_issues: Dict[str, List[RemediationIssue]] = {}
            core_structure_issues: List[RemediationIssue] = []
            for issue in issues_by_category.get(IssueCategory.STRUCTURE, []):
                itype = issue.metadata.get("issue_type", "")
                if itype in specialist_structure_types:
                    bucket = specialist_structure_types[itype]
                    specialist_issues.setdefault(bucket, []).append(issue)
                else:
                    core_structure_issues.append(issue)

            # ============================================================
            # Phase 1 — Document-level passes (ordered by dependency)
            # ============================================================

            # 1. Language
            for issue in issues_by_category.get(IssueCategory.LANGUAGE, []):
                try:
                    self._process_issue(issue, document)
                except Exception as e:
                    logger.error("Error processing LANGUAGE issue %s: %s", issue.id, e)
                    self.result.failed_issues.append(
                        {
                            "issue_id": issue.id,
                            "description": issue.description,
                            "error": str(e),
                        }
                    )
                    self.result.failed_count += 1

            # 2. Title
            for issue in issues_by_category.get(IssueCategory.TITLE, []):
                try:
                    self._process_issue(issue, document)
                except Exception as e:
                    logger.error("Error processing TITLE issue %s: %s", issue.id, e)
                    self.result.failed_issues.append(
                        {
                            "issue_id": issue.id,
                            "description": issue.description,
                            "error": str(e),
                        }
                    )
                    self.result.failed_count += 1

            # 3. Structure completeness (core structure — not specialist types)
            for issue in core_structure_issues:
                try:
                    self._process_issue(issue, document)
                except Exception as e:
                    logger.error("Error processing STRUCTURE issue %s: %s", issue.id, e)
                    self.result.failed_issues.append(
                        {
                            "issue_id": issue.id,
                            "description": issue.description,
                            "error": str(e),
                        }
                    )
                    self.result.failed_count += 1

            # 4. Headings
            for issue in issues_by_category.get(IssueCategory.HEADING, []):
                try:
                    self._process_issue(issue, document)
                except Exception as e:
                    logger.error("Error processing HEADING issue %s: %s", issue.id, e)
                    self.result.failed_issues.append(
                        {
                            "issue_id": issue.id,
                            "description": issue.description,
                            "error": str(e),
                        }
                    )
                    self.result.failed_count += 1

            # 5. Navigation / Bookmarks
            for issue in issues_by_category.get(IssueCategory.NAVIGATION, []):
                try:
                    self._process_issue(issue, document)
                except Exception as e:
                    logger.error(
                        "Error processing NAVIGATION issue %s: %s", issue.id, e
                    )
                    self.result.failed_issues.append(
                        {
                            "issue_id": issue.id,
                            "description": issue.description,
                            "error": str(e),
                        }
                    )
                    self.result.failed_count += 1

            # 6. Role Mapping (specialist)
            if specialist_issues.get("role_mapping"):
                self._run_specialist(
                    "role_mapping", specialist_issues["role_mapping"], document
                )

            # 7. Lists
            for issue in issues_by_category.get(IssueCategory.LIST, []):
                try:
                    self._process_issue(issue, document)
                except Exception as e:
                    logger.error("Error processing LIST issue %s: %s", issue.id, e)
                    self.result.failed_issues.append(
                        {
                            "issue_id": issue.id,
                            "description": issue.description,
                            "error": str(e),
                        }
                    )
                    self.result.failed_count += 1

            # 8. Forms (specialist)
            if issues_by_category.get(IssueCategory.FORM):
                self._run_specialist(
                    "form", issues_by_category[IssueCategory.FORM], document
                )

            # 9. Links (specialist)
            if issues_by_category.get(IssueCategory.LINK):
                self._run_specialist(
                    "link", issues_by_category[IssueCategory.LINK], document
                )

            # 10. Math (specialist)
            if specialist_issues.get("math"):
                self._run_specialist("math", specialist_issues["math"], document)

            # 11. Font/Unicode (specialist)
            if specialist_issues.get("font_unicode"):
                self._run_specialist(
                    "font_unicode", specialist_issues["font_unicode"], document
                )

            # 12. Reading order
            for issue in issues_by_category.get(IssueCategory.READING_ORDER, []):
                try:
                    self._process_issue(issue, document)
                except Exception as e:
                    logger.error(
                        "Error processing READING_ORDER issue %s: %s", issue.id, e
                    )
                    self.result.failed_issues.append(
                        {
                            "issue_id": issue.id,
                            "description": issue.description,
                            "error": str(e),
                        }
                    )
                    self.result.failed_count += 1

            # 13. Alt text (vision AI — runs last because it may use AI)
            for issue in issues_by_category.get(IssueCategory.ALT_TEXT, []):
                try:
                    self._process_issue(issue, document)
                except Exception as e:
                    logger.error("Error processing ALT_TEXT issue %s: %s", issue.id, e)
                    self.result.failed_issues.append(
                        {
                            "issue_id": issue.id,
                            "description": issue.description,
                            "error": str(e),
                        }
                    )
                    self.result.failed_count += 1

            # 14. Tables run last so the retained rollback snapshot contains
            # every non-table change if final saved-file verification fails.
            for issue in issues_by_category.get(IssueCategory.TABLE, []):
                try:
                    self._process_issue(issue, document)
                except Exception as e:
                    logger.error("Error processing TABLE issue %s: %s", issue.id, e)
                    self.result.failed_issues.append(
                        {
                            "issue_id": issue.id,
                            "description": issue.description,
                            "error": str(e),
                        }
                    )
                    self.result.failed_count += 1

            # ============================================================
            # Phase 2 — Content marking and finalization
            # ============================================================

            # A table-only refusal is a true no-op: do not let final-save or
            # fallback paths create an output that implies remediation.
            if self._is_table_only_manual_noop():
                self._discard_failed_table_output(self._get_output_path())
                self._close_documents_without_save(document)
                self._calculate_scores()
                self.result.complete()
                logger.info("Table-only remediation refused without modifying the PDF")
                return self.result

            # ContentTagger v2 handles content marking, ParentTree,
            # Document root, and PDF/UA identifier — always run it.
            self._structure_modified = True

            # 15. ContentTagger v2 runs inside _save_document()
            # 16. Contrast (report-only — produces manual issues)
            contrast_issues = issues_by_category.get(IssueCategory.CONTRAST, [])
            if contrast_issues:
                try:
                    flagger = ContrastFlagger()
                    guidances = flagger.flag(contrast_issues)
                    for guidance in guidances:
                        # Find the original issue to pass to _add_manual_issue
                        original = next(
                            (i for i in contrast_issues if i.id == guidance.issue_id),
                            None,
                        )
                        if original:
                            self._add_manual_issue(
                                original,
                                reason=guidance.guidance,
                                recommendation=(
                                    "Adjust foreground/background colors to achieve a "
                                    f"contrast ratio of at least {guidance.required_ratio:.1f}:1."
                                ),
                            )
                except Exception as e:
                    logger.warning("ContrastFlagger failed (non-fatal): %s", e)

            # No scanner finding may disappear merely because a new or
            # unsupported category lacks an explicit dispatch loop above.
            self._account_for_unprocessed_issues()

            # 17. Save + verify
            output_path = self._save_document(document)
            self.result.output_file = output_path

            self._reconcile_verified_image_equations()

            # ContentTagger v2 (inside _save_document) fixes the document-
            # level structure issues Phase 1 had to file as manual; move
            # them to the fixed bucket based on what the tagger reported.
            if output_path:
                self._reconcile_content_tagger_fixes()

            if self.config.verify_fixes and output_path:
                self._verify_fixes(output_path)

            # Last gate before success is reported: review-gated content that
            # reached the saved file must still be backed by its gated fix.
            self._require_review_gated_fixes_survive()

            self._calculate_scores()
            self.result.complete()

            logger.info(
                "Two-phase remediation complete: %d fixed, %d manual, %d failed",
                self.result.fixed_count,
                self.result.manual_count,
                self.result.failed_count,
            )

        except Exception as e:
            from .score_measurement import MeasurementError

            if isinstance(e, MeasurementError):
                self.result.score_verification_reason = e.code
                self._account_for_unprocessed_issues()
            logger.error("Remediation failed: %s", e)
            if any(issue.category == IssueCategory.TABLE for issue in self.issues):
                if getattr(self, "_pre_table_pikepdf_doc", None) is not None:
                    self._rollback_provisional_table_fixes()
                self._discard_failed_table_output(self._get_output_path())
            if isinstance(e, ReviewGatedContentError) or getattr(
                self, "_verified_image_equations", None
            ):
                # Review-gated content was written into the published file.
                # With the run failed nothing vouches for it, so it must not
                # stay at the destination.
                self._quarantine_failed_output(
                    self._get_output_path(), "review-gated visual content"
                )
            self.result.success = False
            self.result.error_message = str(e)
            self.result.close_output_claim()
            self.result.complete()
        finally:
            self._cleanup_working_copy()

        return self.result

    def _require_review_gated_fixes_survive(self) -> None:
        """Fail closed unless every written gated association keeps its gated fix.

        Each association in ``_verified_image_equations`` is already inside the
        saved PDF. It must still have a fixed issue with a review-gated source
        kind that passed verification and, when saved-file verification is on,
        carries that verification's receipt. A rescan that demoted the equation
        fix, a skipped reconcile, or an unavailable rescan all leave the PDF
        holding gated content that nothing vouches for. Raising routes the run
        through the exception branch of ``remediate``, which reports failure,
        closes the output claim and quarantines the published file.
        """
        written = getattr(self, "_verified_image_equations", None) or []
        if not written:
            return
        from .image_equation_gate import REVIEW_GATED_VISUAL_SOURCE_KINDS

        backed = {
            fixed.issue_id: fixed
            for fixed in self.result.fixed_issues
            if fixed.source_kind in REVIEW_GATED_VISUAL_SOURCE_KINDS
            and fixed.verification_passed is True
        }
        unbacked = 0
        for entry in written:
            fixed = backed.get(entry[0].id)
            receipt = fixed.saved_file_verification if fixed is not None else None
            if fixed is None or (
                self.config.verify_fixes
                and not (
                    isinstance(receipt, dict)
                    and receipt.get("method_version") == _SAVED_FILE_RECEIPT_METHOD
                    and receipt.get("issue_id") == fixed.issue_id
                )
            ):
                unbacked += 1
        if unbacked:
            raise ReviewGatedContentError(
                "Review-gated visual content was written to the output without a "
                f"verified review-gated fix for {unbacked} image(s)"
            )

    def _complete_reviewed_recovery(self, document: Any) -> "RemediationResult":
        """Verify the exact reviewed candidate without heuristic retagging.

        A complete manifest supplies source-bound text/image coverage and tag
        order. It does not waive the saved scanner/validator comparison or
        constitute practitioner approval. Unsupported findings stay manual.
        """
        if not self.config.verify_fixes:
            raise ValueError("Reviewed PDF recovery requires saved verification")
        supported = {
            IssueCategory.LANGUAGE,
            IssueCategory.TITLE,
            IssueCategory.STRUCTURE,
            IssueCategory.HEADING,
            IssueCategory.NAVIGATION,
            IssueCategory.READING_ORDER,
            IssueCategory.LIST,
            IssueCategory.ALT_TEXT,
        }
        assert self._semantic_recovery_evidence is not None
        for issue in self.issues:
            if issue.category in supported:
                self._add_fixed_issue(
                    issue,
                    fixed_content="Source-bound Unicode and semantic recovery candidate",
                    fix_method="reviewed_recovery",
                    needs_review=True,
                    notes="Assistant/operator source inspection; independent accessibility review remains pending.",
                )
            else:
                self._add_manual_issue(
                    issue,
                    reason="This finding is outside the reviewed recovery scope.",
                    recommendation="Review the saved candidate for this finding.",
                )
        output_path = self._save_document(document)
        self.result.output_file = output_path
        self._verify_fixes(output_path)
        self._calculate_scores()
        if not self.result.verification_passed:
            self.result.success = False
            self.result.error_message = "Reviewed recovery output verification failed"
        self.result.complete()
        return self.result

    def _account_for_unprocessed_issues(self) -> None:
        """Move every unaccounted input issue into the manual bucket."""
        accounted: Counter[str] = Counter(
            issue.issue_id for issue in self.result.fixed_issues
        )
        accounted.update(issue.issue_id for issue in self.result.manual_issues)
        accounted.update(
            str(issue.get("issue_id"))
            for issue in self.result.failed_issues
            if issue.get("issue_id") is not None
        )

        for issue in self.issues:
            if accounted[issue.id] > 0:
                accounted[issue.id] -= 1
                continue
            self._add_manual_issue(
                issue,
                reason="unhandled_issue_category",
                recommendation=(
                    "Review this finding manually; automated remediation does not "
                    "yet handle its category."
                ),
            )

    # ------------------------------------------------------------------
    # Specialist module dispatch
    # ------------------------------------------------------------------

    def _run_specialist(self, name: str, issues: List[RemediationIssue], document: Any):
        """Run a specialist module with error isolation.

        Attribute types (from _load_document):
          self._pikepdf_doc -> pikepdf.Pdf  (first arg: pdf)
          self._pdf         -> fitz.Document (second arg: fitz_doc)
        """
        if not self._pikepdf_doc:
            for issue in issues:
                self._add_manual_issue(
                    issue,
                    reason="pikepdf not available for specialist module",
                    recommendation="Install pikepdf for full remediation support",
                )
            return

        try:
            if name == "form":
                specialist = FormFixer(self._pikepdf_doc, self._pdf)
                results = specialist.fix(issues)
                for i, result in enumerate(results):
                    issue = issues[i] if i < len(issues) else None
                    if issue is None:
                        continue
                    if result.success:
                        self._structure_modified = True
                        self._add_fixed_issue(
                            issue,
                            fixed_content=result.description,
                            fix_method="rule",
                            confidence=result.confidence,
                            wcag_criteria=self._wcag_map.get(issue.category),
                            page_number=issue.metadata.get("page_number"),
                        )
                    else:
                        self._add_manual_issue(
                            issue,
                            reason=result.description,
                            recommendation="Manually add form field labels/tooltips",
                        )

            elif name == "link":
                link_specialist = LinkFixer(
                    self._pikepdf_doc, self._pdf, ai_client=self.ai_client
                )
                link_results = link_specialist.fix(issues)
                for i, link_result in enumerate(link_results):
                    issue = issues[i] if i < len(issues) else None
                    if issue is None:
                        continue
                    if link_result.links_fixed:
                        self._structure_modified = True
                    if link_result.success:
                        self._add_fixed_issue(
                            issue,
                            fixed_content=link_result.notes
                            or f"Fixed {link_result.links_fixed} links",
                            fix_method=link_result.fix_method,
                            confidence=0.85,
                            wcag_criteria=self._wcag_map.get(issue.category),
                            page_number=issue.metadata.get("page_number"),
                        )
                    else:
                        self._add_manual_issue(
                            issue,
                            reason=link_result.error
                            or "Could not fix link annotations",
                            recommendation="Manually add descriptive /Contents to link annotations",
                        )

            elif name == "role_mapping":
                specialist = RoleMappingFixer(self._pikepdf_doc, self._pdf)
                results = specialist.fix(issues)
                # RoleMappingFixer returns one summary result for all issues
                if results and results[0].success:
                    self._structure_modified = True
                    for issue in issues:
                        mapped_info = (
                            f"Mapped {results[0].tags_mapped} non-standard tags"
                            if results[0].tags_mapped > 0
                            else "All tags already standard"
                        )
                        self._add_fixed_issue(
                            issue,
                            fixed_content=mapped_info,
                            fix_method="rule",
                            confidence=0.95,
                            wcag_criteria=self._wcag_map.get(issue.category),
                            page_number=issue.metadata.get("page_number"),
                        )
                elif results:
                    for issue in issues:
                        self._add_manual_issue(
                            issue,
                            reason=results[0].error or "Role mapping fix failed",
                            recommendation="Manually add /RoleMap entries for non-standard tags",
                        )
                else:
                    for issue in issues:
                        self._add_manual_issue(
                            issue,
                            reason="RoleMappingFixer returned no results",
                            recommendation="Manually review role mappings",
                        )

            elif name == "font_unicode":
                # Scanner findings aggregate fonts and have no identity binding.
                # Never zip font results to issues or count a no-op as a fix.
                for issue in issues:
                    self._add_manual_issue(
                        issue,
                        reason="Source-bound font mapping review required",
                        recommendation=(
                            "Check the affected glyphs against authoring material. "
                            "Re-export with complete Unicode maps or supply a "
                            "source-bound reviewed recovery plan."
                        ),
                    )

            elif name == "math":
                specialist = MathFixer(
                    self._pikepdf_doc,
                    self._pdf,
                    struct_tree=self._struct_tree,
                    ai_client=None,
                    alt_text_client=self.alt_text_client,
                    secondary_alt_text_client=self.secondary_alt_text_client,
                    allow_cross_model_consensus=self.allow_cross_model_consensus,
                    file_path=self.file_path,
                )
                results = specialist.fix(issues)
                for i, result in enumerate(results):
                    issue = issues[i] if i < len(issues) else None
                    if issue is None:
                        continue
                    if result.pending_association is not None:
                        self._pending_image_equations.append((issue, result))
                        self._hold_equation_occurrence(issue, "pending")
                        self._add_manual_issue(
                            issue,
                            reason="Verified image equation awaits exact content association",
                            recommendation=(
                                "Keep this candidate pending until Formula/MCID/ParentTree "
                                "association is verified."
                            ),
                        )
                        continue
                    # Only an equation the specialist actually recognised holds
                    # the draw. A refusal made before any classification (an
                    # existing owner, an unresolved draw) leaves the generic
                    # alt-text finding for that draw to proceed normally.
                    if result.equation_recognized:
                        self._hold_equation_occurrence(issue, "blocked")
                    if result.success:
                        self._structure_modified = True
                        desc = (
                            result.aria_label
                            or f"Math formula on page {result.page_number}"
                        )
                        self._add_fixed_issue(
                            issue,
                            fixed_content=desc,
                            fix_method="heuristic",
                            confidence=0.80 if result.has_mathml else 0.60,
                            wcag_criteria="1.1.1",
                            page_number=result.page_number,
                        )
                    else:
                        self._add_manual_issue(
                            issue,
                            reason=result.error or "Could not convert math content",
                            recommendation=self._math_manual_recommendation(
                                result.error
                            ),
                        )

            else:
                logger.warning("Unknown specialist module: %s", name)
                for issue in issues:
                    self._add_manual_issue(
                        issue,
                        reason=f"No specialist module for: {name}",
                        recommendation="Review and fix manually",
                    )

        except Exception as e:
            logger.error("Specialist module '%s' failed: %s", name, e, exc_info=True)
            for issue in issues:
                self._add_manual_issue(
                    issue,
                    reason=f"Specialist module '{name}' raised an error: {e}",
                    recommendation="Review and fix manually",
                )

    @staticmethod
    def _math_manual_recommendation(error: Optional[str]) -> str:
        """Next step for a math finding the specialist left to a person."""
        if error == IMAGE_EQUATION_EXISTING_OWNER_ERROR:
            return (
                "This image is already inside other marked content, such as a "
                "tagged structure element or an artifact, so the equation was "
                "not read. Describe the equation in the alternative text of the "
                "tagged element, or remediate the source document."
            )
        if error == IMAGE_EQUATION_DRAW_UNRESOLVED_ERROR:
            return (
                "This image could not be matched to exactly one drawing operation "
                "in the page content, so the equation was not read. Describe the "
                "equation manually, or remediate the source document."
            )
        if error == IMAGE_EQUATION_PAGE_OWNERSHIP_UNRESOLVED_ERROR:
            return (
                "This page carries marked content the saved-file ownership check "
                "cannot resolve, such as a compatibility section (BX/EX), marked "
                "content whose property resource is missing, or a marked-content "
                "id used more than once, so the equation was not read. Correct "
                "the page's marking in the source document and rescan, or "
                "describe the equation manually."
            )
        if error in {
            PRINTED_EQUATION_VERIFIER_UNAVAILABLE_ERROR,
            PRINTED_EQUATION_VERIFIER_FAILED_ERROR,
            PRINTED_EQUATION_VERIFIER_DECLINED_ERROR,
            PRINTED_EQUATION_SEMANTIC_DISAGREEMENT_ERROR,
        }:
            return (
                "A second, independent reading of this equation did not confirm "
                "the first, so no Formula was written. Check the equation against "
                "the image and add its Formula tag and alt text manually."
            )
        if error == IMAGE_EQUATION_ALT_TEXT_AMBIGUOUS_ERROR:
            return (
                "The equation's notation cannot be turned into reliable "
                "plain-language alt text automatically. Write the alt text and "
                "add the Formula tag manually."
            )
        return (
            "Manually add Formula structure elements with MathML and alt text "
            "for mathematical content."
        )

    def _hold_equation_occurrence(self, issue: RemediationIssue, state: str) -> None:
        """Record that the equation fix owns this image draw.

        The key is the displayed-occurrence identity the issue carries, so the
        alt-text finding for the same draw can be matched without comparing
        page or image positions. Region findings carry no such identity and are
        not held.
        """
        from .pdf_image_finding_identity import occurrence_identity

        if issue.metadata.get("issue_type") != IMAGE_EQUATION_ISSUE_TYPE:
            return
        identity = occurrence_identity(issue.metadata)
        if identity is not None:
            holds = self.__dict__.setdefault("_equation_holds", {})
            holds[identity] = _EquationOccurrenceHold(state)

    def _defer_alt_text_to_equation(self, issue: RemediationIssue) -> bool:
        """Keep the generic alt-text finding for an equation-held draw manual.

        Returns True when the finding was handled. No provider is called and no
        Figure is created: a Figure would be a second owner of the same draw, and
        a generic description must never stand in for an equation that was
        recognised but not proven. A verified equation later supplies the
        description itself, through ``_reconcile_verified_image_equations``.
        """
        holds = getattr(self, "_equation_holds", None)
        if not holds or issue.category != IssueCategory.ALT_TEXT:
            return False
        from .pdf_image_finding_identity import _identity, _is_image_finding

        if not _is_image_finding(issue):
            return False
        identity = _identity(issue)
        hold = holds.get(identity) if identity is not None else None
        if hold is None:
            return False
        hold.alt_text_issue = issue
        if hold.state == "pending":
            self._add_manual_issue(
                issue,
                reason=_EQUATION_ALT_TEXT_DEFERRED,
                recommendation=(
                    "This image is an equation with a verified reading awaiting "
                    "its saved-file check. Its alternative text comes from that "
                    "reading. If the equation fix was not applied, describe the "
                    "image manually."
                ),
            )
        else:
            self._add_manual_issue(
                issue,
                reason=_EQUATION_ALT_TEXT_WITHHELD,
                recommendation=(
                    "The image was recognised as an equation that could not be "
                    "verified, so no generic image description was generated "
                    "for it. Review the equation finding for this image and "
                    "describe it manually."
                ),
            )
        return True

    def _process_issue(self, issue: RemediationIssue, document: Any):
        """Process a single issue with confidence scoring.

        Overrides the base class to attach per-fix confidence, fix method,
        WCAG criteria, and review-needed flags to every FixedIssue.
        """
        if (
            self.config.use_supplied_fixes
            and issue.metadata.get("issue_type") == "missing_document_root"
        ):
            expected = "Resolved by content tagging pass: missing document root"
            pdf = self._pikepdf_doc
            if pdf is None or issue.metadata.get("reviewed_fixed_content") != expected:
                self._add_manual_issue(
                    issue,
                    reason="Reviewed PDF change could not be applied exactly.",
                    recommendation="Review the saved change and regenerate from the original source.",
                )
                return
            tagger = ContentTaggerV2(pdf, self._pdf)
            tagger._ensure_document_root(pdf.Root.StructTreeRoot)
            self._structure_modified = True
            self._add_fixed_issue(
                issue,
                fixed_content=expected,
                fix_method=FixMethod.RULE.value,
                confidence=1.0,
                needs_review=False,
                page_number=issue.metadata.get("page_number"),
            )
            return
        if self._is_ai_alt_quality_review(issue):
            self._add_manual_issue(
                issue,
                reason="AI assessment of existing alt text; excluded from the rule-based score.",
                recommendation="Compare the existing description with the image and its context before changing it.",
            )
            return
        classification_reason = issue.metadata.get("classification_manual_reason")
        if classification_reason:
            self._add_manual_issue(
                issue,
                reason=str(classification_reason),
                recommendation="Review the issue category and apply the fix manually.",
            )
            return
        if self._defer_alt_text_to_equation(issue):
            return

        # Delegate to base for category-disabled / can't-auto-fix checks
        if not self._is_category_enabled(issue.category):
            self._add_manual_issue(
                issue,
                reason="Category disabled in configuration",
                recommendation=f"Enable {issue.category.value} fixing in remediation settings",
            )
            return

        if not self.can_auto_fix(issue):
            self._add_manual_issue(
                issue,
                reason=(
                    "PDF/UA conformance declaration requires independent validation"
                    if issue.metadata.get("issue_type") == "missing_pdfua_identifier"
                    else self._get_manual_reason(issue)
                ),
                recommendation=(
                    "Complete independent PDF/UA validation before declaring conformance."
                    if issue.metadata.get("issue_type") == "missing_pdfua_identifier"
                    else self._get_manual_recommendation(issue)
                ),
            )
            return

        # Generate fix content
        fix_content = self._generate_fix(issue, document)
        if fix_content is None:
            self._add_manual_issue(
                issue,
                reason=(
                    (
                        "Alt-text AI provider unavailable"
                        if (
                            self.alt_text_client is None
                            or self._alt_text_provider_unavailable(issue)
                        )
                        else (
                            IMAGE_DESCRIPTION_MATH_NOT_SPEAKABLE_REASON
                            if self._math_description_refused(issue)
                            else "No usable image description was returned"
                        )
                    )
                    if issue.category == IssueCategory.ALT_TEXT
                    else "Could not generate appropriate fix"
                ),
                recommendation=(
                    MATH_DESCRIPTION_RECOMMENDATION
                    if self._math_description_refused(issue)
                    else self._get_manual_recommendation(issue)
                ),
            )
            return

        # Determine fix method, confidence, and model BEFORE applying
        fix_method, confidence, model_used, provider_used = self._compute_fix_metadata(
            issue, fix_content
        )

        # Apply the fix
        success = self.apply_fix(issue, document, fix_content)

        if success:
            page_num = issue.metadata.get("page_number")
            wcag = self._wcag_map.get(issue.category)

            self._add_fixed_issue(
                issue,
                fixed_content=fix_content,
                fix_method=fix_method.value,
                confidence=confidence,
                needs_review=(
                    self._confidence.needs_review(confidence)
                    or bool(issue.metadata.get("heading_needs_review"))
                    or issue.category == IssueCategory.READING_ORDER
                ),
                provider_used=provider_used,
                model_used=model_used,
                wcag_criteria=wcag,
                page_number=page_num,
            )
        else:
            if issue.category == IssueCategory.READING_ORDER and issue.metadata.get(
                "reading_order_refusal"
            ):
                self._add_manual_issue(
                    issue,
                    reason=issue.metadata["reading_order_refusal"],
                    recommendation="Review the page layout and existing semantic groups before changing reading order.",
                )
                return
            source_refusal = getattr(self, "_source_binding_refusals", {}).get(issue.id)
            if source_refusal:
                self._add_manual_issue(
                    issue,
                    reason=source_refusal,
                    recommendation=_IMAGE_BINDING_RECOMMENDATIONS.get(
                        source_refusal,
                        (
                            "Review the image's actual Figure and marked-content ownership before editing its description."
                            if issue.category
                            in {IssueCategory.ALT_TEXT, IssueCategory.CHART}
                            else "Review the source text and split its content runs before applying heading or list structure."
                        ),
                    ),
                )
                return
            table_refusal = getattr(self, "_table_safety_refusals", {}).get(issue.id)
            if issue.category == IssueCategory.TABLE and table_refusal:
                issue.metadata["remediation_error_code"] = table_refusal
                recommendation = (
                    "Verify the table's real cell content and structure manually."
                    if table_refusal == TABLE_STRUCTURE_NOT_VERIFIED
                    else "Simplify or split the table, then verify its structure manually."
                )
                self._add_manual_issue(
                    issue,
                    reason=table_refusal,
                    recommendation=recommendation,
                )
                return
            self.result.failed_issues.append(
                {
                    "issue_id": issue.id,
                    "description": issue.description,
                    "error": "Failed to apply fix",
                }
            )
            self.result.failed_count += 1

    def _compute_fix_metadata(
        self, issue: RemediationIssue, fix_content: str
    ) -> tuple[FixMethod, float, Optional[str], Optional[str]]:
        """Determine the FixMethod, confidence score, model_used, and provider_used for an issue.

        Returns:
            (FixMethod, confidence: float, model_used: Optional[str], provider_used: Optional[str])
        """
        # --- Rule-based categories ---
        if issue.category == IssueCategory.LANGUAGE:
            confidence = self._confidence.calculate(FixMethod.RULE, verified=True)
            return FixMethod.RULE, confidence, None, None

        if issue.category == IssueCategory.TITLE:
            confidence = self._confidence.calculate(FixMethod.RULE, verified=True)
            return FixMethod.RULE, confidence, None, None

        if issue.category == IssueCategory.STRUCTURE:
            confidence = self._confidence.calculate(FixMethod.RULE, verified=True)
            return FixMethod.RULE, confidence, None, None

        # --- Heuristic categories ---
        if issue.category == IssueCategory.HEADING:
            # Signal strength: how confident we are in the heading detection
            # based on font size delta from body text (12pt baseline)
            font_size = issue.metadata.get("font_size")
            if font_size is not None:
                signal = min(1.0, (float(font_size) - 12.0) / 12.0)
            else:
                signal = 0.5
            confidence = self._confidence.calculate(
                FixMethod.HEURISTIC, signal_strength=signal
            )
            return FixMethod.HEURISTIC, confidence, None, None

        if issue.category == IssueCategory.NAVIGATION:
            # Bookmarks are heuristic — derived from heading detection
            headings = issue.metadata.get("headings", [])
            signal = min(1.0, len(headings) / 5.0) if headings else 0.5
            confidence = self._confidence.calculate(
                FixMethod.HEURISTIC, signal_strength=signal
            )
            return FixMethod.HEURISTIC, confidence, None, None

        # --- Reading order (heuristic) ---
        if issue.category == IssueCategory.READING_ORDER:
            # Confidence comes from the ReadingOrderFixResult stored on the issue
            ro_confidence = issue.metadata.get("reading_order_confidence", 0.7)
            return FixMethod.HEURISTIC, ro_confidence, None, None

        # --- Table (heuristic + optional AI vision) ---
        if issue.category == IssueCategory.TABLE:
            # Confidence comes from the TableTagResult stored on the issue
            table_confidence = issue.metadata.get("table_confidence", 0.7)
            return FixMethod.HEURISTIC, table_confidence, None, None

        # --- List (heuristic) ---
        if issue.category == IssueCategory.LIST:
            return FixMethod.HEURISTIC, 0.8, None, None

        # --- AI categories ---
        if issue.category == IssueCategory.ALT_TEXT:
            # Check if alt text came from AI or was pre-existing
            pre_existing = self.config.allow_legacy_nested_ai and (
                issue.metadata.get("suggested_alt_text")
                or issue.metadata.get("generated_alt_text")
            )
            if pre_existing:
                # Pre-generated alt text — treat as AI text (we trust it somewhat)
                confidence = self._confidence.calculate(
                    FixMethod.AI_TEXT, context_quality=0.6
                )
                return FixMethod.AI_TEXT, confidence, None, None

            if self.config.fix_alt_text and self.alt_text_client:
                # We used AI to generate the alt text
                has_context = bool(
                    self._pdf
                    and len(self._pdf) > 0
                    and issue.metadata.get("page_number")
                )
                context_quality = 0.7 if has_context else 0.3
                confidence = self._confidence.calculate(
                    FixMethod.AI_VISION, context_quality=context_quality
                )
                provider_name = (
                    issue.metadata.get("alt_text_provider_used")
                    or issue.metadata.get("provider_used")
                    or self._bounded_identity(
                        getattr(self.alt_text_client, "provider", None), 64
                    )
                    or "unknown"
                )
                model_name = (
                    issue.metadata.get("alt_text_model_used")
                    or issue.metadata.get("model_used")
                    or self._bounded_identity(
                        getattr(self.alt_text_client, "model", None), 50
                    )
                    or "unknown"
                )
                return FixMethod.AI_VISION, confidence, model_name, provider_name

            # Fallback alt text (generic placeholder)
            confidence = self._confidence.calculate(
                FixMethod.AI_TEXT, context_quality=0.2
            )
            return FixMethod.AI_TEXT, confidence, None, None

        # Default fallback
        confidence = self._confidence.calculate(FixMethod.HEURISTIC)
        return FixMethod.HEURISTIC, confidence, None, None

    # ------------------------------------------------------------------
    # Working-copy staging and OCR preprocessing
    # ------------------------------------------------------------------

    # Preserve short direct text against its source, rather than requiring
    # a text-only page to reach the minimum length of an OCR derivative.
    _MIN_SEARCHABLE_TEXT_CHARS = 100
    # Minimum extractable text the OCR derivative (and the delivered
    # output) must carry to count as searchable (mirrors the scanner's
    # empty-output threshold in _ocr_pdf_enhanced).
    _MIN_OCR_TEXT_CHARS = 50

    @property
    def _working_path(self) -> str:
        """Path all remediation passes operate on.

        The staged working copy once _stage_working_copy has run; the
        original path before staging (analysis-only contexts).
        """
        return self._working_file_path or self.file_path

    @staticmethod
    def _extract_all_text(path: str) -> str:
        """Extract the full text layer of a PDF with fitz (no OCR)."""
        with fitz.open(path) as doc:
            return "".join(page.get_text() for page in doc)

    @classmethod
    def _field_tree_has_signature(cls, fields, inherited_ft=None, seen=None) -> bool:
        """Recursively scan an AcroForm field tree for signature fields.

        /FT is inheritable: a terminal widget may carry no /FT of its own
        and take it from an ancestor, so the inherited value is threaded
        down through /Kids. Visited indirect objects are tracked to stay
        safe on malformed PDFs with /Kids cycles.
        """
        if seen is None:
            seen = set()
        for field in fields:
            objgen = getattr(field, "objgen", (0, 0))
            if objgen != (0, 0):
                if objgen in seen:
                    continue
                seen.add(objgen)
            ft = field.get("/FT")
            ft_str = str(ft) if ft is not None else inherited_ft
            if ft_str == "/Sig":
                return True
            kids = field.get("/Kids")
            if kids is not None and cls._field_tree_has_signature(kids, ft_str, seen):
                return True
        return False

    def _signature_preflight(self, path: str) -> None:
        """Fail closed unless the exact staged PDF is confirmed unsigned.

        Remediation rewrites the document, which invalidates digital
        signatures. Signature evidence (AcroForm /SigFlags bit 1 or any
        /FT /Sig anywhere in the field tree) rejects the input, and so
        does anything indeterminate: pikepdf unavailable, an AcroForm we
        cannot parse, or an XFA form (which can embed signatures opaquely).
        """
        if not HAS_PIKEPDF:
            raise RuntimeError(
                "Signature preflight failed: pikepdf is unavailable, so the "
                "input cannot be confirmed unsigned. Failing closed rather "
                "than risking silent signature invalidation."
            )
        try:
            with pikepdf.open(path) as pdf:
                acroform = pdf.Root.get("/AcroForm")
                if acroform is None:
                    has_xfa = False
                    signed = False
                else:
                    has_xfa = acroform.get("/XFA") is not None
                    sig_flags = acroform.get("/SigFlags")
                    signed = bool(sig_flags is not None and int(sig_flags) & 1)
                    if not signed:
                        signed = self._field_tree_has_signature(
                            acroform.get("/Fields", [])
                        )
        except Exception as e:
            raise RuntimeError(
                "Signature preflight failed: could not inspect the AcroForm "
                f"({e}). Failing closed rather than risking silent signature "
                "invalidation."
            ) from e
        if has_xfa:
            raise RuntimeError(
                "Signature preflight failed: input is an XFA form, which "
                "can embed signatures this scan cannot see. Failing closed "
                "rather than risking silent signature invalidation."
            )
        if signed:
            raise RuntimeError(
                "Input PDF contains digital signature fields; remediation "
                "would rewrite the document and invalidate the signature. "
                "Failing closed — remediate a signature-free copy or handle "
                "this document manually."
            )

    def _stage_working_copy(self) -> None:
        """Stage the input into a private temp dir; OCR it if image-only.

        The scan pipeline builds an OCR'd searchable derivative and then
        deletes it, so remediation receives the original image-only bytes.
        Remediating those directly would deliver a PDF with no text layer.
        This stages a copy (so in-place passes never touch the original)
        and, for image-only inputs, runs OCRmyPDF to produce a searchable
        working PDF whose text layer survives into the delivered output.

        Fails closed (raises) on signed input, OCR engine failure, or an
        OCR result with no genuinely extractable text.
        """
        self._work_dir = tempfile.mkdtemp(prefix="aelira_pdf_remediation_")
        staged_path = str(Path(self._work_dir) / Path(self.file_path).name)
        shutil.copy2(self.file_path, staged_path)
        self._working_file_path = staged_path
        self._signature_preflight(staged_path)

        if self._font_recovery_manifest is not None:
            recovery = recover_verified_font_maps(
                Path(staged_path).read_bytes(), self._font_recovery_manifest
            )
            Path(staged_path).write_bytes(recovery.pdf_bytes)
            self._font_recovery_evidence = recovery

        if self._semantic_recovery_manifest is not None:
            semantic = apply_reviewed_semantics(
                Path(staged_path).read_bytes(), self._semantic_recovery_manifest
            )
            Path(staged_path).write_bytes(semantic.pdf_bytes)
            self._semantic_recovery_evidence = semantic

        page_texts, page_has_images = self._page_text_profile(staged_path)
        total_text = "".join(page_texts).strip()
        # Mixed-safe OCR can recognize image-only pages while preserving pages
        # that already have a usable text layer. It cannot safely repair an
        # image page with a short direct layer: skip_text would silently skip
        # it, while forced OCR could destroy existing text and structure.
        partial_text_pages = [
            i
            for i, page_text in enumerate(page_texts)
            if page_has_images[i]
            and 0 < len(page_text.strip()) < self._MIN_OCR_TEXT_CHARS
        ]
        if partial_text_pages:
            partial_page_numbers = [i + 1 for i in partial_text_pages]
            raise RuntimeError(
                "Image page(s) "
                f"{partial_page_numbers} contain partial direct text below "
                f"{self._MIN_OCR_TEXT_CHARS} characters; mixed-safe OCR would "
                "skip them. Failing closed for manual remediation."
            )

        # Only zero-text image pages are safe to send through skip_text OCR.
        # Blank pages with no images remain exempt.
        needy_pages = [
            i
            for i, page_text in enumerate(page_texts)
            if page_has_images[i] and not page_text.strip()
        ]
        self._direct_text_pages = {
            i: page_text
            for i, page_text in enumerate(page_texts)
            if 0 < len(page_text.strip()) < self._MIN_SEARCHABLE_TEXT_CHARS
        }
        self._require_output_text_layer = bool(needy_pages or self._direct_text_pages)

        if not needy_pages:
            logger.info(
                "No pages need OCR (%d chars direct text across %d pages)",
                len(total_text),
                len(page_texts),
            )
            return

        if self.config.use_supplied_fixes:
            raise ValueError("reviewed_pdf_ocr_requires_separate_review")

        if not HAS_OCRMYPDF:
            raise RuntimeError(
                "Input PDF has pages without a text layer and OCRmyPDF is "
                "not installed; failing closed rather than delivering an "
                "unsearchable remediated file."
            )

        self._assert_ocr_language_supported(staged_path)

        ocr_path = str(Path(self._work_dir) / f"{Path(self.file_path).stem}_ocr.pdf")
        try:
            logger.info(
                "Running OCRmyPDF on %d/%d pages lacking text: %s",
                len(needy_pages),
                len(page_texts),
                staged_path,
            )
            ocrmypdf.ocr(
                staged_path,
                output_file=ocr_path,
                force_ocr=False,
                # Mixed-safe: pages that already have text are passed
                # through untouched; only image pages are OCR'd.
                skip_text=True,
                redo_ocr=False,
                optimize=1,
                language=["eng"],
                output_type="pdf",
                progress_bar=False,
                use_threads=True,
                tesseract_pagesegmode=6,
                tesseract_oem=3,
                tesseract_timeout=15.0,
            )
        except (
            ocrmypdf.exceptions.PriorOcrFoundError,
            ocrmypdf.exceptions.TaggedPDFError,
        ) as e:
            # The engine refuses tagged/prior-OCR input. Forcing OCR would
            # rasterize pages and may strip structure, while continuing would
            # leave the pages that triggered OCR without a usable text layer.
            # Fail closed and report the exact 1-based pages instead.
            needy_page_numbers = [i + 1 for i in needy_pages]
            raise RuntimeError(
                "OCR cannot run for unsearchable page(s) "
                f"{needy_page_numbers} because the input is tagged or reports "
                "prior OCR. Failing closed rather than delivering an "
                "unsearchable remediated file."
            ) from e

        # OCRmyPDF may put invisible text inside a Form. Flatten only this
        # privately generated, bounded OCR grammar; arbitrary source Forms
        # stay unsupported. This proves font decoding, not OCR accuracy.
        ocr_path = self._normalize_ocr_text_forms(
            ocr_path, page_indices=tuple(needy_pages)
        )

        derivative_texts, _ = self._page_text_profile(ocr_path)
        missing_pages = [
            i + 1
            for i in needy_pages
            if i >= len(derivative_texts)
            or len(derivative_texts[i].strip()) < self._MIN_OCR_TEXT_CHARS
        ]
        if missing_pages:
            raise RuntimeError(
                "OCR produced no usable text layer for page(s) "
                f"{missing_pages}; failing closed rather than delivering an "
                "unsearchable remediated file."
            )

        self._working_file_path = ocr_path
        self._ocr_applied = True
        self._ocr_pages = list(needy_pages)
        self.result.warnings.append(
            "Input PDF had pages without a text layer; an OCR text layer "
            "was added and preserved in the remediated output."
        )
        logger.info(
            "OCR working copy ready (%d pages recognized): %s",
            len(needy_pages),
            ocr_path,
        )

    def _normalize_ocr_text_forms(
        self, ocr_path: str, *, page_indices: tuple[int, ...] | None = None
    ) -> str:
        from .pdf_text_mapping import (
            inspect_pdf_text_quality,
            require_decodable_pdf_text,
        )
        from .score_measurement import MeasurementError
        from .pdf_ocr_form import (
            OCRFormFlatteningError,
            apply_ocr_form_flattening,
            plan_ocr_form_flattening,
        )

        quality = inspect_pdf_text_quality(ocr_path)
        if quality.reason != "source_text_scope_unsupported":
            if quality.reason is not None:
                raise MeasurementError(quality.reason)
            return ocr_path
        if self._work_dir is None:
            raise MeasurementError("source_text_scope_unsupported")
        candidate = str(Path(self._work_dir) / "ocr_page_text.pdf")
        try:
            with pikepdf.open(ocr_path) as pdf:
                plan = plan_ocr_form_flattening(pdf, page_indices=page_indices)
                apply_ocr_form_flattening(pdf, plan)
                pdf.save(candidate)
            # Verify the exact saved private derivative, not its in-memory
            # plan. Invisible text flattening must preserve both rendered
            # pixels, glyph coordinates and extraction on every page.
            require_decodable_pdf_text(candidate)
            with fitz.open(ocr_path) as before, fitz.open(candidate) as after:
                if len(before) != len(after) or len(before) > 100:
                    raise MeasurementError("source_text_scope_unsupported")
                for index in range(len(before)):
                    original, flattened = before[index], after[index]
                    if (
                        original.rect != flattened.rect
                        or original.rotation != flattened.rotation
                    ):
                        raise MeasurementError("source_text_scope_unsupported")
                    if original.rect.width * original.rect.height * 4 > 16_000_000:
                        raise MeasurementError("source_text_scope_unsupported")
                    if original.get_text() != flattened.get_text():
                        raise MeasurementError("source_text_scope_unsupported")
                    if self._ocr_text_geometry(original) != self._ocr_text_geometry(
                        flattened
                    ):
                        raise MeasurementError("source_text_scope_unsupported")
                    old_pixels = original.get_pixmap(
                        matrix=fitz.Matrix(2, 2), alpha=False
                    )
                    new_pixels = flattened.get_pixmap(
                        matrix=fitz.Matrix(2, 2), alpha=False
                    )
                    if (old_pixels.width, old_pixels.height, old_pixels.samples) != (
                        new_pixels.width,
                        new_pixels.height,
                        new_pixels.samples,
                    ):
                        raise MeasurementError("source_text_scope_unsupported")
            self.result.warnings.append(
                "OCR Form text was normalized to page text and checked for "
                "unchanged rendering and extraction. Review OCR accuracy and "
                "reading order before using the output."
            )
            return candidate
        except (OCRFormFlatteningError, MeasurementError):
            Path(candidate).unlink(missing_ok=True)
            raise MeasurementError("source_text_scope_unsupported") from None
        except Exception:
            Path(candidate).unlink(missing_ok=True)
            raise MeasurementError("source_text_scope_unsupported") from None

    @staticmethod
    def _ocr_text_geometry(page: Any) -> tuple:
        """Saved glyph identity/geometry, including invisible OCR text."""
        return tuple(
            (char["c"], tuple(char["origin"]), tuple(char["bbox"]), tuple(line["dir"]))
            for block in page.get_text("rawdict")["blocks"]
            if block["type"] == 0
            for line in block["lines"]
            for span in line["spans"]
            for char in span["chars"]
        )

    @staticmethod
    def _page_text_profile(path: str) -> tuple:
        """Per-page direct text and image presence for a PDF (no OCR)."""
        texts: List[str] = []
        has_images: List[bool] = []
        with fitz.open(path) as doc:
            for page in doc:
                texts.append(page.get_text())
                has_images.append(bool(page.get_images(full=True)))
        return texts, has_images

    def _assert_ocr_language_supported(self, path: str) -> None:
        """Fail closed on a declared non-English document language.

        The OCR pass currently runs tesseract with eng only (matching the
        scanner). Applying English OCR to a document that declares another
        language would produce garbage text presented as accessibility.
        """
        lang = ""
        try:
            with pikepdf.open(path) as pdf:
                raw = pdf.Root.get("/Lang")
                lang = str(raw).strip() if raw is not None else ""
        except Exception as e:
            raise RuntimeError(
                "Could not determine the document language before OCR "
                f"({e}); failing closed."
            ) from e
        if lang and not lang.lower().startswith("en"):
            raise RuntimeError(
                f"Input PDF declares document language '{lang}', but only "
                "English (eng) OCR is currently supported. Failing closed "
                "rather than applying English OCR to a non-English document."
            )

    def _ensure_output_text_layer(self, output_path: str) -> None:
        """Fail closed if an output candidate lost a required text layer.

        Inspects the candidate with direct text extraction — never OCR —
        so a missing text layer cannot be masked by the verification
        re-scan's on-the-fly OCR.
        """
        page_texts, _ = self._page_text_profile(output_path)
        self._validate_output_text_layers(page_texts)

    def _validate_output_text_layers(self, page_texts: List[str]) -> None:
        """Check source text preservation separately from OCR text quality."""
        missing_direct_pages = [
            page_index + 1
            for page_index, source_text in self._direct_text_pages.items()
            if page_index >= len(page_texts)
            or Counter(source_text.split()) - Counter(page_texts[page_index].split())
        ]
        if missing_direct_pages:
            raise RuntimeError(
                "Remediated output lost the source text layer for page(s) "
                f"{missing_direct_pages}; refusing to deliver altered source content."
            )
        if getattr(self, "_ocr_pages", []):
            missing_pages = [
                page_index + 1
                for page_index in self._ocr_pages
                if page_index >= len(page_texts)
                or len(page_texts[page_index].strip()) < self._MIN_OCR_TEXT_CHARS
            ]
            if missing_pages:
                raise RuntimeError(
                    "Remediated output lost the OCR text layer for page(s) "
                    f"{missing_pages}; refusing to deliver an unsearchable file."
                )

    def _cleanup_working_copy(self) -> None:
        """Close open handles and remove the temp working directory.

        Runs in remediate()'s finally block on both success and failure.
        Any cleanup failure is returned explicitly with the retained path.
        """
        cleanup_errors = []
        for attr in ("_pdf", "_pikepdf_doc"):
            handle = getattr(self, attr, None)
            if handle is not None:
                try:
                    # PyMuPDF 2.0 raises on closing a closed document; a
                    # no-save exit path may already have closed this handle.
                    if not getattr(handle, "is_closed", False):
                        handle.close()
                except Exception as e:
                    cleanup_errors.append(f"could not close {attr}: {e}")
                setattr(self, attr, None)
        if self._work_dir:
            work_dir = self._work_dir
            try:
                shutil.rmtree(work_dir)
            except Exception as e:
                cleanup_errors.append(
                    f"could not remove remediation work directory '{work_dir}': {e}; "
                    "remove this directory manually"
                )
            else:
                self._work_dir = None
                self._working_file_path = None

        if cleanup_errors:
            cleanup_message = "Remediation cleanup failed: " + "; ".join(cleanup_errors)
            logger.error(cleanup_message)
            self.result.success = False
            self.result.warnings.append(cleanup_message)
            if self.result.error_message:
                self.result.error_message = (
                    f"{self.result.error_message}; {cleanup_message}"
                )
            else:
                self.result.error_message = cleanup_message
            self.result.complete()

    def _get_output_path(self) -> str:
        """Resolve the output path from the original name, never the copy.

        self.file_path stays the immutable original, so the base logic
        already names the output after it; this override only guards
        against a configuration that would overwrite the original.
        """
        output_path = super()._get_output_path()
        if os.path.realpath(output_path) == os.path.realpath(self.file_path):
            raise RuntimeError(
                "Refusing to write remediation output over the original file: "
                f"{self.file_path}"
            )
        return output_path

    def _load_document(self) -> Any:
        """Load the working-copy PDF for editing with both fitz and pikepdf."""
        logger.info(f"Loading PDF working copy: {self._working_path}")

        # Open with PyMuPDF for reading/analysis
        self._pdf = fitz.open(self._working_path)

        # Open with pikepdf for structure manipulation
        if HAS_PIKEPDF:
            try:
                self._pikepdf_doc = pikepdf.open(
                    self._working_path, allow_overwriting_input=True
                )
                source_root = self._pikepdf_doc.Root.get("/StructTreeRoot")
                self._generated_structure = source_root is None or not source_root.get(
                    "/K"
                )
                self._struct_tree = PDFStructureTree(self._pikepdf_doc)
                logger.info(
                    "Initialized pikepdf structure tree for direct PDF manipulation"
                )
            except Exception as e:
                logger.warning(f"Could not initialize pikepdf: {e}")
                self._pikepdf_doc = None
                self._struct_tree = None

        return self._pdf

    def _save_document(self, document: Any) -> str:
        """Prepare privately and publish through retained directory descriptors."""
        output_path = self._get_output_path()
        self._published_output_binding = None
        logger.info(f"Saving remediated PDF to: {output_path}")

        output_dir = Path(output_path).parent
        output_name = Path(output_path).name
        html_name: Optional[str] = None
        html_path: Optional[str] = None
        html_existed = False
        output_dir_fd: Optional[int] = None
        candidate_dir_fd: Optional[int] = None
        candidate_dir_name: Optional[str] = None
        candidate_dir_path: Optional[str] = None
        candidate_identity: Optional[tuple[int, int]] = None
        serialization_dir_path: Optional[str] = None
        serialization_cleanup_attempted = False
        pdf_candidate_identity: Optional[tuple[int, int]] = None
        pdf_candidate_fd: Optional[int] = None
        local_claim: Optional[DescriptorBoundOutputClaim] = None
        html_candidate_identity: Optional[tuple[int, int]] = None
        document_handles_closed = False
        primary_error: Optional[Exception] = None
        maintenance_errors: List[str] = []

        try:
            self._require_descriptor_publication_support()
            output_dir.mkdir(parents=True, exist_ok=True)
            output_dir_fd = self._open_bound_directory(
                str(output_dir), purpose="output directory"
            )
            candidate_dir_name, candidate_identity = self._create_candidate_directory(
                output_dir_fd,
                prefix=f".{Path(output_path).stem}.candidate-",
            )
            candidate_dir_path = str(output_dir / candidate_dir_name)
            candidate_dir_fd = self._open_bound_directory(
                candidate_dir_name,
                purpose="candidate directory",
                dir_fd=output_dir_fd,
                expected_mode=0o700,
            )
            candidate_stat = os.fstat(candidate_dir_fd)
            if (candidate_stat.st_dev, candidate_stat.st_ino) != candidate_identity:
                raise RuntimeError(
                    "Candidate directory identity changed while it was being bound; "
                    f"private candidate may be retained at '{candidate_dir_path}'"
                )

            serialization_dir_path = tempfile.mkdtemp(
                prefix="aelira_pdf_serialization_"
            )
            self._validate_serialization_directory(serialization_dir_path, output_dir)
            serialization_path = str(Path(serialization_dir_path) / "serialized.pdf")
            self._write_pdf_output(document, serialization_path)
            close_error = self._close_document_handles(document)
            document_handles_closed = True
            if close_error:
                raise RuntimeError(close_error)
            self._copy_serialized_pdf_to_candidate(serialization_path, candidate_dir_fd)
            serialization_cleanup_attempted = True
            serialization_cleanup_error = self._remove_serialization_directory(
                serialization_dir_path
            )
            if serialization_cleanup_error:
                raise RuntimeError(serialization_cleanup_error)
            serialization_dir_path = None
            (
                pdf_candidate_fd,
                validated_candidate_size,
                validated_candidate_sha256,
            ) = self._validate_output_candidate(
                "candidate.pdf", dir_fd=candidate_dir_fd
            )
            pdf_candidate_metadata = os.fstat(pdf_candidate_fd)
            pdf_candidate_identity = (
                pdf_candidate_metadata.st_dev,
                pdf_candidate_metadata.st_ino,
            )
            try:
                local_claim = (
                    DescriptorBoundOutputClaim._snapshot_from_owned_descriptor(
                        pdf_candidate_fd,
                        filename=output_name,
                        display_path=output_path,
                        mime="application/pdf",
                    )
                )
            finally:
                pdf_candidate_fd = None
            if (
                local_claim.size != validated_candidate_size
                or local_claim.sha256 != validated_candidate_sha256
            ):
                raise RuntimeError(
                    "Validated PDF candidate changed while its private output "
                    "claim snapshot was created"
                )

            if self._html_output is not None:
                html_name = f"{Path(output_path).stem}_accessible.html"
                html_path = str(Path(output_path).with_name(html_name))
                html_existed = self._directory_entry_exists(output_dir_fd, html_name)
                self._write_html_candidate("candidate.html", dir_fd=candidate_dir_fd)
                html_candidate_identity = self._validate_html_candidate(
                    "candidate.html", dir_fd=candidate_dir_fd
                )

            self._verify_bound_directory(
                output_dir_fd, str(output_dir), purpose="output directory"
            )
            self._verify_bound_directory(
                candidate_dir_fd,
                candidate_dir_path,
                purpose="candidate directory",
                expected_mode=0o700,
            )
            self._verify_candidate_entry(
                candidate_dir_fd,
                "candidate.pdf",
                pdf_candidate_identity,
                purpose="PDF candidate",
            )
            if html_candidate_identity is not None:
                self._verify_candidate_entry(
                    candidate_dir_fd,
                    "candidate.html",
                    html_candidate_identity,
                    purpose="HTML candidate",
                )
            self._verify_current_path_binding(
                output_dir_fd, str(output_dir), purpose="output directory"
            )
            published_output_path = str(output_dir.resolve(strict=True) / output_name)
            os.rename(
                "candidate.pdf",
                output_name,
                src_dir_fd=candidate_dir_fd,
                dst_dir_fd=output_dir_fd,
            )
            self._published_output_binding = (
                published_output_path,
                pdf_candidate_identity[0],
                pdf_candidate_identity[1],
                validated_candidate_sha256,
            )
            logger.info("Atomically published validated PDF: %s", output_path)

            if html_path and html_name:
                try:
                    os.rename(
                        "candidate.html",
                        html_name,
                        src_dir_fd=candidate_dir_fd,
                        dst_dir_fd=output_dir_fd,
                    )
                except Exception as e:
                    if html_existed:
                        html_state = f"prior HTML retained at: {html_path}"
                    else:
                        html_state = "no HTML final was published"
                    warning = (
                        "Accessible HTML publication failed after PDF commit; "
                        f"valid PDF retained at: {output_path}; {html_state}: {e}"
                    )
                    logger.warning(warning)
                    self.result.warnings.append(warning)
                else:
                    logger.info("Atomically published accessible HTML: %s", html_path)
                    self.result.warnings.append(
                        f"HTML alternative saved to: {html_path}"
                    )
        except Exception as e:
            primary_error = e
        finally:
            if not document_handles_closed:
                close_error = self._close_document_handles(document)
                if close_error:
                    maintenance_errors.append(close_error)

            if serialization_dir_path and not serialization_cleanup_attempted:
                serialization_cleanup_error = self._remove_serialization_directory(
                    serialization_dir_path
                )
                if serialization_cleanup_error:
                    maintenance_errors.append(serialization_cleanup_error)

            if candidate_dir_name and output_dir_fd is not None:
                cleanup_error = self._remove_candidate_directory(
                    candidate_dir_path or str(output_dir / candidate_dir_name),
                    candidate_dir_name,
                    candidate_dir_fd,
                    output_dir_fd,
                    candidate_identity,
                )
                if cleanup_error:
                    maintenance_errors.append(cleanup_error)

            for descriptor, purpose, retained_path in (
                (
                    candidate_dir_fd,
                    "candidate directory",
                    candidate_dir_path or str(output_dir),
                ),
                (output_dir_fd, "output directory", str(output_dir)),
            ):
                if descriptor is None:
                    continue
                try:
                    os.close(descriptor)
                except Exception as e:
                    close_error = (
                        f"Publication descriptor close failed for {purpose} "
                        f"'{retained_path}'; descriptor may remain open: {e}"
                    )
                    logger.error(close_error)
                    self.result.warnings.append(close_error)
                    maintenance_errors.append(close_error)

        if (
            primary_error is not None or maintenance_errors
        ) and pdf_candidate_fd is not None:
            try:
                os.close(pdf_candidate_fd)
            except Exception as e:
                close_error = (
                    "Validated PDF candidate descriptor close failed for "
                    f"'{output_path}'; descriptor may remain open: {e}"
                )
                logger.error(close_error)
                self.result.warnings.append(close_error)
                maintenance_errors.append(close_error)
            else:
                pdf_candidate_fd = None

        if primary_error is not None or maintenance_errors:
            if local_claim is not None:
                try:
                    local_claim.close()
                except Exception as e:
                    close_error = (
                        "Private output claim close failed after unsuccessful "
                        f"publication for '{output_path}': {e}"
                    )
                    logger.error(close_error)
                    self.result.warnings.append(close_error)
                    maintenance_errors.append(close_error)
                else:
                    local_claim = None

        if primary_error is not None:
            if maintenance_errors:
                raise RuntimeError(
                    f"{primary_error}; {'; '.join(maintenance_errors)}"
                ) from primary_error
            raise primary_error
        if maintenance_errors:
            raise RuntimeError("; ".join(maintenance_errors))

        previous_table_pdf = getattr(self, "_pre_table_pikepdf_doc", None)
        if previous_table_pdf is not None:
            previous_table_pdf.close()
            self._pre_table_pikepdf_doc = None

        if local_claim is None:
            raise RuntimeError("Validated PDF output claim was not retained")
        try:
            self.result.set_output_claim(local_claim)
        except Exception:
            local_claim.close()
            raise
        local_claim = None
        return output_path

    @staticmethod
    def _validate_serialization_directory(
        serialization_dir: str, output_dir: Path
    ) -> None:
        """Require a private library-write directory outside caller output."""
        os.chmod(serialization_dir, 0o700)
        metadata = os.lstat(serialization_dir)
        mode = stat.S_IMODE(metadata.st_mode)
        if not stat.S_ISDIR(metadata.st_mode):
            raise RuntimeError(
                f"PDF serialization path is not a directory: '{serialization_dir}'"
            )
        if metadata.st_uid != os.geteuid():
            raise RuntimeError(
                "PDF serialization directory is not owned by the current user: "
                f"'{serialization_dir}'"
            )
        if mode != 0o700:
            raise RuntimeError(
                f"PDF serialization directory '{serialization_dir}' has mode "
                f"{mode:#o}; expected 0o700"
            )
        resolved_serialization = Path(serialization_dir).resolve(strict=True)
        resolved_output = output_dir.resolve(strict=True)
        if (
            resolved_serialization == resolved_output
            or resolved_output in resolved_serialization.parents
        ):
            raise RuntimeError(
                "PDF serialization directory must be outside the caller output "
                f"directory: '{serialization_dir}'"
            )

    @staticmethod
    def _copy_serialized_pdf_to_candidate(
        serialization_path: str, candidate_dir_fd: int
    ) -> None:
        """Validate a library serialization and copy it to a bound candidate."""
        source_fd: Optional[int] = None
        destination_fd: Optional[int] = None
        destination_created = False
        transfer_error: Optional[Exception] = None
        close_errors = []

        try:
            source_flags = os.O_RDONLY | os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                source_flags |= os.O_CLOEXEC
            try:
                source_fd = os.open(serialization_path, source_flags)
            except Exception as e:
                raise RuntimeError(
                    "PDF serialization source could not be opened securely; "
                    f"symbolic links are forbidden: {e}"
                ) from e

            source_metadata = os.fstat(source_fd)
            if not stat.S_ISREG(source_metadata.st_mode):
                raise RuntimeError("PDF serialization source is not a regular file")
            if source_metadata.st_uid != os.geteuid():
                raise RuntimeError(
                    "PDF serialization source is not owned by the current user"
                )
            if source_metadata.st_size <= 0:
                raise RuntimeError(
                    "PDF serialization source size must be greater than zero"
                )
            if source_metadata.st_size > _MAX_PDF_CANDIDATE_BYTES:
                raise RuntimeError(
                    "PDF serialization source size exceeds the publication "
                    f"limit of {_MAX_PDF_CANDIDATE_BYTES} bytes"
                )

            destination_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                destination_flags |= os.O_CLOEXEC
            destination_fd = os.open(
                "candidate.pdf",
                destination_flags,
                0o600,
                dir_fd=candidate_dir_fd,
            )
            destination_created = True

            remaining = source_metadata.st_size
            while remaining:
                chunk = os.read(source_fd, min(1024 * 1024, remaining))
                if not chunk:
                    raise RuntimeError(
                        "PDF serialization source ended before its validated size"
                    )
                remaining -= len(chunk)
                offset = 0
                while offset < len(chunk):
                    written = os.write(destination_fd, chunk[offset:])
                    if written <= 0:
                        raise RuntimeError(
                            "PDF candidate copy made no forward progress"
                        )
                    offset += written
            if os.read(source_fd, 1):
                raise RuntimeError(
                    "PDF serialization source grew beyond its validated size"
                )
            os.fsync(destination_fd)
        except Exception as e:
            transfer_error = e
        finally:
            for descriptor, label in (
                (destination_fd, "PDF candidate destination"),
                (source_fd, "PDF serialization source"),
            ):
                if descriptor is None:
                    continue
                try:
                    os.close(descriptor)
                except Exception as e:
                    close_errors.append(f"could not close {label}: {e}")

        if transfer_error is None and not close_errors:
            return

        cleanup_error = None
        if destination_created:
            try:
                os.unlink("candidate.pdf", dir_fd=candidate_dir_fd)
            except FileNotFoundError:
                pass
            except Exception as e:
                cleanup_error = f"could not unlink the bound partial PDF candidate: {e}"

        errors = []
        if transfer_error is not None:
            errors.append(str(transfer_error))
        errors.extend(close_errors)
        if cleanup_error:
            errors.append(cleanup_error)
        raise RuntimeError("PDF serialization copy failed: " + "; ".join(errors))

    def _remove_serialization_directory(self, serialization_dir: str) -> Optional[str]:
        """Remove the private library-write directory or report its path."""
        try:
            shutil.rmtree(serialization_dir)
        except FileNotFoundError:
            return None
        except Exception as e:
            cleanup_error = (
                "Serialization cleanup failed; private serialization directory "
                f"retained at '{serialization_dir}' for operator cleanup: {e}"
            )
            logger.error(cleanup_error)
            self.result.warnings.append(cleanup_error)
            return cleanup_error
        return None

    @staticmethod
    def _require_descriptor_publication_support() -> None:
        """Fail closed unless the host provides every required dir-fd primitive."""
        missing = []
        for constant in ("O_DIRECTORY", "O_NOFOLLOW"):
            if not hasattr(os, constant):
                missing.append(constant)
        supported = getattr(os, "supports_dir_fd", set())
        for function_name, function in _PUBLICATION_DIR_FD_FUNCTIONS.items():
            if function is None or function not in supported:
                missing.append(f"os.{function_name}(dir_fd=...)")
        for function_name in ("fchmod", "fstat", "geteuid"):
            if not hasattr(os, function_name):
                missing.append(f"os.{function_name}")
        if missing:
            raise RuntimeError(
                "Descriptor-bound publication is unsupported on this platform; "
                f"missing: {', '.join(missing)}"
            )

    @classmethod
    def _open_bound_directory(
        cls,
        path: str,
        *,
        purpose: str,
        dir_fd: Optional[int] = None,
        expected_mode: Optional[int] = None,
    ) -> int:
        """Open a directory without symlink traversal and verify it by fstat."""
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        try:
            descriptor = os.open(path, flags, dir_fd=dir_fd)
        except Exception as e:
            raise RuntimeError(
                f"Could not securely open {purpose} '{path}': {e}"
            ) from e
        try:
            if expected_mode is not None:
                os.fchmod(descriptor, expected_mode)
            cls._verify_bound_directory(
                descriptor,
                path,
                purpose=purpose,
                expected_mode=expected_mode,
            )
        except Exception as e:
            try:
                os.close(descriptor)
            except Exception as close_exception:
                raise RuntimeError(
                    f"{e}; descriptor close failed for {purpose} '{path}': "
                    f"{close_exception}"
                ) from e
            raise
        return descriptor

    @staticmethod
    def _verify_bound_directory(
        descriptor: int,
        path: str,
        *,
        purpose: str,
        expected_mode: Optional[int] = None,
    ) -> None:
        """Reject non-directory, unowned, or unexpectedly permissive bindings."""
        metadata = os.fstat(descriptor)
        mode = stat.S_IMODE(metadata.st_mode)
        if not stat.S_ISDIR(metadata.st_mode):
            raise RuntimeError(f"Bound {purpose} '{path}' is not a directory")
        if metadata.st_uid != os.geteuid():
            raise RuntimeError(
                f"Bound {purpose} '{path}' is not owned by the current user"
            )
        if expected_mode is not None:
            if mode != expected_mode:
                raise RuntimeError(
                    f"Bound {purpose} '{path}' has mode {mode:#o}; "
                    f"expected {expected_mode:#o}"
                )
        elif mode & 0o022:
            raise RuntimeError(
                f"Bound {purpose} '{path}' is unexpectedly permissive (mode {mode:#o})"
            )

    @staticmethod
    def _verify_current_path_binding(
        descriptor: int, path: str, *, purpose: str
    ) -> None:
        """Require the current pathname to identify the retained directory."""
        bound_metadata = os.fstat(descriptor)
        try:
            path_metadata = os.lstat(path)
        except Exception as e:
            raise RuntimeError(
                f"Current {purpose} pathname '{path}' cannot be verified: {e}"
            ) from e
        if not stat.S_ISDIR(path_metadata.st_mode):
            raise RuntimeError(
                f"Current {purpose} pathname '{path}' is not a directory"
            )
        bound_identity = (bound_metadata.st_dev, bound_metadata.st_ino)
        path_identity = (path_metadata.st_dev, path_metadata.st_ino)
        if path_identity != bound_identity:
            raise RuntimeError(
                f"Current {purpose} pathname '{path}' no longer identifies "
                "the retained publication directory"
            )

    @staticmethod
    def _create_candidate_directory(
        output_dir_fd: int, *, prefix: str
    ) -> tuple[str, tuple[int, int]]:
        """Create one private candidate child through the bound output fd."""
        for _ in range(100):
            candidate_name = f"{prefix}{secrets.token_hex(16)}"
            try:
                os.mkdir(candidate_name, 0o700, dir_fd=output_dir_fd)
            except FileExistsError:
                continue
            try:
                metadata = os.stat(
                    candidate_name, dir_fd=output_dir_fd, follow_symlinks=False
                )
            except Exception as e:
                try:
                    os.rmdir(candidate_name, dir_fd=output_dir_fd)
                except Exception as cleanup_exception:
                    raise RuntimeError(
                        "Could not verify newly created candidate directory; "
                        f"cleanup also failed for '{candidate_name}': "
                        f"{cleanup_exception}"
                    ) from e
                raise RuntimeError(
                    f"Could not verify newly created candidate directory: {e}"
                ) from e
            return candidate_name, (metadata.st_dev, metadata.st_ino)
        raise RuntimeError("Could not allocate a unique private candidate directory")

    @staticmethod
    def _directory_entry_exists(directory_fd: int, name: str) -> bool:
        """Check an entry relative to a retained directory descriptor."""
        try:
            os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True

    @staticmethod
    def _verify_candidate_entry(
        directory_fd: int,
        name: str,
        expected_identity: Optional[tuple[int, int]],
        *,
        purpose: str,
    ) -> None:
        """Require a candidate basename to still identify its validated file."""
        if expected_identity is None:
            raise RuntimeError(f"{purpose} has no validated file identity")
        metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode):
            raise RuntimeError(f"{purpose} is no longer a regular file")
        if (metadata.st_dev, metadata.st_ino) != expected_identity:
            raise RuntimeError(f"{purpose} identity changed after validation")

    def _write_html_candidate(
        self, candidate_path: str, *, dir_fd: Optional[int] = None
    ) -> None:
        """Exclusively create the HTML candidate without following symlinks."""
        if dir_fd is None:
            raise RuntimeError("HTML candidate write requires a bound directory")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        descriptor = os.open(candidate_path, flags, 0o600, dir_fd=dir_fd)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                descriptor = None
                stream.write(self._html_output or "")
        finally:
            if descriptor is not None:
                os.close(descriptor)

    @staticmethod
    def _validate_html_candidate(
        candidate_path: str, *, dir_fd: Optional[int] = None
    ) -> tuple[int, int]:
        """Require a non-empty UTF-8 regular file before publication."""
        if dir_fd is None:
            raise RuntimeError("HTML candidate validation requires a bound directory")
        flags = os.O_RDONLY | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        descriptor = os.open(candidate_path, flags, dir_fd=dir_fd)
        try:
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise RuntimeError(
                    "HTML candidate validation failed: not a regular file"
                )
            if metadata.st_uid != os.geteuid():
                raise RuntimeError(
                    "HTML candidate validation failed: file is not owned by "
                    "the current user"
                )
            with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
                descriptor = None
                content = stream.read()
        except UnicodeDecodeError as e:
            raise RuntimeError(
                f"HTML candidate validation failed: content is not valid UTF-8 ({e})"
            ) from e
        finally:
            if descriptor is not None:
                os.close(descriptor)
        if not content:
            raise RuntimeError("HTML candidate validation failed: content is empty")
        return metadata.st_dev, metadata.st_ino

    def _close_document_handles(self, document: Any) -> Optional[str]:
        """Close save-time handles; final cleanup remains a safety net."""
        close_errors = []
        handles = [("PDF document", document)]
        if self._pikepdf_doc is not None and self._pikepdf_doc is not document:
            handles.append(("pikepdf document", self._pikepdf_doc))
        for label, handle in handles:
            try:
                if not getattr(handle, "is_closed", False):
                    handle.close()
            except Exception as e:
                close_errors.append(f"could not close {label}: {e}")
        self._pdf = None
        self._pikepdf_doc = None
        if close_errors:
            return "Save handle cleanup failed: " + "; ".join(close_errors)
        return None

    def _validate_output_candidate(
        self, candidate_path: str, *, dir_fd: Optional[int] = None
    ) -> tuple[int, int, str]:
        """Validate bytes and retain their descriptor, size, and digest."""
        if dir_fd is None:
            raise RuntimeError("PDF candidate validation requires a bound directory")
        flags = os.O_RDONLY | os.O_NOFOLLOW
        if hasattr(os, "O_CLOEXEC"):
            flags |= os.O_CLOEXEC
        descriptor: Optional[int] = None
        try:
            descriptor = os.open(candidate_path, flags, dir_fd=dir_fd)
            os.set_inheritable(descriptor, False)
            metadata = os.fstat(descriptor)
            if not stat.S_ISREG(metadata.st_mode):
                raise RuntimeError("candidate is not a regular file")
            if metadata.st_uid != os.geteuid():
                raise RuntimeError("candidate is not owned by the current user")
            if metadata.st_size <= 0:
                raise RuntimeError("candidate size must be greater than zero")
            if metadata.st_size > _MAX_PDF_CANDIDATE_BYTES:
                raise RuntimeError(
                    "candidate size exceeds the publication limit of "
                    f"{_MAX_PDF_CANDIDATE_BYTES} bytes"
                )

            remaining = metadata.st_size
            chunks = []
            while remaining:
                chunk = os.read(descriptor, min(1024 * 1024, remaining))
                if not chunk:
                    raise RuntimeError("candidate ended before its validated size")
                chunks.append(chunk)
                remaining -= len(chunk)
            if os.read(descriptor, 1):
                raise RuntimeError("candidate grew beyond its validated size")
            os.lseek(descriptor, 0, os.SEEK_SET)
            candidate_bytes = b"".join(chunks)

            with fitz.open(stream=candidate_bytes, filetype="pdf") as candidate:
                if not candidate.is_pdf or candidate.page_count < 1:
                    raise RuntimeError("candidate is not a non-empty PDF")
                candidate_pages = candidate.page_count
                candidate_texts = []
                for page in candidate:
                    candidate_texts.append(page.get_text())
            with fitz.open(self._working_path) as source:
                source_pages = source.page_count
            if candidate_pages != source_pages:
                raise RuntimeError(
                    f"candidate page count changed from {source_pages} to "
                    f"{candidate_pages}"
                )
            with pikepdf.open(BytesIO(candidate_bytes)) as candidate_pdf:
                if len(candidate_pdf.pages) != source_pages:
                    raise RuntimeError("candidate page tree is inconsistent")

            if self._require_output_text_layer:
                self._validate_output_text_layers(candidate_texts)
            if self._bytes_are_identical_to_file(candidate_bytes, self.file_path):
                raise RuntimeError(
                    "Remediated output is byte-identical to the original input; "
                    "refusing to publish a no-op remediation."
                )
        except Exception as e:
            if descriptor is not None:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            raise RuntimeError(
                f"Remediated output candidate failed PDF validation: {e}"
            ) from e

        return descriptor, metadata.st_size, hashlib.sha256(candidate_bytes).hexdigest()

    @staticmethod
    def _bytes_are_identical_to_file(candidate_bytes: bytes, path: str) -> bool:
        """Compare in-memory validated bytes with a file in bounded chunks."""
        if len(candidate_bytes) != os.path.getsize(path):
            return False
        offset = 0
        with open(path, "rb") as source:
            while True:
                source_chunk = source.read(1024 * 1024)
                if not source_chunk:
                    return offset == len(candidate_bytes)
                next_offset = offset + len(source_chunk)
                if candidate_bytes[offset:next_offset] != source_chunk:
                    return False
                offset = next_offset

    @staticmethod
    def _files_are_identical(first_path: str, second_path: str) -> bool:
        """Compare two files byte-for-byte without loading them into memory."""
        if os.path.getsize(first_path) != os.path.getsize(second_path):
            return False
        with open(first_path, "rb") as first, open(second_path, "rb") as second:
            while True:
                first_chunk = first.read(1024 * 1024)
                second_chunk = second.read(1024 * 1024)
                if first_chunk != second_chunk:
                    return False
                if not first_chunk:
                    return True

    def _remove_candidate_directory(
        self,
        candidate_dir: str,
        candidate_name: str,
        candidate_dir_fd: Optional[int],
        output_dir_fd: int,
        candidate_identity: Optional[tuple[int, int]],
    ) -> Optional[str]:
        """Remove only expected candidate entries through retained descriptors."""
        errors = []
        if candidate_dir_fd is not None:
            for filename in ("candidate.pdf", "candidate.html"):
                try:
                    os.unlink(filename, dir_fd=candidate_dir_fd)
                except FileNotFoundError:
                    pass
                except Exception as e:
                    errors.append(f"could not unlink {filename}: {e}")

        try:
            current = os.stat(
                candidate_name,
                dir_fd=output_dir_fd,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            if candidate_dir_fd is not None:
                errors.append(
                    "candidate child is no longer reachable by its bound name"
                )
        except Exception as e:
            errors.append(f"could not verify candidate child identity: {e}")
        else:
            current_identity = (current.st_dev, current.st_ino)
            if candidate_identity is None or current_identity != candidate_identity:
                errors.append(
                    "candidate child identity changed; replacement not removed"
                )
            elif errors:
                pass
            else:
                try:
                    os.rmdir(candidate_name, dir_fd=output_dir_fd)
                except Exception as e:
                    errors.append(f"could not remove candidate directory: {e}")

        if not errors:
            return None
        cleanup_error = (
            "Candidate cleanup failed; private candidate directory retained at "
            f"'{candidate_dir}' for operator cleanup: {'; '.join(errors)}"
        )
        logger.error(cleanup_error)
        self.result.warnings.append(cleanup_error)
        return cleanup_error

    def _write_pdf_output(self, document: Any, output_path: str) -> None:
        """Write the current PDF state to ``output_path``."""

        if self.config.use_supplied_fixes:
            # Replay only the selected edits on the original existing tag tree.
            # Broad content tagging would also reapply unselected/rejected fixes.
            if (
                not self._pikepdf_doc
                or self._generated_structure
                or self._pending_image_equations
            ):
                raise ValueError("reviewed_pdf_scope_unsupported")
            self._pikepdf_doc.save(output_path)
            return

        if self._semantic_recovery_evidence is not None:
            data = Path(self._working_path).read_bytes()
            if (
                hashlib.sha256(data).hexdigest()
                != self._semantic_recovery_evidence.output_sha256
            ):
                raise ValueError("Reviewed PDF candidate changed before publication")
            Path(output_path).write_bytes(data)
            return

        # If we modified the structure tree with pikepdf, save with pikepdf
        # This is critical because PyMuPDF cannot save structure tree changes
        if self._structure_modified and self._pikepdf_doc:
            logger.info("Saving PDF with pikepdf (structure tree was modified)")
            working_pdf = self._pikepdf_doc
            working_struct_tree = self._struct_tree
            working_fitz = self._pdf
            transaction_fitz = None
            verification_output_path: Optional[str] = None
            try:
                pending_requests = [
                    staged.pending_association
                    for _, staged in self._pending_image_equations
                    if staged.pending_association is not None
                ]
                occurrence_keys = [
                    (
                        int(pending.page_number),
                        int(pending.image_xref),
                        int(pending.image_index),
                        int(pending.occurrence_ordinal),
                        str(pending.occurrence_id),
                        (
                            str(pending.locator.region_id)
                            if isinstance(pending, PendingScannedRegionAssociation)
                            else ""
                        ),
                    )
                    for pending in pending_requests
                ]
                if len(occurrence_keys) != len(set(occurrence_keys)):
                    raise RuntimeError("Duplicate pending image-equation occurrence")

                region_requests = [
                    pending
                    for pending in pending_requests
                    if isinstance(pending, PendingScannedRegionAssociation)
                ]
                region_ids = [pending.locator.region_id for pending in region_requests]
                if len(region_ids) != len(set(region_ids)):
                    raise RuntimeError("Duplicate pending scanned-equation region")
                if len(region_requests) > _MAX_SCANNED_REGION_ASSOCIATIONS:
                    raise RuntimeError("Too many pending scanned-equation regions")
                regions_per_page: Dict[int, int] = {}
                for pending in region_requests:
                    page_number = int(pending.page_number)
                    regions_per_page[page_number] = (
                        regions_per_page.get(page_number, 0) + 1
                    )
                if any(
                    count > _MAX_SCANNED_REGION_ASSOCIATIONS_PER_PAGE
                    for count in regions_per_page.values()
                ):
                    raise RuntimeError(
                        "Too many pending scanned-equation regions on one page"
                    )
                if len(regions_per_page) > _MAX_SCANNED_REGION_PAGES:
                    raise RuntimeError(
                        "Too many pages with pending scanned-equation regions"
                    )
                for left_index, left in enumerate(region_requests):
                    for right in region_requests[left_index + 1 :]:
                        if left.page_number != right.page_number:
                            continue
                        left_box = left.locator.pixel_bbox
                        right_box = right.locator.pixel_bbox
                        overlaps = not (
                            left_box[2] <= right_box[0]
                            or right_box[2] <= left_box[0]
                            or left_box[3] <= right_box[1]
                            or right_box[3] <= left_box[1]
                        )
                        if overlaps:
                            raise RuntimeError(
                                "Overlapping pending scanned-equation regions"
                            )

                if pending_requests:
                    transaction_bytes = BytesIO()
                    self._pikepdf_doc.save(transaction_bytes)
                    transaction_bytes.seek(0)
                    working_pdf = pikepdf.open(transaction_bytes)
                    working_struct_tree = PDFStructureTree(working_pdf)
                    transaction_fitz = fitz.open(
                        stream=transaction_bytes.getvalue(), filetype="pdf"
                    )
                    working_fitz = transaction_fitz

                if region_requests:
                    preflight_scanned_region_render_budget(
                        working_fitz, regions_per_page
                    )

                working_pending_requests = []
                for pending in pending_requests:
                    occurrences = _displayed_image_occurrences(
                        working_fitz[pending.page_number - 1], pending.page_number
                    )
                    expected_bbox = (
                        pending.working_parent_bbox
                        if isinstance(pending, PendingScannedRegionAssociation)
                        else pending.bbox
                    )
                    matches = [
                        occurrence
                        for occurrence in occurrences
                        if occurrence["image_index"] == pending.image_index
                        and occurrence["occurrence_ordinal"]
                        == pending.occurrence_ordinal
                        and all(
                            abs(left - right) <= 1e-6
                            for left, right in zip(occurrence["bbox"], expected_bbox)
                        )
                    ]
                    if len(matches) != 1:
                        raise RuntimeError("Pending occurrence changed in transaction")
                    occurrence = matches[0]
                    image_bytes = working_fitz.extract_image(
                        occurrence["image_xref"]
                    ).get("image")
                    if not isinstance(image_bytes, bytes):
                        raise RuntimeError(
                            "Pending image source changed in transaction"
                        )
                    image_sha256 = hashlib.sha256(image_bytes).hexdigest()
                    if isinstance(pending, PendingScannedRegionAssociation):
                        if image_sha256 != pending.locator.source_sha256:
                            raise RuntimeError(
                                "Pending scanned-region source changed in transaction"
                            )
                        infos = list(
                            working_fitz[pending.page_number - 1].get_image_info(
                                xrefs=True
                            )
                        )
                        try:
                            transform = tuple(
                                float(value)
                                for value in infos[occurrence["image_index"]][
                                    "transform"
                                ]
                            )
                        except Exception as exc:
                            raise RuntimeError(
                                "Pending scanned-region transform changed in transaction"
                            ) from exc
                        if any(
                            abs(left - right) > 1e-6
                            for left, right in zip(
                                transform, pending.working_occurrence.transform
                            )
                        ):
                            raise RuntimeError(
                                "Pending scanned-region transform changed in transaction"
                            )
                        working_pending_requests.append(
                            replace(
                                pending,
                                working_occurrence=WorkingEquationRegionOccurrence(
                                    page_number=pending.page_number,
                                    image_xref=occurrence["image_xref"],
                                    image_index=occurrence["image_index"],
                                    occurrence_ordinal=occurrence["occurrence_ordinal"],
                                    bbox=tuple(occurrence["bbox"]),
                                    occurrence_id=occurrence["occurrence_id"],
                                    transform=transform,
                                ),
                            )
                        )
                    else:
                        working_pending_requests.append(
                            replace(
                                pending,
                                image_xref=occurrence["image_xref"],
                                occurrence_id=occurrence["occurrence_id"],
                                image_stream_sha256=image_sha256,
                            )
                        )

                # Apply pending bookmarks via pikepdf BEFORE saving
                # (PyMuPDF's set_toc changes are lost when saving with pikepdf)
                if self._pending_bookmarks and working_struct_tree:
                    logger.info(
                        f"Adding {len(self._pending_bookmarks)} bookmarks via pikepdf"
                    )
                    working_struct_tree.add_bookmarks(self._pending_bookmarks)

                # Tag content streams with BDC/EMC markers and build ParentTree
                try:
                    tagger = ContentTaggerV2(
                        working_pdf,
                        working_fitz,
                        excluded_image_occurrences=working_pending_requests,
                        order_generated_structure=getattr(
                            self, "_generated_structure", False
                        ),
                    )
                    stats = tagger.tag_all_pages()
                    self._content_tagger_stats = stats
                    tagged = stats.get("blocks_matched", 0) + stats.get(
                        "blocks_created", 0
                    )
                    if tagged:
                        logger.info(
                            "Content streams tagged with BDC/EMC markers (v2): "
                            "%d pages, %d matched, %d created",
                            stats.get("pages_processed", 0),
                            stats.get("blocks_matched", 0),
                            stats.get("blocks_created", 0),
                        )
                    else:
                        # Tagging nothing is a silent failure: the structure
                        # tree ends up unreachable from page content, so the
                        # document reads as tagged but is not navigable.
                        logger.warning(
                            "ContentTaggerV2 marked no content across %d page(s); "
                            "structure tree will not be reachable from page "
                            "content",
                            stats.get("pages_processed", 0),
                        )
                except (FontTextBindingError, OCRFormFlatteningError):
                    # Authoritative source refusals must never enter the old
                    # tagger, including when optional fix scoring is disabled.
                    raise
                except Exception as e:
                    if self._pending_image_equations:
                        raise RuntimeError(
                            "ContentTaggerV2 failed before exact image-equation "
                            "association"
                        ) from e
                    logger.warning(f"ContentTaggerV2 failed, falling back to v1: {e}")
                    try:
                        tagger_v1 = ContentTagger(self._pikepdf_doc)
                        tagger_v1.tag_all_pages()
                        logger.info(
                            "Content streams tagged with BDC/EMC markers (v1 fallback)"
                        )
                    except Exception as e2:
                        logger.warning(
                            f"Content stream tagging failed (non-fatal): {e2}"
                        )

                association_indices = sorted(
                    range(len(self._pending_image_equations)),
                    key=lambda index: (
                        int(working_pending_requests[index].page_number),
                        float(working_pending_requests[index].bbox[1]),
                        float(working_pending_requests[index].bbox[0]),
                        int(working_pending_requests[index].image_index),
                        int(working_pending_requests[index].occurrence_ordinal),
                    ),
                )
                staged_associations = []
                associated_pending_requests = []
                for pending_index in association_indices:
                    issue, staged = self._pending_image_equations[pending_index]
                    pending = staged.pending_association
                    if pending is None:
                        raise RuntimeError(
                            "Missing typed image-equation association request"
                        )
                    working_pending = working_pending_requests[pending_index]
                    if isinstance(working_pending, PendingScannedRegionAssociation):
                        association = associate_scanned_region_formula(
                            working_pdf,
                            working_fitz,
                            working_pending,
                        )
                    else:
                        association = associate_image_formula(
                            working_pdf,
                            working_fitz,
                            working_pending,
                        )
                        if not association.success:
                            raise RuntimeError(
                                "Exact image-equation association failed: "
                                f"{association.error or 'unknown'}"
                            )
                    staged_associations.append((issue, staged, association))
                    associated_pending_requests.append(working_pending)

                output_parent = Path(output_path).parent
                output_parent.mkdir(parents=True, exist_ok=True)
                verification_fd, verification_output_path = tempfile.mkstemp(
                    prefix=f".{Path(output_path).name}.verify-",
                    suffix=".pdf",
                    dir=str(output_parent),
                )
                os.close(verification_fd)
                working_pdf.save(verification_output_path)
                allowed_region_mcids: Dict[tuple[int, int], set[int]] = {}
                for association_index, (_, _, association) in enumerate(
                    staged_associations
                ):
                    working_pending = associated_pending_requests[association_index]
                    if not isinstance(working_pending, PendingScannedRegionAssociation):
                        continue
                    key = (
                        int(working_pending.page_number),
                        int(working_pending.image_xref),
                    )
                    allowed_region_mcids.setdefault(key, set()).add(
                        int(association.mcid)
                    )
                for association_index, (issue, staged, association) in enumerate(
                    staged_associations
                ):
                    working_pending = associated_pending_requests[association_index]
                    if isinstance(working_pending, PendingScannedRegionAssociation):
                        key = (
                            int(working_pending.page_number),
                            int(working_pending.image_xref),
                        )
                        verified = verify_scanned_region_formula_association(
                            verification_output_path,
                            working_pending,
                            association,
                            allowed_region_mcids=allowed_region_mcids[key],
                        )
                    else:
                        verified = verify_image_formula_association(
                            verification_output_path, working_pending, association
                        )
                    if not verified:
                        raise RuntimeError(
                            "Post-save image-equation association verification failed"
                        )
                expected_table_cells = int(
                    getattr(self, "_table_expected_bound_cells", 0)
                )
                if expected_table_cells and not TableTagger.verify_file(
                    verification_output_path, expected_table_cells
                ):
                    raise RuntimeError(
                        "Post-save table association verification failed"
                    )
                verified_contracts = []
                for association_index, (issue, staged, association) in enumerate(
                    staged_associations
                ):
                    working_pending = associated_pending_requests[association_index]
                    try:
                        contract = _visual_equation_contract(
                            verification_output_path,
                            working_pending,
                            association,
                        )
                    except (TypeError, ValueError) as exc:
                        raise RuntimeError(
                            "Verified image equation provenance contract failed"
                        ) from exc
                    verified_contracts.append((issue, staged, association, contract))
                if transaction_fitz is not None:
                    transaction_fitz.close()
                    transaction_fitz = None
                os.replace(verification_output_path, output_path)
                verification_output_path = None
                self._verified_image_equations = verified_contracts
                if working_pdf is not self._pikepdf_doc:
                    original_pdf = self._pikepdf_doc
                    self._pikepdf_doc = working_pdf
                    self._struct_tree = working_struct_tree
                    try:
                        original_pdf.close()
                    except Exception as close_error:
                        logger.warning(
                            "Saved PDF committed but prior pikepdf handle did not "
                            "close cleanly: %s",
                            close_error,
                        )
                logger.info("Successfully saved PDF with structure tree modifications")
            except Exception as e:
                if verification_output_path is not None:
                    Path(verification_output_path).unlink(missing_ok=True)
                if transaction_fitz is not None:
                    transaction_fitz.close()
                if working_pdf is not self._pikepdf_doc:
                    working_pdf.close()
                if isinstance(e, (FontTextBindingError, OCRFormFlatteningError)):
                    from .score_measurement import MeasurementError

                    reason = (
                        "source_text_mapping_unavailable"
                        if isinstance(e, FontTextBindingError)
                        and e.code == "source_text_mapping_unavailable"
                        else "source_text_scope_unsupported"
                    )
                    raise MeasurementError(reason) from None
                logger.error(f"Failed to save with pikepdf: {e}")
                if getattr(self, "_table_expected_bound_cells", 0):
                    self._rollback_provisional_table_fixes()
                    if not self._has_only_table_issues():
                        return self._write_pdf_output(document, output_path)
                    raise
                if self._pending_image_equations:
                    self._verified_image_equations = []
                    raise
                # Fall back to PyMuPDF
                document.save(output_path, garbage=4, deflate=True)
        else:
            # Use PyMuPDF for non-structure changes (metadata, bookmarks)
            document.save(output_path, garbage=4, deflate=True)

    def _rollback_provisional_table_fixes(self) -> None:
        """Restore the pre-table PDF and move provisional fixes to review."""
        provisional_ids = set(getattr(self, "_table_fixed_issue_ids", set()))
        current_pdf = self._pikepdf_doc
        previous_pdf = getattr(self, "_pre_table_pikepdf_doc", None)
        if previous_pdf is not None:
            self._pikepdf_doc = previous_pdf
            self._struct_tree = PDFStructureTree(previous_pdf)
        self._pre_table_pikepdf_doc = None
        self._structure_modified = getattr(self, "_pre_table_structure_modified", False)
        self._table_expected_bound_cells = 0
        self._table_fixed_issue_ids = set()
        if current_pdf is not None and current_pdf is not previous_pdf:
            current_pdf.close()

        self.result.fixed_issues = [
            fixed
            for fixed in self.result.fixed_issues
            if fixed.issue_id not in provisional_ids
        ]
        self.result.fixed_count = len(self.result.fixed_issues)
        manual_ids = {manual.issue_id for manual in self.result.manual_issues}
        for issue in self.issues:
            if issue.id not in provisional_ids or issue.id in manual_ids:
                continue
            self._record_table_safety_refusal(issue, TABLE_STRUCTURE_NOT_VERIFIED)
            issue.metadata["remediation_error_code"] = TABLE_STRUCTURE_NOT_VERIFIED
            self._add_manual_issue(
                issue,
                reason=TABLE_STRUCTURE_NOT_VERIFIED,
                recommendation=(
                    "Verify the table's real cell content and structure manually."
                ),
            )

    def _discard_failed_table_output(self, output_path: str) -> None:
        """Quarantine a table remediation's published output after it failed."""
        self._quarantine_failed_output(output_path, "table")

    def _quarantine_failed_output(self, output_path: str, label: str) -> None:
        """Move exactly the output bytes this remediation task published aside.

        ``label`` names what failed, for the log and warning text. Output the
        task did not publish is never touched, and nothing is deleted: the
        entry is renamed into a private directory beside the destination.
        """
        source = Path(self.file_path)
        destination = Path(output_path)
        configured_directory = (
            Path(self.config.output_directory)
            if self.config.output_directory
            else source.parent
        )
        try:
            resolved_directory = configured_directory.resolve(strict=False)
            resolved_parent = destination.parent.resolve(strict=False)
            resolved_source = source.resolve(strict=False)
        except OSError as exc:
            logger.warning("Could not resolve failed %s output safely: %s", label, exc)
            return

        candidate = resolved_parent / destination.name
        try:
            candidate.relative_to(resolved_directory)
        except ValueError:
            logger.warning(
                "Refusing to remove failed %s output outside its directory: %s",
                label,
                output_path,
            )
            return
        if candidate == resolved_source:
            logger.warning("Refusing to remove the source PDF: %s", candidate)
            return
        binding = self._published_output_binding
        if binding is None or binding[0] != str(candidate):
            return
        parent_fd: Optional[int] = None
        output_fd: Optional[int] = None
        quarantine_dir_fd: Optional[int] = None
        quarantine_path: Optional[Path] = None
        quarantined_entry = False
        descriptor_matched_task = False
        try:
            self._require_descriptor_publication_support()
            parent_fd = self._open_bound_directory(
                str(resolved_parent), purpose=f"failed {label} output directory"
            )
            quarantine_name, quarantine_identity = self._create_candidate_directory(
                parent_fd,
                prefix=f".{candidate.stem}.failed-output-",
            )
            quarantine_path = resolved_parent / quarantine_name / "output"
            quarantine_dir_fd = self._open_bound_directory(
                quarantine_name,
                purpose="failed output quarantine",
                dir_fd=parent_fd,
                expected_mode=0o700,
            )
            quarantine_metadata = os.fstat(quarantine_dir_fd)
            if (
                quarantine_metadata.st_dev,
                quarantine_metadata.st_ino,
            ) != quarantine_identity:
                raise RuntimeError("Failed output quarantine identity changed")
            # Atomically claim the current entry in a private directory. No
            # quarantined pathname is later unlinked: portable POSIX APIs
            # cannot bind pathname deletion atomically to a verified inode.
            os.rename(
                candidate.name,
                "output",
                src_dir_fd=parent_fd,
                dst_dir_fd=quarantine_dir_fd,
            )
            quarantined_entry = True
            self.result.output_file = None
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            output_fd = os.open("output", flags, dir_fd=quarantine_dir_fd)
            metadata = os.fstat(output_fd)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or (metadata.st_dev, metadata.st_ino) != binding[1:3]
                or _descriptor_sha256(output_fd) != binding[3]
            ):
                logger.warning(
                    "Refusing to remove failed %s output whose identity changed: %s",
                    label,
                    candidate,
                )
                return
            descriptor_matched_task = True
            self._published_output_binding = None
        except FileNotFoundError:
            return
        except (OSError, RuntimeError) as exc:
            logger.warning("Could not verify failed %s output safely: %s", label, exc)
            return
        finally:
            if quarantined_entry and quarantine_dir_fd is not None:
                self._published_output_binding = None
                warning = (
                    f"Failed {label} cleanup retained unverified output at "
                    f"'{quarantine_path}' rather than deleting mutable pathname bytes"
                )
                if descriptor_matched_task:
                    warning += "; retained descriptor initially matched task ownership"
                logger.warning(warning)
                self.result.warnings.append(warning)
            for descriptor in (output_fd, quarantine_dir_fd, parent_fd):
                if descriptor is not None:
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass

    # Issue types ContentTaggerV2 always resolves when it completes, and
    # those it only resolves when it actually tagged content blocks
    # (an empty tagging pass leaves the ParentTree /Nums empty).
    _TAGGER_FIXED_ALWAYS = frozenset(["missing_document_root"])
    _TAGGER_FIXED_IF_TAGGED = frozenset(
        ["missing_content_marking", "empty_parent_tree"]
    )

    def _reconcile_content_tagger_fixes(self) -> None:
        """Move manual issues that ContentTaggerV2 actually fixed to the
        fixed bucket (issue #48).

        Phase 1 files the scanner's document-level structure findings as
        manual because no per-issue fixer handles them, but the tagger
        resolves exactly these during save: content marking (BDC/EMC),
        ParentTree /Nums and /Document root. PDF/UA declaration remains manual.
        Reclassification is driven by the tagger's own stats, so a v1
        fallback or tagger failure leaves the issues manual.
        """
        stats = self._content_tagger_stats
        if stats is None:
            return

        tagged = stats.get("blocks_matched", 0) + stats.get("blocks_created", 0)
        handled = set(self._TAGGER_FIXED_ALWAYS)
        if tagged > 0:
            handled |= self._TAGGER_FIXED_IF_TAGGED

        issues_by_id = {issue.id: issue for issue in self.issues}
        remaining_manual = []
        for manual in self.result.manual_issues:
            issue_type = manual.metadata.get("issue_type", "")
            original = issues_by_id.get(manual.issue_id)
            if issue_type not in handled or original is None:
                remaining_manual.append(manual)
                continue

            self.result.manual_count -= 1
            confidence = self._confidence.calculate(FixMethod.RULE, verified=True)
            self._add_fixed_issue(
                original,
                fixed_content=(
                    f"Resolved by content tagging pass: {issue_type.replace('_', ' ')}"
                ),
                fix_method=FixMethod.RULE.value,
                confidence=confidence,
                needs_review=self._confidence.needs_review(confidence),
                wcag_criteria=self._wcag_map.get(original.category),
                page_number=original.metadata.get("page_number"),
            )
            logger.info(
                "Reclassified manual issue as fixed by ContentTagger: %s (%s)",
                manual.issue_id,
                issue_type,
            )
        self.result.manual_issues = remaining_manual

    def _reconcile_verified_image_equations(self) -> None:
        """Promote only image equations proven in the reopened saved candidate."""
        if not self._verified_image_equations:
            return
        remaining_manual = list(self.result.manual_issues)
        for verified in self._verified_image_equations:
            if len(verified) != 4:
                continue
            issue, staged, association, contract = verified
            if not getattr(association, "success", False):
                continue
            if not isinstance(
                contract, (PrintedEquationContract, HandwrittenEquationContract)
            ):
                continue
            matching = [
                manual for manual in remaining_manual if manual.issue_id == issue.id
            ]
            if len(matching) != 1:
                continue
            remaining_manual.remove(matching[0])
            self.result.manual_count -= 1
            evidence = (
                {
                    "evidence_kind": "printed_equation_consensus_v1",
                    **asdict(staged.verification_evidence),
                }
                if isinstance(
                    staged.verification_evidence, PrintedEquationConsensusEvidence
                )
                else asdict(staged.verification_evidence)
            )
            pending = staged.pending_association
            source_locator = (
                pending.locator.model_dump(mode="json")
                if isinstance(pending, PendingScannedRegionAssociation)
                else None
            )
            self._add_fixed_issue(
                issue,
                fixed_content=staged.aria_label,
                fix_method="ai_vision",
                confidence=min(float(staged.confidence), 0.55),
                needs_review=True,
                provider_used=staged.provider_used,
                model_used=staged.model_used,
                source_kind="image_equation",
                source_locator=source_locator,
                verification_evidence=evidence,
                visual_semantic_contract=contract,
                wcag_criteria="1.1.1",
                page_number=staged.page_number,
            )
            self._promote_deferred_alt_text(issue, staged, remaining_manual)
        self.result.manual_issues = remaining_manual

    def _promote_deferred_alt_text(
        self, equation_issue: RemediationIssue, staged: Any, remaining_manual: list
    ) -> None:
        """Give the held alt-text finding the verified equation's description.

        The finding is promoted only when this exact draw's equation contract was
        verified in the saved candidate. The new fix carries no source kind: the
        equation fix is the review-gated record for the draw, and a second gated
        record would claim the same occurrence twice. It stays flagged for human
        review at the equation's own confidence ceiling, and the saved-file
        rescan still has to credit the description before it counts.
        """
        from .pdf_image_finding_identity import occurrence_identity

        identity = occurrence_identity(equation_issue.metadata)
        holds = getattr(self, "_equation_holds", None)
        hold = holds.get(identity) if holds and identity is not None else None
        if hold is None or hold.state != "pending" or hold.alt_text_issue is None:
            return
        alt_issue = hold.alt_text_issue
        matching = [
            manual
            for manual in remaining_manual
            if manual.issue_id == alt_issue.id
            and manual.reason == _EQUATION_ALT_TEXT_DEFERRED
        ]
        if len(matching) != 1:
            return
        remaining_manual.remove(matching[0])
        self.result.manual_count -= 1
        self._add_fixed_issue(
            alt_issue,
            fixed_content=staged.aria_label,
            fix_method="ai_vision",
            confidence=min(float(staged.confidence), 0.55),
            notes="Alternative text taken from the verified equation reading.",
            needs_review=True,
            provider_used=staged.provider_used,
            model_used=staged.model_used,
            wcag_criteria="1.1.1",
            page_number=staged.page_number,
        )

    def _reload_pikepdf_doc(self) -> None:
        """Reload the pikepdf document handle from disk.

        Called after an external tool (e.g. TableTagger) has saved changes
        directly to the working copy with its own pikepdf handle. Without
        this reload, _save_document() would overwrite those changes with the
        stale in-memory state.
        """
        if self._pikepdf_doc:
            try:
                self._pikepdf_doc.close()
            except Exception:
                pass

        try:
            self._pikepdf_doc = pikepdf.open(self._working_path)
            self._struct_tree = PDFStructureTree(self._pikepdf_doc)
            logger.debug("Reloaded pikepdf document after external modification")
        except Exception as e:
            logger.error("Failed to reload pikepdf document: %s", e)
            self._pikepdf_doc = None
            self._struct_tree = None

    def can_auto_fix(self, issue: RemediationIssue) -> bool:
        """
        Determine if an issue can be automatically fixed.

        With pikepdf, we can now do DIRECT PDF fixes:
        - Language: Set /Lang in PDF Catalog
        - Title: Set dc:title in metadata + DisplayDocTitle
        - Navigation: Add bookmarks/outline
        - Structure: Add structure tags (H1-H6, Table, etc.) + create structure tree
        - Alt text: Embed directly in Figure structure elements
        - Heading: Add H1-H6 structure tags
        """
        if issue.category not in self.AUTO_FIXABLE_CATEGORIES:
            return False

        if issue.category == IssueCategory.LANGUAGE:
            return True  # Can always set language in Catalog

        if issue.category == IssueCategory.TITLE:
            return True  # Can always set title in metadata

        if issue.category == IssueCategory.NAVIGATION:
            # Can add bookmarks if we have heading info or just need outline
            return True  # Always fixable - we can add basic outline

        if issue.category == IssueCategory.STRUCTURE:
            # Can create/tag document structure with pikepdf
            issue_type = issue.metadata.get("issue_type")
            if issue_type in [
                "missing_tags",
                "missing_headings",
                "missing_structure",
                "missing_structure_tree",
                "empty_structure_tree",
                "not_marked_tagged",
                # Specialist module issue types
                "missing_role_map",
                "incomplete_role_map",
                "missing_tounicode",
                *MATH_SPECIALIST_ISSUE_TYPES,
            ]:
                return bool(self._struct_tree)  # Need pikepdf for structure fixes
            return False

        if issue.category == IssueCategory.ALT_TEXT:
            # With pikepdf, we can embed alt text directly in PDF structure
            # Requires either AI for generating alt text or existing alt text in metadata
            if self._struct_tree:
                return (
                    self.config.use_ai
                    or self.config.fix_alt_text
                    or bool(
                        issue.metadata.get("suggested_alt_text")
                        or issue.metadata.get("generated_alt_text")
                    )
                )
            # Fall back to HTML alternative if no pikepdf
            return self.config.use_ai or self.config.fix_alt_text

        if issue.category == IssueCategory.HEADING:
            # Can add heading structure tags with pikepdf
            # Even without pikepdf, we can add bookmarks as fallback
            # Heading level defaults to 1 if not specified
            logger.debug(
                f"HEADING can_auto_fix: struct_tree={self._struct_tree is not None}, "
                f"metadata={issue.metadata}"
            )
            return True  # Always fixable - we have bookmarks as fallback

        if issue.category == IssueCategory.READING_ORDER:
            # Reading order fix requires both PyMuPDF and pikepdf
            return HAS_PYMUPDF and HAS_PIKEPDF

        if issue.category == IssueCategory.TABLE:
            # Route through the deterministic preflight/refusal path even
            # when detection dependencies are unavailable.
            return True

        if issue.category == IssueCategory.LIST:
            # List structure tagging requires pikepdf + PyMuPDF for text detection
            return HAS_PYMUPDF and HAS_PIKEPDF

        if issue.category == IssueCategory.FORM:
            # Form field tooltip + tab order fixes require pikepdf
            return HAS_PIKEPDF

        if issue.category == IssueCategory.LINK:
            # Link annotation /Contents fixes require pikepdf
            return HAS_PIKEPDF

        return False

    def apply_fix(
        self, issue: RemediationIssue, document: Any, fix_content: str
    ) -> bool:
        """
        Apply a fix to the PDF document.

        Args:
            issue: The issue being fixed
            document: The PDF document object (PyMuPDF for reading)
            fix_content: The content to apply as the fix

        Returns:
            True if fix was applied successfully
        """
        try:
            if issue.category == IssueCategory.LANGUAGE:
                return self._apply_language_fix(issue, document, fix_content)

            if issue.category == IssueCategory.TITLE:
                return self._apply_title_fix(issue, document, fix_content)

            if issue.category == IssueCategory.NAVIGATION:
                return self._apply_navigation_fix(issue, document, fix_content)

            if issue.category == IssueCategory.STRUCTURE:
                return self._apply_structure_fix(issue, document, fix_content)

            if issue.category == IssueCategory.ALT_TEXT:
                return self._apply_alt_text_fix(issue, document, fix_content)

            if issue.category == IssueCategory.HEADING:
                return self._apply_heading_fix(issue, document, fix_content)

            if issue.category == IssueCategory.READING_ORDER:
                return self._apply_reading_order_fix(issue, document, fix_content)

            if issue.category == IssueCategory.TABLE:
                return self._apply_table_fix(issue, document, fix_content)

            if issue.category == IssueCategory.LIST:
                return self._apply_list_fix(issue, document, fix_content)

            return False

        except Exception as e:
            logger.error(f"Failed to apply fix for issue {issue.id}: {e}")
            return False

    def _apply_language_fix(
        self, issue: RemediationIssue, document: Any, language: str
    ) -> bool:
        """Set PDF document language in Catalog and metadata."""
        try:
            lang_code = language or "en"

            # Use pikepdf to set /Lang in Catalog (the proper way for PDF/UA)
            if self._struct_tree:
                if self._struct_tree.set_document_language(lang_code):
                    self._structure_modified = True
                    logger.info(f"Set PDF /Lang in Catalog to: {lang_code}")
                    return True

            # Fall back to PyMuPDF metadata (less effective but better than nothing)
            metadata = document.metadata
            metadata["language"] = lang_code
            document.set_metadata(metadata)

            logger.info(f"Set PDF language metadata to: {lang_code}")
            return True

        except Exception as e:
            logger.error(f"Error setting PDF language: {e}")
            return False

    def _apply_title_fix(
        self, issue: RemediationIssue, document: Any, title: str
    ) -> bool:
        """Set PDF document title in metadata and ViewerPreferences."""
        try:
            # Try to get a good title
            doc_title = title
            if not doc_title:
                # Try to extract from first page text
                if document and len(document) > 0:
                    try:
                        first_page_text = document[0].get_text("text").strip()
                        if first_page_text:
                            lines = [
                                line.strip()
                                for line in first_page_text.split("\n")
                                if line.strip()
                            ]
                            if lines:
                                doc_title = lines[0][:100]
                    except Exception:
                        pass

            if not doc_title:
                # Use filename as fallback
                doc_title = (
                    Path(self.file_path).stem.replace("_", " ").replace("-", " ")
                )

            # Use pikepdf to set title properly
            if self._struct_tree:
                if self._struct_tree.set_document_title(doc_title):
                    self._structure_modified = True
                    logger.info(f"Set PDF title via pikepdf: {doc_title}")
                    return True

            # Fall back to PyMuPDF metadata
            metadata = document.metadata
            metadata["title"] = doc_title
            document.set_metadata(metadata)

            logger.info(f"Set PDF title in metadata: {doc_title}")
            return True

        except Exception as e:
            logger.error(f"Error setting PDF title: {e}")
            return False

    def _normalize_toc_hierarchy(self, toc: List[List]) -> List[List]:
        """
        Normalize TOC hierarchy to ensure valid levels.

        PyMuPDF requires that:
        - First item must be level 1
        - No level can jump more than 1 from the previous item
        - e.g., [1, 3, 2] is invalid (can't go from 1 to 3)
        - e.g., [1, 2, 3, 2, 1] is valid
        """
        if not toc:
            return toc

        normalized = []
        prev_level = 0

        for item in toc:
            level, title, page = item[0], item[1], item[2]

            # Ensure first item is level 1
            if prev_level == 0:
                level = 1
            # Ensure we don't jump more than 1 level
            elif level > prev_level + 1:
                level = prev_level + 1

            normalized.append([level, title, page])
            prev_level = level

        return normalized

    def _apply_navigation_fix(
        self, issue: RemediationIssue, document: Any, fix_content: str
    ) -> bool:
        """Add bookmarks/outline to PDF based on headings."""
        try:
            headings = issue.metadata.get("headings", [])

            if not headings:
                # Try to detect headings from document
                headings = self._detect_headings(document)

            if not headings:
                logger.warning("No headings found for bookmark creation")
                return False

            # Store bookmarks for pikepdf (will be applied when saving)
            # This is needed because PyMuPDF's set_toc() changes are lost
            # when we save with pikepdf (which we do when structure is modified)
            for heading in headings:
                level = heading.get("level", 1)
                title = heading.get("text", "")[:100]
                page = heading.get("page", 1)

                if title.strip():
                    self._pending_bookmarks.append(
                        {
                            "level": level,
                            "title": title,
                            "page": page,
                        }
                    )

            # Build TOC entries
            new_toc_entries = []
            for heading in headings:
                level = heading.get("level", 1)
                title = heading.get("text", "")[:100]
                page = heading.get("page", 1)
                if title.strip():
                    new_toc_entries.append([level, title, page])

            # Normalize hierarchy to avoid "bad hierarchy level" errors
            new_toc_entries = self._normalize_toc_hierarchy(new_toc_entries)

            # Also set via PyMuPDF for non-structure-modified saves
            toc = document.get_toc()
            toc.extend(new_toc_entries)
            document.set_toc(toc)

            logger.info(f"Added {len(headings)} bookmarks to PDF")
            return True

        except Exception as e:
            logger.error(f"Error adding PDF bookmarks: {e}")
            return False

    def _detect_headings(self, document: Any) -> List[Dict]:
        """Detect headings in PDF based on font size and styling."""
        headings = []

        try:
            for page_num in range(len(document)):
                page = document[page_num]
                blocks = page.get_text("dict")["blocks"]

                for block in blocks:
                    if "lines" not in block:
                        continue

                    for line in block["lines"]:
                        for span in line["spans"]:
                            font_size = span.get("size", 12)
                            text = span.get("text", "").strip()
                            flags = span.get("flags", 0)

                            # Detect headings by size and styling
                            if font_size >= 18 and text:
                                # Likely H1
                                headings.append(
                                    {"level": 1, "text": text, "page": page_num + 1}
                                )
                            elif font_size >= 14 and (flags & 2**4):  # Bold flag
                                # Likely H2
                                headings.append(
                                    {"level": 2, "text": text, "page": page_num + 1}
                                )
                            elif font_size >= 12 and (flags & 2**4) and len(text) < 100:
                                # Likely H3
                                headings.append(
                                    {"level": 3, "text": text, "page": page_num + 1}
                                )

            # Remove duplicates
            seen = set()
            unique_headings = []
            for h in headings:
                key = (h["text"], h["page"])
                if key not in seen:
                    seen.add(key)
                    unique_headings.append(h)

            return unique_headings[:50]  # Limit to 50 headings

        except Exception as e:
            logger.error(f"Error detecting headings: {e}")
            return []

    def _apply_structure_fix(
        self, issue: RemediationIssue, document: Any, fix_content: str
    ) -> bool:
        """Apply structure fixes to PDF.

        Handles:
        - missing_structure_tree: Creates StructTreeRoot via pikepdf
        - empty_structure_tree: Adds basic structure elements
        - not_marked_tagged: Sets MarkInfo.Marked = true
        - missing_tags: Adds bookmarks as navigation fallback
        - missing_headings: Generates accessible HTML
        """
        try:
            issue_type = issue.metadata.get("issue_type")
            logger.info(f"Applying structure fix for issue_type: {issue_type}")

            if issue_type in [
                "missing_structure_tree",
                "empty_structure_tree",
                "not_marked_tagged",
            ]:
                # These are all handled by ensuring structure tree exists AND has content
                # PDFStructureTree.__init__ calls _ensure_struct_tree_root which:
                # 1. Creates StructTreeRoot if missing
                # 2. Sets MarkInfo.Marked = true
                if self._struct_tree:
                    # Structure tree already exists (was created in _load_document)
                    # ContentTagger creates source-bound elements when saving.
                    # A heading belongs to the separate heading pass; adding one
                    # here duplicates it and invents content on empty pages.

                    self._structure_modified = True
                    logger.info(f"Structure tree created/fixed for issue: {issue_type}")
                    return True
                else:
                    logger.warning("pikepdf not available for structure tree creation")
                    return False

            if issue_type == "missing_tags":
                # Add basic document structure - mostly via bookmarks
                return self._apply_navigation_fix(issue, document, fix_content)

            if issue_type == "missing_headings":
                # Generate accessible HTML as alternative
                return self._generate_accessible_html(document)

            return False

        except Exception as e:
            logger.error(f"Error applying structure fix: {e}")
            return False

    @staticmethod
    def _is_ai_alt_quality_review(issue: RemediationIssue) -> bool:
        return (
            issue.metadata.get("issue_type") == "ai_alt_quality_review"
            and issue.metadata.get("assessment_type") == "ai_alt_quality_review"
            and issue.metadata.get("review_only") is True
            and issue.metadata.get("scoring_included") is False
        )

    def _apply_alt_text_fix(
        self, issue: RemediationIssue, document: Any, alt_text: str
    ) -> bool:
        """
        Apply alt text fix by embedding directly in PDF structure tree.

        With pikepdf, we create a Figure structure element with /Alt entry.
        This is the proper PDF/UA way to add alt text - screen readers will
        announce it when encountering the image.

        When nothing can be written into the structure, the finding is refused
        for manual handling. An HTML alternative is not a fix the saved PDF
        carries, so it is never credited in place of one.
        """
        try:
            page_num = issue.metadata.get("page_number", 1)
            image_index = issue.metadata.get("image_index", 0)

            # An existing tagged image must keep its actual content owner.
            # A new root-level Figure cannot describe an already owned draw.
            if self._struct_tree and not self._generated_structure:
                from ..pdf_checks.image_semantics import resolve_image_ownership
                from .pdf_image_finding_identity import _identity

                identity = _identity(issue)
                if not alt_text and (
                    issue.metadata.get("is_decorative") is True
                    or issue.metadata.get("image_type") == "decorative"
                ):
                    return self._refuse_source_binding(
                        issue,
                        "Decorative image artifact conversion requires source-level review.",
                    )
                if identity is None or not alt_text or document is None:
                    return self._refuse_source_binding(
                        issue,
                        "The image occurrence could not be uniquely bound to an existing Figure.",
                    )
                # Other passes may rewrite the staged file while the live
                # document retains its original resource numbers. Inventory
                # the immutable source, then resolve on the live pikepdf owner.
                with fitz.open(self.file_path) as source_document:
                    occurrences = _displayed_image_occurrences(
                        source_document[page_num - 1], page_num
                    )
                matches = [
                    occurrence
                    for occurrence in occurrences
                    if (
                        occurrence["page_number"],
                        occurrence["image_xref"],
                        occurrence["image_index"],
                        occurrence["occurrence_ordinal"],
                        tuple(occurrence["bbox"]),
                        occurrence["occurrence_id"],
                    )
                    == identity
                ]
                if len(matches) != 1:
                    return self._refuse_source_binding(
                        issue,
                        "The image occurrence could not be uniquely bound to an existing Figure.",
                    )
                try:
                    ownership = resolve_image_ownership(
                        self._struct_tree.pdf,
                        self.file_path,
                        page_num - 1,
                        occurrences,
                    )
                    figure = ownership.exclusive_figures.get(
                        matches[0]["occurrence_id"]
                    )
                except Exception:
                    figure = None
                if figure is None or "/Alt" in figure or "/ActualText" in figure:
                    return self._refuse_source_binding(
                        issue,
                        "The existing Figure has ambiguous, shared or unsupported image ownership.",
                    )
                figure["/Alt"] = pikepdf.String(alt_text)
                self._structure_modified = True
                return True

            # Newly generated structure is bound by the content tagger and
            # independently checked after save; no existing owner is replaced.
            # The Figure records the rectangle of the one draw it describes, in
            # default user space, and the tagger binds it to the block that
            # rectangle alone fits. When the occurrence is known but its draw
            # cannot be resolved to one unambiguous, markable drawing operation
            # there is nothing safe to bind the Figure by, so the finding is
            # refused with the reason: no Figure, no HTML sidecar, and the issue
            # is never recorded as fixed. An issue that carries no occurrence
            # identity gets a Figure with no position, which the tagger can only
            # pair by order, so it is written only when the page holds exactly
            # one image draw of any kind.
            from .pdf_image_finding_identity import _identity

            layout_bbox = None
            if _identity(issue) is not None:
                layout_bbox, refusal = self._image_layout_bbox(issue)
                if layout_bbox is None:
                    return self._refuse_source_binding(issue, refusal)
            elif self._struct_tree and alt_text:
                refusal = self._lone_image_refusal(page_num)
                if refusal:
                    return self._refuse_source_binding(issue, refusal)
            if self._struct_tree and alt_text:
                if self._struct_tree.add_alt_text_to_image(
                    page_num=page_num,
                    alt_text=alt_text,
                    image_index=image_index,
                    image_bbox=layout_bbox,
                ):
                    self._structure_modified = True
                    logger.info(
                        f"Embedded alt text directly in PDF structure on page {page_num}: "
                        f"{alt_text[:50]}{'...' if len(alt_text) > 50 else ''}"
                    )
                    return True
                logger.warning(
                    "Failed to embed alt text in structure; refusing the fix "
                    "rather than crediting one the saved PDF would not carry"
                )
                return self._refuse_source_binding(issue, _ALT_TEXT_NOT_EMBEDDED)

            # No structure tree, or no text to embed: nothing would be written
            # into the saved PDF. Recording a fix here would credit a change
            # only an HTML sidecar holds, so the finding is refused instead.
            return self._refuse_source_binding(issue, _ALT_TEXT_NOT_EMBEDDED)

        except Exception as e:
            logger.error(f"Error applying alt text fix: {e}")
            return False

    def _image_layout_bbox(
        self, issue: RemediationIssue
    ) -> tuple[Optional[tuple[float, float, float, float]], str]:
        """Return the rectangle of the one draw this finding describes, or why not.

        The occurrence identity names a displayed image and its ordinal among
        the draws of that image. The draw is the ordinal-th direct ``Do`` of the
        image's resource in the source page content, and its rectangle follows
        from the transformation matrices in force there. That is default user
        space, the space a /BBox is written in and the space the content tagger
        derives for every draw, whatever the page's rotation or crop box.

        The rectangle is returned only when a Figure written with it can be
        bound to this draw and no other. The answer is a refusal reason when:
        the identity matches no single displayed occurrence, or the page's
        direct draws of that image and its displayed occurrences disagree in
        number (``image_draw_unresolved``); the draw sits inside marked content,
        where the tagger makes no block (``image_in_marked_content``); or any
        other image draw on the page overlaps it at the tagger's position
        threshold, so one box would fit both (``image_draw_ambiguous``).
        """
        from .content_tagger_v2 import (
            POSITION_MATCH_IOU,
            _image_draws,
            _rect_iou,
            _resolved_image_do_indices,
        )
        from .pdf_image_finding_identity import _identity

        identity = _identity(issue)
        if identity is None:
            return None, _IMAGE_DRAW_UNRESOLVED
        page_number, xref, _, ordinal = (
            identity[0],
            identity[1],
            identity[2],
            identity[3],
        )
        try:
            with (
                fitz.open(self.file_path) as source_document,
                pikepdf.open(self.file_path, attempt_recovery=False) as source_pdf,
            ):
                occurrences = _displayed_image_occurrences(
                    source_document[page_number - 1], page_number
                )
                matches = [
                    occurrence
                    for occurrence in occurrences
                    if (
                        occurrence["page_number"],
                        occurrence["image_xref"],
                        occurrence["image_index"],
                        occurrence["occurrence_ordinal"],
                        tuple(occurrence["bbox"]),
                        occurrence["occurrence_id"],
                    )
                    == identity
                ]
                displayed = [item for item in occurrences if item["image_xref"] == xref]
                page = source_pdf.pages[page_number - 1]
                ops = list(pikepdf.parse_content_stream(page))
                draws = _resolved_image_do_indices(page, ops, xref)
                if len(matches) != 1 or len(draws) != len(displayed):
                    return None, _IMAGE_DRAW_UNRESOLVED
                if not 0 <= ordinal < len(draws):
                    return None, _IMAGE_DRAW_UNRESOLVED
                images = _image_draws(page, ops)
                chosen = draws[ordinal]
                if chosen not in images:
                    return None, _IMAGE_DRAW_UNRESOLVED
                rect, depth = images[chosen]
                if depth > 0:
                    return None, _IMAGE_IN_MARKED_CONTENT
                for index, (other, _) in images.items():
                    if index != chosen and _rect_iou(rect, other) >= POSITION_MATCH_IOU:
                        return None, _IMAGE_DRAW_AMBIGUOUS
                return rect, ""
        except Exception:
            return None, _IMAGE_DRAW_UNRESOLVED

    def _lone_image_refusal(self, page_number: int) -> str:
        """Return why an unidentified finding cannot get a Figure, or "" if it can.

        A finding with no occurrence identity gets a Figure with no position,
        which the tagger can only pair with a block by order. That is safe only
        when the page holds exactly one image draw of any kind, whatever its
        marked-content depth or spelling, and that draw is one the tagger makes
        a block of. Another image, an artifact among them, would otherwise take
        the description. A page that cannot be read counts as not identified.
        """
        from .content_tagger_v2 import _image_draws

        try:
            with pikepdf.open(self.file_path, attempt_recovery=False) as source_pdf:
                page = source_pdf.pages[page_number - 1]
                images = _image_draws(page, list(pikepdf.parse_content_stream(page)))
        except Exception:
            return _IMAGE_OCCURRENCE_UNIDENTIFIED
        if len(images) != 1:
            return _IMAGE_OCCURRENCE_UNIDENTIFIED
        ((_, depth),) = images.values()
        return _IMAGE_IN_MARKED_CONTENT if depth > 0 else ""

    def _refuse_source_binding(self, issue: RemediationIssue, reason: str) -> bool:
        refusals = getattr(self, "_source_binding_refusals", {})
        refusals[issue.id] = reason
        self._source_binding_refusals = refusals
        return False

    def _reserve_source_text_runs(
        self, page_index: int, texts: List[str], document: Any
    ) -> bool:
        """Reserve whole source runs before adding heading/list candidates."""
        reservations = getattr(self, "_source_text_run_reservations", {})
        reserved = reservations.get(page_index, set())
        tagger = ContentTaggerV2(self._struct_tree.pdf, document)
        bindings = tagger.source_text_bindings(page_index, texts, reserved)
        if bindings is None:
            return False
        reservations.setdefault(page_index, set()).update(bindings)
        self._source_text_run_reservations = reservations
        return True

    def _apply_heading_fix(
        self, issue: RemediationIssue, document: Any, fix_content: str
    ) -> bool:
        """Bind a selected heading level to complete existing source content.

        Existing owners are promoted before the separate whole-run tagging path.
        Bookmarks cannot resolve a structure heading finding.
        """
        try:
            if self._struct_tree:
                pdf = self._struct_tree.pdf
                if (
                    pdf.is_encrypted
                    or any(key in pdf.Root for key in ("/AcroForm", "/Perms"))
                    or any(
                        isinstance(obj, pikepdf.Dictionary)
                        and (
                            obj.get("/Type") == pikepdf.Name.Sig or "/ByteRange" in obj
                        )
                        for obj in pdf.objects
                    )
                ):
                    return self._refuse_source_binding(
                        issue, "Encrypted, signed or form PDF requires source review."
                    )
            page_num = issue.metadata.get("page_number", 1)
            heading_level = issue.metadata.get("suggested_level")
            if type(heading_level) is not int or not 1 <= heading_level <= 6:
                return self._refuse_source_binding(
                    issue, "Explicit intended heading level is required."
                )
            heading_text = issue.metadata.get("text", "")
            heading_bbox = issue.metadata.get("bbox")

            logger.info(
                f"_apply_heading_fix: page={page_num}, level={heading_level}, "
                f"text='{heading_text}', fix_content='{fix_content}', "
                f"struct_tree={self._struct_tree is not None}"
            )

            # Parse fix_content if it contains heading info
            if fix_content and not heading_text:
                heading_text = fix_content
                logger.info(f"Using fix_content as heading_text: '{heading_text}'")

            if not heading_text:
                logger.warning("No heading text available, cannot apply heading fix")
                return False

            if not 1 <= page_num <= len(document):
                return False
            if self._struct_tree and issue.metadata.get("heading_refs"):
                from ..pdf_checks.bound_headings import inventory, promote
                import tempfile
                from hashlib import sha256

                if (
                    issue.metadata.get("heading_source_sha256")
                    != sha256(Path(self.file_path).read_bytes()).hexdigest()
                ):
                    return self._refuse_source_binding(
                        issue, "Heading source checksum changed."
                    )
                with tempfile.NamedTemporaryFile(suffix=".pdf") as source:
                    self._struct_tree.pdf.save(source.name)
                    from ..pdf_review_candidate import _validate_document

                    _validate_document(
                        self._struct_tree.pdf, Path(source.name).read_bytes()
                    )
                    found = inventory(self._struct_tree.pdf, source.name)
                wanted = tuple(tuple(ref) for ref in issue.metadata["heading_refs"])
                matches = [
                    target
                    for target in found.targets
                    if target.refs == wanted and target.eligible
                ]
                if not found.complete or len(matches) != 1:
                    return self._refuse_source_binding(
                        issue, "Complete heading owner could not be verified."
                    )
                promote(matches[0], heading_level)
                issue.metadata["heading_needs_review"] = bool(
                    issue.metadata.get("heading_inferred", True)
                )
                self._structure_modified = True
                return True

            source_lines = [
                " ".join(line.split())
                for line in document[page_num - 1].get_text("text").splitlines()
            ]
            if " ".join(heading_text.split()) not in source_lines:
                logger.warning("Heading text is not a complete source line")
                return self._refuse_source_binding(
                    issue, "Heading text is not a complete source line."
                )

            if self._struct_tree and not self._reserve_source_text_runs(
                page_num - 1, [heading_text], document
            ):
                tagger = ContentTaggerV2(self._struct_tree.pdf, document)
                if tagger.promote_marked_paragraph_prefix(
                    page_num - 1, heading_text, heading_level
                ):
                    self._structure_modified = True
                    return True
                logger.warning("Heading needs a partial text-run split; manual review")
                return self._refuse_source_binding(
                    issue,
                    "Heading cannot be bound to a distinct complete source text run.",
                )

            # Try to add heading structure tag with pikepdf
            if self._struct_tree and heading_text:
                if self._struct_tree.add_heading(
                    page_num=page_num,
                    level=heading_level,
                    text=heading_text,
                    bbox=heading_bbox,
                ):
                    self._structure_modified = True
                    logger.info(
                        f"Added H{heading_level} structure tag on page {page_num}: "
                        f"{heading_text[:50]}{'...' if len(heading_text) > 50 else ''}"
                    )
                    return True
                else:
                    logger.warning(
                        "Failed to add heading structure, falling back to bookmarks"
                    )

            return self._refuse_source_binding(
                issue, "Heading could not be bound to source content."
            )

        except Exception as e:
            logger.error(f"Error applying heading fix: {e}")
            return False

    def _apply_reading_order_fix(
        self, issue: RemediationIssue, document: Any, fix_content: str
    ) -> bool:
        """
        Apply reading order fix using the heuristic strategy.

        Creates a HeuristicStrategy, runs it against the PDF file, and
        records the result metadata on the issue for confidence scoring.
        """
        try:
            page_number = issue.metadata.get("page_number")
            if not isinstance(page_number, int) or isinstance(page_number, bool):
                issue.metadata["reading_order_refusal"] = "reading_order_invalid_page"
                return False
            strategy = getattr(self, "_reading_order_strategy", None)
            if strategy is None:
                strategy = HeuristicStrategy()
                self._reading_order_strategy = strategy
            result: ReadingOrderFixResult = strategy.fix_document(
                self._pikepdf_doc, page_number
            )

            if not result.success:
                logger.info("Reading order fix refused: %s", result.error)
                issue.metadata["reading_order_refusal"] = result.error
                return False

            # Store confidence on issue metadata so _compute_fix_metadata can use it
            issue.metadata["reading_order_confidence"] = result.confidence
            issue.metadata["reading_order_layout"] = result.layout_type.value
            issue.metadata["reading_order_reordered"] = result.reordered_count
            issue.metadata["reading_order_artifacts"] = result.artifacts_marked

            if result.reordered_count > 0:
                self._structure_modified = True
                logger.info(
                    "Reading order fix applied: reordered %d elements, "
                    "marked %d artifacts, layout=%s, confidence=%.2f",
                    result.reordered_count,
                    result.artifacts_marked,
                    result.layout_type.value,
                    result.confidence,
                )
            else:
                logger.info(
                    "Reading order already correct (layout=%s, confidence=%.2f)",
                    result.layout_type.value,
                    result.confidence,
                )

            return True

        except Exception as e:
            logger.error("Error applying reading order fix: %s", e)
            return False

    def _apply_table_fix(
        self, issue: RemediationIssue, document: Any, fix_content: str
    ) -> bool:
        """Apply the prepared table batch only after verified content binding."""
        try:
            if not getattr(self, "_table_batch_prepared", False):
                self._prepare_table_fixes()
            if not getattr(self, "_table_binding_attempted", False):
                self._bind_prepared_tables()
            return issue.id in getattr(self, "_table_fixed_issue_ids", set())

        except Exception as e:
            logger.error("Error applying table fix: %s", e)
            self._record_table_safety_refusal(issue, TABLE_STRUCTURE_NOT_VERIFIED)
            return False

    def _prepare_table_fixes(self) -> None:
        """Preflight table bounds and cache untouched-input detection."""
        if getattr(self, "_table_batch_prepared", False):
            return
        self._table_batch_prepared = True
        self._table_fixed_issue_ids = set()
        self._table_safety_refusals = {}
        self._table_preflight_detection = None
        self._table_binding_attempted = False
        table_issues = [
            issue for issue in self.issues if issue.category == IssueCategory.TABLE
        ]

        try:
            if self._table_preflight_too_complex(table_issues):
                for issue in table_issues:
                    self._record_table_safety_refusal(
                        issue, TABLE_STRUCTURE_TOO_COMPLEX
                    )
                return

            tagger = TableTagger(use_ai=False)
            detection = tagger.detect_tables(self.file_path)
            self._table_preflight_detection = detection
        except Exception as exc:
            logger.error("Table preflight failed closed: %s", exc, exc_info=True)
            for issue in table_issues:
                self._record_table_safety_refusal(issue, TABLE_STRUCTURE_NOT_VERIFIED)
            return
        if detection.error_code == TABLE_STRUCTURE_TOO_COMPLEX:
            for issue in table_issues:
                self._record_table_safety_refusal(issue, TABLE_STRUCTURE_TOO_COMPLEX)
            return
        if not detection.success or not detection.tables:
            for issue in table_issues:
                self._record_table_safety_refusal(issue, TABLE_STRUCTURE_NOT_VERIFIED)

    def _bind_prepared_tables(self) -> None:
        """Bind the uniquely identified issue tables on a transactional clone."""
        self._table_binding_attempted = True
        table_issues = [
            issue for issue in self.issues if issue.category == IssueCategory.TABLE
        ]
        if self._table_safety_refusals:
            return
        detection = self._table_preflight_detection
        if (
            detection is None
            or not detection.success
            or not detection.tables
            or self._pikepdf_doc is None
            or self._pdf is None
        ):
            for issue in table_issues:
                self._record_table_safety_refusal(issue, TABLE_STRUCTURE_NOT_VERIFIED)
            return

        selected: Dict[tuple[int, int], Any] = {}
        issue_tables: Dict[str, Any] = {}
        for issue in table_issues:
            table = self._table_for_issue(issue, detection.tables)
            if table is None:
                self._record_table_safety_refusal(issue, TABLE_STRUCTURE_NOT_VERIFIED)
                continue
            key = (table.page_num, table.table_index)
            selected[key] = table
            issue_tables[issue.id] = table

        if not selected:
            return

        tagger = TableTagger(use_ai=False)
        binding = tagger.bind_tables(
            self._pikepdf_doc,
            self._pdf,
            [selected[key] for key in sorted(selected)],
        )
        if (
            not isinstance(binding, TableTagResult)
            or not binding.success
            or binding.bound_pdf is None
        ):
            for issue_id in issue_tables:
                issue = next(item for item in table_issues if item.id == issue_id)
                self._record_table_safety_refusal(issue, TABLE_STRUCTURE_NOT_VERIFIED)
            return

        previous_pdf = self._pikepdf_doc
        self._pre_table_pikepdf_doc = previous_pdf
        self._pre_table_structure_modified = self._structure_modified
        self._pikepdf_doc = binding.bound_pdf
        self._struct_tree = PDFStructureTree(self._pikepdf_doc)
        self._structure_modified = True
        self._table_expected_bound_cells = binding.total_cells
        self._table_fixed_issue_ids.update(issue_tables)

    @staticmethod
    def _table_for_issue(issue: RemediationIssue, tables: List[Any]) -> Optional[Any]:
        """Resolve an issue to one detected table; ambiguity fails closed."""
        page_number = issue.metadata.get("page_number")
        if page_number is None and issue.location:
            match = re.search(r"Page\s+(\d+)", str(issue.location), re.I)
            page_number = int(match.group(1)) if match else None
        candidates = list(tables)
        if page_number is not None:
            try:
                page_index = int(page_number) - 1
            except (TypeError, ValueError):
                return None
            candidates = [table for table in candidates if table.page_num == page_index]

        table_number = issue.metadata.get("table_number")
        if table_number is None and issue.location:
            match = re.search(r"Table\s+(\d+)", str(issue.location), re.I)
            table_number = int(match.group(1)) if match else None
        if table_number is not None:
            try:
                table_index = int(table_number) - 1
            except (TypeError, ValueError):
                return None
            candidates = [
                table for table in candidates if table.table_index == table_index
            ]
        return candidates[0] if len(candidates) == 1 else None

    def _record_table_safety_refusal(
        self, issue: RemediationIssue, error_code: str
    ) -> None:
        """Record a table safety refusal for manual routing by _process_issue."""
        if not hasattr(self, "_table_safety_refusals"):
            self._table_safety_refusals = {}
        self._table_safety_refusals[issue.id] = error_code

    @classmethod
    def _table_preflight_too_complex(cls, table_issues: List[RemediationIssue]) -> bool:
        """Check every issue and aggregate limits before any structure write."""
        if len(table_issues) > MAX_TABLES:
            return True
        total_cells = 0
        for issue in table_issues:
            issue_cells = 0
            for rows, columns in cls._table_issue_dimension_evidence(issue):
                if rows <= 0 or columns <= 0:
                    # Invalid declarations are not evidence and must never
                    # reduce the aggregate contributed by other issues.
                    continue
                if columns > MAX_TABLE_COLUMNS:
                    return True
                # Multiple declarations for one issue describe the same
                # table. Use the largest evidenced grid rather than adding
                # duplicate metadata representations together.
                issue_cells = max(issue_cells, rows * columns)
            total_cells += issue_cells
            if total_cells > MAX_TABLE_CELLS:
                return True
        return False

    @staticmethod
    def _table_issue_dimension_evidence(
        issue: RemediationIssue,
    ) -> List[tuple[int, int]]:
        """Collect every declared grid so smaller metadata cannot hide risk."""
        evidence: List[tuple[int, int]] = []
        metadata = issue.metadata
        for row_key, column_key in (
            ("rows", "columns"),
            ("rows", "cols"),
            ("row_count", "column_count"),
        ):
            rows = metadata.get(row_key)
            columns = metadata.get(column_key)
            if rows is None or columns is None:
                continue
            try:
                evidence.append((int(rows), int(columns)))
            except (TypeError, ValueError):
                evidence.append((0, 0))

        dimension_pattern = re.compile(
            r"(-?\d+)\s*rows?\s*(?:x|×)\s*(-?\d+)\s*col", re.I
        )
        text_sources = (
            metadata.get("element"),
            issue.element_type,
            issue.location,
        )
        for source in text_sources:
            if source is None:
                continue
            evidence.extend(
                (int(rows), int(columns))
                for rows, columns in dimension_pattern.findall(str(source))
            )

        return evidence

    def _is_table_only_manual_noop(self) -> bool:
        return self._has_only_table_issues() and self.result.manual_count == len(
            self.issues
        )

    def _table_batch_is_too_complex(self) -> bool:
        """Return whether untouched-input preflight blocks the whole batch."""
        refusals = getattr(self, "_table_safety_refusals", {})
        return TABLE_STRUCTURE_TOO_COMPLEX in refusals.values()

    def _complete_table_complexity_refusal(self) -> None:
        """Finish an oversized batch without backup, load, mutation, or output."""
        for issue in self.issues:
            if issue.category != IssueCategory.TABLE:
                self.result.skipped_count += 1
                continue
            issue.metadata["remediation_error_code"] = TABLE_STRUCTURE_TOO_COMPLEX
            self._add_manual_issue(
                issue,
                reason=TABLE_STRUCTURE_TOO_COMPLEX,
                recommendation=(
                    "Simplify or split the table, then verify its structure manually."
                ),
            )
        self.result.warnings.append(
            "Remediation was not started because table_structure_too_complex "
            "was detected."
        )
        self._calculate_scores()
        self.result.complete()

    def _has_only_table_issues(self) -> bool:
        return bool(self.issues) and all(
            issue.category == IssueCategory.TABLE for issue in self.issues
        )

    def _close_documents_without_save(self, document: Any) -> None:
        if not getattr(document, "is_closed", False):
            document.close()
        if self._pikepdf_doc:
            try:
                self._pikepdf_doc.close()
            except Exception:
                pass

    # Bullet characters used for list item detection (includes common PDF
    # text-extraction variants where bullets render as special Unicode).
    _BULLET_CHARS = frozenset("•‣⁃∙◦○●◉◆◇▪▫▸▹►▻–—-*→⮞")

    # Regex for ordered list markers: "1.", "1)", "a.", "a)", "i.", "iv)" etc.
    _ORDERED_RE = __import__("re").compile(
        r"^(?:\d{1,3}|[a-zA-Z]|[ivxlIVXL]{1,4})[.)]\s"
    )

    def _apply_list_fix(
        self, issue: RemediationIssue, document: Any, fix_content: str
    ) -> bool:
        """
        Apply list structure fix using pdf_structure.add_list().

        Detects list items in the PDF text content and creates L/LI/Lbl/LBody
        structure elements via pikepdf.
        """
        try:
            if not self._struct_tree:
                logger.warning("Cannot apply list fix: no structure tree")
                return False

            # Use PyMuPDF to find list items on each page
            with fitz.open(self._working_path) as doc:
                lists_added = 0
                pending_lists = []
                for page_num in range(len(doc)):
                    page = doc[page_num]
                    text = page.get_text()
                    lines = text.split("\n")

                    current_list_items: list[str] = []
                    current_ordered = False

                    def _flush_list():
                        if len(current_list_items) >= 2:
                            pending_lists.append(
                                (page_num, list(current_list_items), current_ordered)
                            )

                    for line in lines:
                        line = line.strip()
                        if not line:
                            _flush_list()
                            current_list_items = []
                            continue

                        # Check for bullet list items (single leading char)
                        if line[0] in self._BULLET_CHARS and len(line) > 1:
                            # Strip the bullet and any trailing whitespace
                            item_text = line[1:].lstrip()
                            if item_text:
                                current_list_items.append(line)
                                current_ordered = False
                                continue

                        # Check for ordered list markers: "1. ", "a) " etc.
                        m = self._ORDERED_RE.match(line)
                        if m:
                            item_text = line[m.end() :].strip()
                            if item_text:
                                current_list_items.append(line)
                                current_ordered = True
                                continue

                        # Non-list line: flush any accumulated items
                        _flush_list()
                        current_list_items = []

                    # Flush any remaining list at end of page
                    _flush_list()
                    current_list_items = []

                # Every candidate must bind before any list structure is added.
                # Otherwise a document-wide finding would be claimed fixed
                # while an unsafe partial-run list remained unhandled.
                for page_num, items, _ordered in pending_lists:
                    if not self._reserve_source_text_runs(page_num, items, doc):
                        logger.warning(
                            "List needs a partial text-run split; manual review"
                        )
                        return self._refuse_source_binding(
                            issue,
                            "List items cannot be bound to distinct complete source text runs.",
                        )
                for page_num, items, ordered in pending_lists:
                    lists_added += int(
                        self._struct_tree.add_list(
                            page_num=page_num + 1,
                            items=items,
                            ordered=ordered,
                            source_items=True,
                        )
                    )

                if lists_added > 0:
                    self._structure_modified = True
                    logger.info(
                        "List structure fix applied: added %d lists", lists_added
                    )
                    return True
                else:
                    logger.warning(
                        "List fix: no lists detected via text heuristics on %d pages",
                        len(doc),
                    )
                    return False

        except Exception as e:
            logger.error("Error applying list fix: %s", e)
            return False

    def _generate_accessible_html(self, document: Any) -> bool:
        """Generate an accessible HTML version of the PDF.

        Images are emitted in display order, the order the page content draws
        them, which is the numbering the image findings use. A stored alt text
        is attached only to the element for the draw stored under that display
        index; text stored for an index no displayed draw carries is refused
        rather than placed on another image. The page fragment is requested
        without images so each displayed image appears exactly once, carrying
        its own embedded picture as its identity.
        """
        try:
            html_parts = [
                "<!DOCTYPE html>",
                '<html lang="en">',
                "<head>",
                '<meta charset="UTF-8">',
                '<meta name="viewport" content="width=device-width, initial-scale=1.0">',
                f"<title>{_escape_html_interpolation(self._get_document_title(document), quote=False)}</title>",
                "<style>",
                "body { font-family: system-ui, -apple-system, sans-serif; max-width: 800px; margin: 0 auto; padding: 20px; line-height: 1.6; }",
                "h1, h2, h3 { color: #1a1a1a; margin-top: 1.5em; }",
                "p { margin: 1em 0; }",
                "img { max-width: 100%; height: auto; }",
                ".page-break { border-top: 1px solid #ccc; margin: 2em 0; padding-top: 1em; }",
                ".page-number { color: #666; font-size: 0.9em; }",
                "</style>",
                "</head>",
                "<body>",
                "<main>",
            ]

            # Process each page
            for page_num in range(len(document)):
                page = document[page_num]

                if page_num > 0:
                    html_parts.append(
                        f'<div class="page-break"><span class="page-number">Page {page_num + 1}</span></div>'
                    )

                # Extract text with structure. Images come from the displayed
                # sequence below, so the fragment is asked for text only.
                text = _sanitize_pymupdf_html_fragment(
                    page.get_text(
                        "html",
                        flags=fitz.TEXT_PRESERVE_LIGATURES
                        | fitz.TEXT_PRESERVE_WHITESPACE,
                    )
                )

                # Clean and add to output
                html_parts.append(f'<section aria-label="Page {page_num + 1}">')
                html_parts.append(text)

                # Add images with alt text, one element per displayed draw in
                # display order, looked up by that draw's own display index.
                for occurrence in _displayed_image_occurrences(page, page_num + 1):
                    alt = self._get_alt_text_for_image(
                        occurrence["page_number"], occurrence["image_index"]
                    )
                    escaped_alt = _escape_html_interpolation(alt, quote=True)
                    src = _embedded_image_data_url(document, occurrence["image_xref"])
                    if src:
                        html_parts.append(f'<img src="{src}" alt="{escaped_alt}">')
                    else:
                        html_parts.append(f'<img alt="{escaped_alt}">')

                html_parts.append("</section>")

            html_parts.extend(["</main>", "</body>", "</html>"])

            self._html_output = "\n".join(html_parts)
            logger.info("Generated accessible HTML version")
            return True

        except Exception as e:
            logger.error(f"Error generating accessible HTML: {e}")
            return False

    def _get_document_title(self, document: Any) -> str:
        """Get document title from metadata or filename."""
        try:
            metadata = document.metadata
            title = metadata.get("title", "")
            if title:
                return title
        except Exception:
            pass

        return Path(self.file_path).stem

    def _get_alt_text_for_image(self, page_num: int, image_index: int) -> str:
        """Get stored alt text for a displayed image, or generate a placeholder.

        ``image_index`` is the display-order index of the draw, the same
        identity the image findings number by, not a resource enumeration.
        """
        if hasattr(self, "_alt_texts"):
            key = (page_num, image_index)
            if key in self._alt_texts:
                return self._alt_texts[key]

        return f"Image {image_index + 1} on page {page_num}"

    def _get_rule_based_fix(
        self, issue: RemediationIssue, document: Any
    ) -> Optional[str]:
        """Get a rule-based fix for an issue."""
        if self.config.use_supplied_fixes and issue.category == IssueCategory.ALT_TEXT:
            supplied = issue.metadata.get("reviewed_fixed_content")
            return supplied if isinstance(supplied, str) else None
        if issue.category == IssueCategory.ALT_TEXT:
            # Decorative images get empty alt text per WCAG 1.1.1
            if (
                issue.metadata.get("is_decorative")
                or issue.metadata.get("image_type") == "decorative"
            ):
                return ""
            # Use pre-generated alt text from the scanner if available
            if self.config.allow_legacy_nested_ai:
                generated_alt = issue.metadata.get(
                    "suggested_alt_text"
                ) or issue.metadata.get("generated_alt_text")
                if generated_alt:
                    return generated_alt
                if issue.fix_suggestion:
                    return issue.fix_suggestion
            # Return None to let AI generation handle it in _generate_fix()
            return None

        if issue.category == IssueCategory.LANGUAGE:
            return "en"

        if issue.category == IssueCategory.TITLE:
            # Try to get a meaningful title from first page
            if self._pdf and len(self._pdf) > 0:
                try:
                    first_page_text = self._pdf[0].get_text("text").strip()
                    if first_page_text:
                        lines = [
                            line.strip()
                            for line in first_page_text.split("\n")
                            if line.strip()
                        ]
                        if lines:
                            return lines[0][:100]
                except Exception:
                    pass
            # Fallback to filename
            return Path(self.file_path).stem.replace("_", " ").replace("-", " ")

        if issue.category == IssueCategory.NAVIGATION:
            return "add_bookmarks"

        if issue.category == IssueCategory.STRUCTURE:
            # For structure tree issues, just return a marker
            # The actual fix is done in _apply_structure_fix
            return "create_structure_tree"

        if issue.category == IssueCategory.READING_ORDER:
            # The actual fix is done in _apply_reading_order_fix; return a marker.
            return "reorder_reading_order"

        if issue.category == IssueCategory.TABLE:
            # The actual fix is done in _apply_table_fix; return a marker.
            return "tag_table_structure"

        if issue.category == IssueCategory.LIST:
            # The actual fix is done in _apply_list_fix; return a marker.
            return "tag_list_structure"

        if issue.category == IssueCategory.HEADING:
            # Try to extract heading text from issue metadata
            text = issue.metadata.get("text", "")
            if not text:
                # Use the target page's source text, never document metadata.
                if self._pdf and len(self._pdf) > 0:
                    try:
                        page_index = int(issue.metadata.get("page_number", 1)) - 1
                        if not 0 <= page_index < len(self._pdf):
                            return None
                        first_page_text = self._pdf[page_index].get_text("text").strip()
                        if first_page_text:
                            # Use first non-empty line as title
                            lines = [
                                line.strip()
                                for line in first_page_text.split("\n")
                                if line.strip()
                            ]
                            if lines:
                                text = lines[0]
                                logger.info(f"Using first line as heading: {text}")
                    except Exception:
                        pass
            return text or None

        return None

    def _generate_fix(self, issue: RemediationIssue, document: Any) -> Optional[str]:
        if self.config.use_supplied_fixes:
            # A reviewed replay must never generate a replacement description.
            return self._get_rule_based_fix(issue, document)
        return super()._generate_fix(issue, document)

    def _get_ai_generated_fix(
        self, issue: RemediationIssue, document: Any, *, client: Any
    ) -> Optional[str]:
        """Get an AI-generated fix for an issue."""

        try:
            self.result.ai_calls_made += 1

            if issue.category == IssueCategory.ALT_TEXT:
                return self._generate_alt_text_with_ai(issue, document, client=client)

            return None

        except Exception as e:
            logger.error(f"AI generation failed: {e}")
            return None

    def _generate_alt_text_with_ai(
        self, issue: RemediationIssue, document: Any, *, client: Any
    ) -> Optional[str]:
        """Generate alt text for a PDF image from its own pixels using AI vision.

        Returns None when the image bytes cannot be extracted or vision analysis
        does not succeed. A description is never generated from the surrounding
        page text, so the issue stays open for human review instead.
        """
        if client is None or not hasattr(client, "analyze_image_sync"):
            self._record_alt_text_provider_unavailable(issue)
            return None

        if hasattr(client, "health_check"):
            try:
                health = client.health_check()
                if isinstance(health, dict) and health.get("error") in {
                    "workspace_provider_not_selected",
                    "workspace_provider_unavailable",
                    "primary_provider_not_selected",
                    "alt_text_provider_unavailable",
                    "provider_unavailable",
                }:
                    self._record_alt_text_provider_unavailable(issue)
                    return None
            except Exception:
                pass

        page_num = issue.metadata.get("page_number", 1)
        image_xref = issue.metadata.get("image_xref")

        # Vision on the extracted image bytes is the only permitted source
        if image_xref is not None and document is not None and hasattr(self, "_pdf"):
            try:
                img_info = self._pdf.extract_image(image_xref)
                image_bytes = img_info.get("image") if img_info else None
                if image_bytes:
                    vision_prompt = (
                        f"Generate concise, descriptive alt text for this image from a PDF document "
                        f"(page {page_num}). Be concise (under 125 characters). "
                        "Describe the image's content and purpose. "
                        "Don't start with 'Image of' or 'Picture of'. "
                        "Focus on what's important for understanding the document. "
                        f"{SPOKEN_MATH_INSTRUCTION} "
                        "Generate only the alt text, nothing else."
                    )
                    result = client.analyze_image_sync(
                        image_data=image_bytes,
                        prompt=vision_prompt,
                        max_tokens=200,
                    )
                    if not result.get("success"):
                        if result.get("error") in {
                            "workspace_provider_not_selected",
                            "workspace_provider_unavailable",
                            "primary_provider_not_selected",
                            "alt_text_provider_unavailable",
                            "provider_unavailable",
                        }:
                            self._record_alt_text_provider_unavailable(issue)
                        return None

                    if result.get("content"):
                        alt_text = result["content"].strip().strip("\"'")
                        if alt_text:
                            # A description that carries mathematical markup
                            # is refused, whole and before it is truncated,
                            # and the image stays open for review.
                            if refuse_math_markup(alt_text) is None:
                                self._record_math_description_refusal(issue)
                                return None
                            provider_used = (
                                self._bounded_identity(result.get("provider"), 64)
                                or self._bounded_identity(
                                    getattr(client, "provider", None), 64
                                )
                                or "unknown"
                            )
                            model_used = (
                                self._bounded_identity(result.get("model"), 50)
                                or self._bounded_identity(
                                    getattr(client, "model", None), 50
                                )
                                or "unknown"
                            )
                            issue.metadata["alt_text_provider_used"] = provider_used
                            issue.metadata["alt_text_model_used"] = model_used
                            return alt_text[:125]
            except Exception as e:
                logger.warning(
                    f"Vision AI alt text failed, leaving for human review: {e}"
                )

        # Fail closed: never emit placeholder alt text counted as a fix.
        # Returning None routes this issue to the human review queue (WCAG 1.1.1).
        return None

    def _calculate_scores(self):
        """Keep scanner measurements; absence of a rescan is not improvement."""
        from .score_reporting import score_fields

        scores = score_fields(
            self.result.model_dump(),
            original_score=self.result.original_compliance_score,
        )
        self.result.remediated_compliance_score = scores["remediated_compliance_score"]
        self.result.improvement = scores["compliance_improvement"]
        self.result.score_provenance = scores["score_provenance"]

        if self.result.total_issues > 0:
            # Note about PDF remediation
            if self._structure_modified:
                self.result.warnings.append(
                    "PDF structure tree was modified directly. "
                    "Alt text, headings, and document metadata have been embedded in the PDF."
                )

            if self.result.manual_count > 0:
                self.result.warnings.append(
                    "Some PDF issues require source document access for full remediation. "
                    "An accessible HTML version has been generated as an alternative."
                )

    @contextmanager
    def _materialize_output_claim_for_verification(self):
        """Materialize exact claimed bytes in a fresh private directory."""
        verification_dir = tempfile.mkdtemp(prefix="aelira_pdf_verification_")
        verification_path = str(Path(verification_dir) / "claimed-output.pdf")
        try:
            os.chmod(verification_dir, 0o700)
            directory_metadata = os.lstat(verification_dir)
            if not stat.S_ISDIR(directory_metadata.st_mode):
                raise RuntimeError("PDF verification workspace is not a directory")
            if directory_metadata.st_uid != os.geteuid():
                raise RuntimeError(
                    "PDF verification workspace is not owned by the current user"
                )
            if stat.S_IMODE(directory_metadata.st_mode) != 0o700:
                raise RuntimeError("PDF verification workspace must have mode 0o700")

            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            if hasattr(os, "O_CLOEXEC"):
                flags |= os.O_CLOEXEC
            descriptor = os.open(verification_path, flags, 0o600)
            try:
                os.set_inheritable(descriptor, False)
                with self.result.open_output_stream() as source:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        offset = 0
                        while offset < len(chunk):
                            written = os.write(descriptor, chunk[offset:])
                            if written <= 0:
                                raise RuntimeError(
                                    "PDF verification materialization made no progress"
                                )
                            offset += written
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

            yield verification_path
        finally:
            shutil.rmtree(verification_dir)

    def _verify_fixes(self, output_path: str):
        """Re-scan only bytes borrowed from the descriptor-bound output claim."""
        from .base import VerificationResult
        from ..pdf_processor import PDFProcessor
        from .score_measurement import (
            MeasurementError,
            begin_measurement,
            finish_measurement,
        )

        logger.info("Verifying descriptor-bound remediation output for %s", output_path)

        stage = "original_scan_failed"
        for fixed in self.result.fixed_issues:
            fixed.saved_file_verification = None
        self.result.source_matterhorn_failures = None
        try:
            with self._materialize_output_claim_for_verification() as verification_path:
                snapshot = begin_measurement(self.file_path, verification_path)
                processor = PDFProcessor(
                    generate_alt_text=False,
                    validate_alt_text=False,
                    simulate_color_blindness=False,
                    require_complete_scan=True,
                )
                source_result = processor.process_pdf(self.file_path)
                stage = "output_scan_failed"
                new_result = processor.process_pdf(verification_path)
                stage = "incomplete_comparison"
                measurement = finish_measurement(
                    snapshot,
                    self.file_path,
                    verification_path,
                    source_result.compliance_score,
                    new_result.compliance_score,
                    "pdf-strict-v1",
                )

                from collections import Counter

                def finding_key(issue):
                    description = issue.description
                    if (
                        description
                        == "Image missing alternative text - AI analysis pending"
                    ):
                        description = "Image missing alternative text"
                    return (
                        issue.category.value,
                        issue.location or "",
                        description,
                    )

                before_findings = self._normalize_issues(source_result.issues)
                after_findings = self._normalize_issues(new_result.issues)
                from .pdf_image_finding_identity import (
                    bind_missing_image_findings,
                    output_image_key,
                    preserve_image_pages,
                    undescribed_figures_are_recorded_manual,
                )

                source_rule_issues = [
                    issue
                    for issue in self.issues
                    if not self._is_ai_alt_quality_review(issue)
                ]
                image_bindings = bind_missing_image_findings(
                    source_rule_issues, before_findings, finding_key
                )
                # A reviewed subset can deliberately leave source images
                # undescribed. Preserve and account for those occurrences too,
                # so the existing grouped Matterhorn proof has complete source
                # evidence. Only image_bindings below can award selected credit.
                preservation_bindings = (
                    bind_missing_image_findings(
                        before_findings, before_findings, finding_key
                    )
                    if self.config.use_supplied_fixes
                    else image_bindings
                )
                saved_images = preserve_image_pages(
                    self.file_path, verification_path, preservation_bindings
                )

                def submitted_key(issue):
                    binding = image_bindings.get(issue.id)
                    return binding.key if binding else finding_key(issue)

                before_keys = Counter(map(finding_key, before_findings))
                after_keys = Counter(
                    output_image_key(issue, saved_images, finding_key)
                    for issue in after_findings
                )
                if any(
                    not before_keys[submitted_key(issue)]
                    for issue in source_rule_issues
                ):
                    raise ValueError(
                        "Source findings could not be reproduced by verification"
                    )
                originals = {issue.id: issue for issue in self.issues}
                verified_fixes = []
                manual_ids = {issue.issue_id for issue in self.result.manual_issues}
                claimed_keys = set()
                for fixed in self.result.fixed_issues:
                    original = originals.get(fixed.issue_id)
                    key = submitted_key(original) if original else None
                    image_binding = image_bindings.get(fixed.issue_id)
                    image_semantics_verified = (
                        image_binding is None
                        or (
                            image_binding.page_number,
                            image_binding.image_index,
                        )
                        in saved_images.accessible
                    )
                    from ..pdf_checks.bound_headings import verify_saved_heading

                    heading_verified = (
                        original is None
                        or original.category != IssueCategory.HEADING
                        or verify_saved_heading(
                            self.file_path, verification_path, original.metadata
                        )
                    )
                    if (
                        key
                        and heading_verified
                        and image_semantics_verified
                        and before_keys[key] == 1
                        and not after_keys[key]
                        and key not in claimed_keys
                    ):
                        fixed.verification_passed = True
                        if fixed.category in {
                            IssueCategory.ALT_TEXT,
                            IssueCategory.CHART,
                        }:
                            fixed.needs_review = True
                            fixed.notes = "Saved-file presence verified; description accuracy requires human review."
                        verified_fixes.append(fixed)
                        claimed_keys.add(key)
                    elif original and fixed.issue_id not in manual_ids:
                        fixed.verification_passed = False
                        self._add_manual_issue(
                            original,
                            reason="The saved-file rescan did not verify this finding was resolved.",
                            recommendation="Review the saved PDF and rescan after correction.",
                        )
                        manual_ids.add(fixed.issue_id)
                self.result.fixed_issues = verified_fixes
                self.result.fixed_count = len(verified_fixes)
                issues_fixed = [fixed.issue_id for fixed in verified_fixes]
                issues_remaining = [
                    issue.id for issue in self.issues if issue.id not in issues_fixed
                ]
                regressions = [
                    description[:100]
                    for (_, _, description), count in (after_keys - before_keys).items()
                    for _ in range(count)
                ]

                issues_before = len(before_findings)
                issues_after = len(new_result.issues)
                if issues_before == 0:
                    verification_score = 100.0
                else:
                    improvement_ratio = len(issues_fixed) / issues_before
                    regression_penalty = len(regressions) * 0.1
                    verification_score = max(
                        0.0,
                        min(
                            100.0,
                            improvement_ratio * 100 - regression_penalty * 100,
                        ),
                    )

                verification = VerificationResult(
                    passed=len(regressions) == 0
                    and new_result.compliance_score >= source_result.compliance_score
                    and (len(issues_fixed) > 0 or issues_before == 0),
                    review_requirements=list(new_result.review_requirements),
                    issues_before=issues_before,
                    issues_after=issues_after,
                    issues_fixed=issues_fixed,
                    issues_remaining=issues_remaining,
                    regressions=regressions,
                    verification_score=verification_score,
                )
                if self.config.use_supplied_fixes:
                    selected_resolutions = Counter(
                        submitted_key(originals[fixed.issue_id])
                        for fixed in verified_fixes
                    )
                    if (before_keys - after_keys) - selected_resolutions:
                        verification.passed = False
                        verification.unavailable_checks.append(
                            "reviewed_pdf_unselected_finding_changed"
                        )

                try:
                    from ..validation.matterhorn import (
                        CheckpointStatus,
                        MatterhornValidator,
                    )

                    validator = MatterhornValidator()
                    before_mh = validator.validate(self.file_path)
                    after_mh = validator.validate(verification_path)
                    if (
                        not before_mh
                        or not after_mh
                        or not before_mh.checkpoints
                        or not after_mh.checkpoints
                    ):
                        raise ValueError("Matterhorn comparison unavailable")

                    def checkpoint_key(checkpoint):
                        return (checkpoint.id, checkpoint.page_number)

                    before_coverage = {
                        checkpoint.id for checkpoint in before_mh.checkpoints
                    }
                    after_coverage = {
                        checkpoint.id for checkpoint in after_mh.checkpoints
                    }
                    # Newly applicable passing checks (for example heading
                    # hierarchy after adding headings) are useful evidence.
                    # Lost checks or newly applicable failures lack a baseline.
                    added = after_coverage - before_coverage
                    if not before_coverage.issubset(after_coverage) or any(
                        checkpoint.id in added
                        and checkpoint.status != CheckpointStatus.PASS
                        for checkpoint in after_mh.checkpoints
                    ):
                        raise ValueError("Matterhorn checkpoint coverage changed")
                    before_failures = Counter(
                        checkpoint_key(checkpoint)
                        for checkpoint in before_mh.checkpoints
                        if checkpoint.status == CheckpointStatus.FAIL
                    )
                    after_failures = Counter(
                        checkpoint_key(checkpoint)
                        for checkpoint in after_mh.checkpoints
                        if checkpoint.status == CheckpointStatus.FAIL
                    )
                    new_failures = after_failures - before_failures
                    persistent = after_failures & before_failures
                    verified_new_figure_failure = False
                    if new_failures == Counter({("13-004", None): 1}):
                        from ..pdf_checks.image_semantics import (
                            images_without_structure_owners,
                            missing_figure_occurrences,
                        )

                        new_figure_records = [
                            checkpoint
                            for checkpoint in after_mh.checkpoints
                            if checkpoint.id == "13-004"
                            and checkpoint.status == CheckpointStatus.FAIL
                        ]
                        after_figures = missing_figure_occurrences(verification_path)
                        source_unowned = images_without_structure_owners(self.file_path)
                        fixed_ids = {
                            fixed.issue_id for fixed in self.result.fixed_issues
                        }
                        verified_new_figure_failure = bool(
                            len(new_figure_records) == 1
                            and after_figures is not None
                            and source_unowned is not None
                            and undescribed_figures_are_recorded_manual(
                                after_figures,
                                saved_images,
                                [
                                    image_bindings[record.issue_id]
                                    for record in self.result.manual_issues
                                    if record.issue_id in image_bindings
                                    and record.issue_id not in fixed_ids
                                ],
                                [
                                    image_bindings[fixed.issue_id]
                                    for fixed in self.result.fixed_issues
                                    if fixed.issue_id in image_bindings
                                ],
                                new_figure_records[0].details,
                                source_unowned=source_unowned,
                            )
                        )
                        if verified_new_figure_failure:
                            # The only new failure is the source's own defect:
                            # every undescribed Figure is a source image with no
                            # structure owner (13-004 passed because it never
                            # saw them), each recorded as manual work, and every
                            # described image backed by its own verified fix.
                            # Like #714's changed evidence for an untagged
                            # source, a visible existing defect is not a new
                            # regression.
                            del new_failures[("13-004", None)]
                    # Checkpoints can aggregate several broken elements. A
                    # repeated ID does not prove unchanged damage. Without
                    # element-level evidence, changed/absent details are unknown.
                    uncertain_failures = set()
                    for key in persistent:
                        before_records = [
                            checkpoint
                            for checkpoint in before_mh.checkpoints
                            if checkpoint_key(checkpoint) == key
                            and checkpoint.status == CheckpointStatus.FAIL
                        ]
                        after_records = [
                            checkpoint
                            for checkpoint in after_mh.checkpoints
                            if checkpoint_key(checkpoint) == key
                            and checkpoint.status == CheckpointStatus.FAIL
                        ]

                        def failure_evidence(checkpoint):
                            return (
                                getattr(checkpoint, "name", None),
                                getattr(checkpoint, "severity", None),
                                getattr(checkpoint, "details", None),
                            )

                        before_evidence = Counter(map(failure_evidence, before_records))
                        after_evidence = Counter(map(failure_evidence, after_records))
                        verified_partial_figure_repair = False
                        if (
                            key == ("13-004", None)
                            and len(before_records) == len(after_records) == 1
                            and before_records[0].name == after_records[0].name
                            and before_records[0].severity == after_records[0].severity
                            and after_evidence != before_evidence
                        ):
                            from ..pdf_checks.image_semantics import (
                                is_untagged_pdf,
                                missing_figure_occurrences,
                            )

                            before_figures = missing_figure_occurrences(self.file_path)
                            after_figures = missing_figure_occurrences(
                                verification_path
                            )
                            if before_figures is not None and after_figures is not None:
                                before_missing = before_figures.missing
                                after_missing = after_figures.missing
                                verified_partial_figure_repair = (
                                    before_figures.figure_count
                                    == after_figures.figure_count
                                    and after_missing < before_missing
                                    and before_missing.issubset(
                                        saved_images.occurrences
                                    )
                                    and (before_missing - after_missing).issubset(
                                        after_figures.described
                                    )
                                    and (before_missing - after_missing).issubset(
                                        saved_images.accessible
                                    )
                                )
                            elif (
                                before_figures is None
                                and after_figures is not None
                                and is_untagged_pdf(self.file_path)
                            ):
                                # An untagged source has no Figures to compare, so
                                # tagging turned "cannot check figures" into a
                                # count of undescribed ones. That is not a defect
                                # remediation introduced when each of those images
                                # was already undescribed and is recorded as
                                # manual work, and every image the output does
                                # describe is backed by its own verified fix. A
                                # tagged source that merely could not be resolved
                                # never reaches this branch.
                                fixed_ids = {
                                    fixed.issue_id for fixed in self.result.fixed_issues
                                }
                                verified_partial_figure_repair = (
                                    undescribed_figures_are_recorded_manual(
                                        after_figures,
                                        saved_images,
                                        [
                                            image_bindings[record.issue_id]
                                            for record in self.result.manual_issues
                                            if record.issue_id in image_bindings
                                            and record.issue_id not in fixed_ids
                                        ],
                                        [
                                            image_bindings[fixed.issue_id]
                                            for fixed in self.result.fixed_issues
                                            if fixed.issue_id in image_bindings
                                        ],
                                        after_records[0].details,
                                    )
                                )
                        if any(
                            not isinstance(
                                details := getattr(checkpoint, "details", None), str
                            )
                            or not details.strip()
                            for checkpoint in before_records + after_records
                        ) or (
                            after_evidence - before_evidence
                            and not verified_partial_figure_repair
                        ):
                            uncertain_failures.add(key)
                            verification.unavailable_checks.append(
                                f"matterhorn:{key[0]}:changed_failure_evidence"
                            )
                    if uncertain_failures:
                        verification.passed = False
                    verification.regressions.extend(
                        f"Matterhorn {identifier}"
                        + (f" on page {page}" if page is not None else "")
                        for (identifier, page), count in new_failures.items()
                        for _ in range(count)
                    )
                    verification.persistent_failures.extend(
                        f"Matterhorn {identifier}"
                        + (f" on page {page}" if page is not None else "")
                        for (identifier, page), count in persistent.items()
                        if (identifier, page) not in uncertain_failures
                        for _ in range(count)
                    )
                    if new_failures:
                        verification.passed = False
                    # Publication gates compare the claimed output against
                    # this baseline. Failures with changed evidence are not
                    # attributed to the source.
                    source_failure_baseline = [
                        key
                        for key in before_failures.elements()
                        if key not in uncertain_failures
                    ]
                    if verified_new_figure_failure:
                        # The accepted new failure is the source's own defect
                        # made visible by tagging: the gate that reads this
                        # baseline must see it as pre-existing, exactly as it
                        # sees proven changed evidence on an untagged source.
                        source_failure_baseline.append(("13-004", None))
                    self.result.source_matterhorn_failures = sorted(
                        source_failure_baseline,
                        key=lambda key: (key[0], -1 if key[1] is None else key[1]),
                    )
                except Exception as e:
                    verification.passed = False
                    verification.unavailable_checks.append("matterhorn")
                    logger.warning("Matterhorn comparison unavailable: %s", e)

                # Bind the validator comparison as well as the scanner scores
                # to unchanged source and output bytes.
                measurement = finish_measurement(
                    snapshot,
                    self.file_path,
                    verification_path,
                    source_result.compliance_score,
                    new_result.compliance_score,
                    "pdf-strict-v1",
                )

            self.result.verification_passed = verification.passed
            self.result.verification_result = verification
            self.result.original_compliance_score = source_result.compliance_score
            self.result.remediated_compliance_score = new_result.compliance_score
            self.result.score_provenance = "scanner_rescan"
            self.result.score_measurement = measurement
            # Bind each independently resolved finding only after the complete
            # saved-file comparison finished against unchanged source/output.
            for fixed in self.result.fixed_issues:
                if fixed.verification_passed is True:
                    fixed.saved_file_verification = {
                        "method_version": _SAVED_FILE_RECEIPT_METHOD,
                        "issue_id": fixed.issue_id,
                        "source_sha256": measurement["source_sha256"],
                        "output_sha256": measurement["output_sha256"],
                    }
            self.result.score_verification_reason = None
            logger.info(
                "Verification complete: %d fixed, %d remaining, %d regressions",
                len(issues_fixed),
                len(issues_remaining),
                len(verification.regressions),
            )
            return verification
        except Exception as e:
            logger.error("Verification failed: %s", e)
            self.result.score_verification_reason = (
                e.code if isinstance(e, MeasurementError) else stage
            )
            super()._verify_fixes(output_path)
            self.result.remediated_compliance_score = None
            self.result.improvement = None
            self.result.score_provenance = None
            self.result.source_matterhorn_failures = None
            verification = VerificationResult(
                passed=False,
                issues_before=len(self.issues),
                issues_after=0,
                issues_fixed=[],
                issues_remaining=[issue.id for issue in self.issues],
                regressions=[f"Verification failed: {e}"],
                verification_score=0.0,
            )
            self.result.verification_passed = False
            self.result.verification_result = verification
            return verification
        finally:
            if not self.result.verification_passed:
                self.result.close_output_claim()
