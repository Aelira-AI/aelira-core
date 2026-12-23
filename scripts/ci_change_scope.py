#!/usr/bin/env python3
"""Determine narrow, fail-closed CI skip scopes for pull requests (#708).

Non-pull-request events (push to main, weekly schedule, manual dispatch) always
run the full suite so release-gate and reproducibility evidence is unchanged.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import subprocess
import sys

ROOT_DOC_FILES: frozenset[str] = frozenset(
    {
        "CHANGELOG.md",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "LICENSE",
        "NOTICE",
        "README.md",
        "SECURITY.md",
    }
)

DOC_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".gif",
        ".jpeg",
        ".jpg",
        ".md",
        ".png",
        ".svg",
        ".txt",
        ".webp",
    }
)

SHARED_WORKFLOW_TRIGGERS: frozenset[str] = frozenset(
    {
        ".github/workflows/ci.yml",
        "scripts/ci_change_scope.py",
    }
)

UNSHIPPED_PROOF_PREFIXES: dict[str, tuple[str, ...]] = {
    "run_cjson": ("runtime-security/cjson/",),
    "run_xrender": ("runtime-security/xrender/",),
    "run_xdg": ("runtime-security/xdg/",),
}


def normalize_path(raw: str) -> str:
    cleaned = raw.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def is_doc_only_path(path: str) -> bool:
    """Return True only for strict documentation files (never code/config/CI)."""
    cleaned = normalize_path(path)
    if not cleaned or ".." in Path(cleaned).parts:
        return False
    if cleaned in ROOT_DOC_FILES:
        return True
    if cleaned.startswith("docs/"):
        return Path(cleaned).suffix.lower() in DOC_EXTENSIONS
    return False


def classify_paths(
    event_name: str,
    changed_paths: list[str] | None,
) -> dict[str, bool]:
    """Classify changed paths into explicit CI skip flags, failing closed."""
    full_suite = {
        "docs_only": False,
        "run_cjson": True,
        "run_xrender": True,
        "run_xdg": True,
    }
    if event_name != "pull_request":
        return full_suite
    if not changed_paths:
        return full_suite

    cleaned = [normalize_path(p) for p in changed_paths if normalize_path(p)]
    if not cleaned:
        return full_suite

    docs_only = all(is_doc_only_path(p) for p in cleaned)
    shared_hit = any(p in SHARED_WORKFLOW_TRIGGERS for p in cleaned)

    result: dict[str, bool] = {"docs_only": docs_only}
    for key, prefixes in UNSHIPPED_PROOF_PREFIXES.items():
        result[key] = shared_hit or any(
            p.startswith(prefix) for p in cleaned for prefix in prefixes
        )
    return result


def git_changed_paths(base_sha: str, head_sha: str) -> list[str] | None:
    if not base_sha or not head_sha:
        return None
    proc = subprocess.run(
        ["git", "diff", "--name-only", f"{base_sha}...{head_sha}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return [line for line in proc.stdout.splitlines() if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--github-output", default="")
    args = parser.parse_args(argv)

    changed: list[str] | None = None
    if args.event_name == "pull_request":
        changed = git_changed_paths(args.base_sha, args.head_sha)

    scope = classify_paths(args.event_name, changed)
    lines = [f"{k}={'true' if v else 'false'}" for k, v in scope.items()]

    if args.github_output:
        with Path(args.github_output).open("a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(f"{line}\n")

    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
