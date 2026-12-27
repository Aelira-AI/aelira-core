"""Tests for narrow, fail-closed CI change-scope classification and workflow gates (#708)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

import pytest
import yaml

from scripts.ci_change_scope import classify_paths, is_doc_only_path

ROOT = Path(__file__).resolve().parents[1]
CI_PATH = ROOT / ".github" / "workflows" / "ci.yml"

DOCS_SKIPPABLE_JOBS = {
    "expat-native-acceptance",
    "tiff-native-package",
    "python-native-components",
    "lxml-native-component",
    "latexml-native-component",
    "document-stack",
    "e2e-release",
    "user-journeys",
    "user-journeys-lms",
    "quickstart",
    "dashboard-image",
    "docker",
}

UNSHIPPED_PROOF_JOBS = {
    "cjson-native-package": "run_cjson",
    "xrender-native-package": "run_xrender",
    "xdg-native-package": "run_xdg",
}

ALWAYS_RUN_JOBS = {
    "changes",
    "configuration-smoke",
    "dev-setup-tests",
    "dependency-security",
    "lint",
    "test",
    "dashboard",
    "cli",
}


def load_ci() -> dict:
    workflow = yaml.safe_load(CI_PATH.read_text(encoding="utf-8"))
    workflow["on"] = workflow.pop(True, workflow.get("on"))
    return workflow


def extract_ci_complete_jq(workflow: dict) -> str:
    step = workflow["jobs"]["ci-complete"]["steps"][0]
    match = re.search(r"--arg run_xdg \"\$RUN_XDG\" '([^']+)'", step["run"], re.DOTALL)
    assert match, "Could not extract jq filter from ci-complete"
    return match.group(1)


def run_ci_complete_jq(
    jq_filter: str,
    job_results: dict[str, str],
    *,
    lms: str = "true",
    docs_only: str = "false",
    run_cjson: str = "true",
    run_xrender: str = "true",
    run_xdg: str = "true",
) -> subprocess.CompletedProcess[str]:
    payload = json.dumps({k: {"result": v} for k, v in job_results.items()})
    return subprocess.run(
        [
            "jq",
            "-e",
            "--arg",
            "lms",
            lms,
            "--arg",
            "docs_only",
            docs_only,
            "--arg",
            "run_cjson",
            run_cjson,
            "--arg",
            "run_xrender",
            run_xrender,
            "--arg",
            "run_xdg",
            run_xdg,
            jq_filter,
        ],
        input=payload,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize("event_name", ["push", "schedule", "workflow_dispatch"])
def test_non_pr_events_always_run_full_suite(event_name: str) -> None:
    assert classify_paths(event_name, ["README.md"]) == {
        "docs_only": False,
        "run_cjson": True,
        "run_xrender": True,
        "run_xdg": True,
    }


@pytest.mark.parametrize("changed", [None, [], [""]])
def test_empty_or_unreadable_pr_diff_fails_closed(changed: list[str] | None) -> None:
    assert classify_paths("pull_request", changed) == {
        "docs_only": False,
        "run_cjson": True,
        "run_xrender": True,
        "run_xdg": True,
    }


def test_pure_docs_pr_sets_docs_only_and_skips_unshipped_proofs() -> None:
    assert classify_paths(
        "pull_request",
        ["README.md", "CHANGELOG.md", "docs/guide.md", "docs/images/arch.svg"],
    ) == {
        "docs_only": True,
        "run_cjson": False,
        "run_xrender": False,
        "run_xdg": False,
    }


@pytest.mark.parametrize(
    "non_doc_path",
    [
        "src/api/main.py",
        "tests/test_ci_change_scope.py",
        "dashboard/src/App.tsx",
        "cli/package.json",
        "Dockerfile",
        "docker-compose.yml",
        "requirements.txt",
        ".github/workflows/ci.yml",
        "docs/script.py",
        "docs/config.json",
        "docs/workflow.yml",
        "docs/../src/app.py",
    ],
)
def test_widening_docs_only_to_code_or_config_is_rejected(non_doc_path: str) -> None:
    assert not is_doc_only_path(non_doc_path)
    scope = classify_paths("pull_request", ["README.md", non_doc_path])
    assert scope["docs_only"] is False


def test_unshipped_proofs_trigger_individually_and_on_workflow_changes() -> None:
    assert classify_paths("pull_request", ["src/api/main.py"]) == {
        "docs_only": False,
        "run_cjson": False,
        "run_xrender": False,
        "run_xdg": False,
    }
    assert classify_paths("pull_request", ["runtime-security/cjson/build.sh"]) == {
        "docs_only": False,
        "run_cjson": True,
        "run_xrender": False,
        "run_xdg": False,
    }
    assert classify_paths("pull_request", ["runtime-security/xrender/build.sh"]) == {
        "docs_only": False,
        "run_cjson": False,
        "run_xrender": True,
        "run_xdg": False,
    }
    assert classify_paths("pull_request", ["runtime-security/xdg/build.sh"]) == {
        "docs_only": False,
        "run_cjson": False,
        "run_xrender": False,
        "run_xdg": True,
    }
    for shared in (".github/workflows/ci.yml", "scripts/ci_change_scope.py"):
        assert classify_paths("pull_request", [shared]) == {
            "docs_only": False,
            "run_cjson": True,
            "run_xrender": True,
            "run_xdg": True,
        }


def test_ci_workflow_wiring_and_aggregator_skip_guards() -> None:
    workflow = load_ci()
    assert set(workflow["on"]) == {
        "push",
        "pull_request",
        "schedule",
        "workflow_dispatch",
    }

    jobs = workflow["jobs"]
    ci_complete_needs = set(jobs["ci-complete"]["needs"])
    assert ci_complete_needs == (
        ALWAYS_RUN_JOBS | DOCS_SKIPPABLE_JOBS | set(UNSHIPPED_PROOF_JOBS)
    )
    assert len(ci_complete_needs) == 23

    for name in ALWAYS_RUN_JOBS:
        assert "if" not in jobs[name], f"{name} must never be skipped"

    for name, output_key in UNSHIPPED_PROOF_JOBS.items():
        assert "changes" in jobs[name]["needs"]
        assert jobs[name]["if"] == f"needs.changes.outputs.{output_key} == 'true'"

    for name in DOCS_SKIPPABLE_JOBS:
        assert "changes" in jobs[name]["needs"]
        assert "needs.changes.outputs.docs_only != 'true'" in jobs[name]["if"]

    jq_filter = extract_ci_complete_jq(workflow)
    all_success = {name: "success" for name in ci_complete_needs}

    # Full run passes.
    assert run_ci_complete_jq(jq_filter, all_success).returncode == 0

    # Ordinary code PR skips the 3 unshipped proofs when their outputs are false.
    code_pr = {
        **all_success,
        "cjson-native-package": "skipped",
        "xrender-native-package": "skipped",
        "xdg-native-package": "skipped",
    }
    assert (
        run_ci_complete_jq(
            jq_filter,
            code_pr,
            run_cjson="false",
            run_xrender="false",
            run_xdg="false",
        ).returncode
        == 0
    )
    # Skipping cjson when run_cjson=true must fail.
    assert (
        run_ci_complete_jq(
            jq_filter,
            code_pr,
            run_cjson="true",
            run_xrender="false",
            run_xdg="false",
        ).returncode
        != 0
    )

    # Docs-only PR skips heavy jobs + unshipped proofs, keeps always-run jobs green.
    docs_pr = {
        **all_success,
        **{name: "skipped" for name in DOCS_SKIPPABLE_JOBS},
        **{name: "skipped" for name in UNSHIPPED_PROOF_JOBS},
    }
    assert (
        run_ci_complete_jq(
            jq_filter,
            docs_pr,
            docs_only="true",
            run_cjson="false",
            run_xrender="false",
            run_xdg="false",
        ).returncode
        == 0
    )

    # Skipping docker when docs_only=false must fail.
    bad_skip_docker = {**all_success, "docker": "skipped"}
    assert (
        run_ci_complete_jq(jq_filter, bad_skip_docker, docs_only="false").returncode
        != 0
    )

    # Skipping test or lint even on docs_only=true must fail.
    for protected in ("test", "lint", "dependency-security", "dashboard", "cli"):
        bad_docs = {**docs_pr, protected: "skipped"}
        assert (
            run_ci_complete_jq(
                jq_filter,
                bad_docs,
                docs_only="true",
                run_cjson="false",
                run_xrender="false",
                run_xdg="false",
            ).returncode
            != 0
        )

    # Any failed or cancelled job must fail.
    for status in ("failure", "cancelled"):
        broken = {**all_success, "docker": status}
        assert run_ci_complete_jq(jq_filter, broken).returncode != 0


def test_pr_only_buildkit_cache_and_quickstart_reuse_never_widen_to_main() -> None:
    workflow = load_ci()
    jobs = workflow["jobs"]

    for job_name in ("docker", "quickstart"):
        steps = jobs[job_name]["steps"]
        gha_steps = [step for step in steps if "type=gha" in str(step.get("run", ""))]
        assert gha_steps, f"{job_name} must configure PR-only BuildKit GHA cache"
        for step in gha_steps:
            assert (
                step.get("if") == "${{ github.event_name == 'pull_request' }}"
            ), f"GHA cache step {step.get('name')!r} must be strictly PR-only"

    docker_steps = jobs["docker"]["steps"]
    repro_steps = [
        step
        for step in docker_steps
        if "verify_reproducible_image.sh" in str(step.get("run", ""))
    ]
    assert len(repro_steps) == 2
    for step in repro_steps:
        assert step.get("if") == "${{ github.event_name != 'pull_request' }}"

    qs_steps = jobs["quickstart"]["steps"]
    reused = [
        step
        for step in qs_steps
        if "quickstart-ci-image.compose.yml" in str(step.get("run", ""))
    ]
    fresh = [
        step
        for step in qs_steps
        if "build-inputs.compose.yml" in str(step.get("run", ""))
    ]
    assert len(reused) == 1
    assert reused[0].get("if") == "${{ github.event_name == 'pull_request' }}"
    assert "--no-build" in str(reused[0].get("run", ""))
    assert len(fresh) == 1
    assert fresh[0].get("if") == "${{ github.event_name != 'pull_request' }}"
    assert "--build" in str(fresh[0].get("run", ""))
