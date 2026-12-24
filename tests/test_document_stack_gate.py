"""The real worker acceptance gate must block the same CI used by publication."""

import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).parents[1]


def test_document_gate_uses_real_services_and_cannot_be_skipped():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    job = jobs["document-stack"]
    assert "changes" in job.get("needs", [])
    assert job.get("if") == "needs.changes.outputs.docs_only != 'true'"
    assert not job.get("continue-on-error")
    assert set(job["services"]) == {"postgres", "redis", "mailpit"}
    assert job["env"]["ALLOW_MOCK_AUTH"] == "false"
    run = "\n".join(step.get("run", "") for step in job["steps"])
    assert "alembic upgrade head" in run
    assert "uvicorn src.api.main:app" in run
    assert "python -m src.jobs.worker" in run
    assert "scripts/verify_document_stack.ts" in run
    assert "scripts/verify_latex_corpus_compilation.ts" in run
    assert "--test scripts/latex_corpus_contract.test.ts" in run
    assert "texlive-science" in run
    assert "canvas-testbed" not in run
    assert all(not step.get("continue-on-error") for step in job["steps"])


def test_document_gate_checks_success_refusal_and_real_download_rescan():
    source = (ROOT / "scripts/verify_document_stack.ts").read_text()
    for contract in (
        "respond-async",
        "score_measurement.output_sha256",
        "score_measurement.source_sha256",
        "job.remaining_count, total",
        "job.outcome_unreported_count",
        "scanBytes(saved",
        "downloaded.status, 404",
        "failures.length, 0",
    ):
        assert contract in source
    for fixture in ("course.docx", "course.pptx", "course.xlsx", "metadata.pdf"):
        assert (ROOT / "tests/fixtures/document_stack" / fixture).is_file()


def test_auto_approved_document_review_contract():
    subprocess.run(
        ["bun", "test", "scripts/document_review_contract.test.ts"],
        cwd=ROOT,
        check=True,
    )
