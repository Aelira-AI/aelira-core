"""Release metadata and operator notices must agree for v0.16.0."""

import ast
import hashlib
import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]
VERSION = "0.16.0"
RELEASE_HEADING = "## [0.16.0] - 2026-12-28"
RELEASE_BODY = ROOT / "docs/releases/v0.16.0.md"
PREVIOUS_HEADING = "## [0.15.0] - 2026-12-09"
V0140_HEADING = "## [0.14.0] - 2026-11-15"
V0130_HEADING = "## [0.13.0] - 2026-11-05"
V0122_HEADING = "## [0.12.2] - 2026-10-30"
V0121_HEADING = "## [0.12.1] - 2026-10-29"
V0120_HEADING = "## [0.12.0] - 2026-10-29"
V0111_HEADING = "## [0.11.1] - 2026-10-29"
V0110_HEADING = "## [0.11.0] - 2026-10-28"
V0100_HEADING = "## [0.10.0] - 2026-10-25"
V0913_HEADING = "## [0.9.13] - 2026-10-20"
V0912_HEADING = "## [0.9.12] - 2026-10-15"


def test_authoritative_release_versions_are_0_16_0():
    readme = (ROOT / "README.md").read_text()
    settings = (ROOT / "src/config/settings.py").read_text()
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    cli_package = json.loads((ROOT / "cli/package.json").read_text())
    cli_lock = json.loads((ROOT / "cli/package-lock.json").read_text())
    cli_readme = (ROOT / "cli/README.md").read_text()
    compose = (ROOT / "docker-compose.prod.yml").read_text()

    assert f"**Status: {VERSION} beta.**" in readme
    assert "beta candidate" not in readme
    assert "A future release may include them" not in readme
    assert f'api_version: str = "{VERSION}"' in settings
    assert project["project"]["version"] == VERSION
    assert cli_package["version"] == VERSION
    assert cli_lock["version"] == VERSION
    assert cli_lock["packages"][""]["version"] == VERSION
    assert f"**Version:** {VERSION}" in cli_readme
    assert compose.count(f"${{AELIRA_VERSION:-{VERSION}}}") == 3


def test_long_form_cli_docs_match_the_release_version():
    for relative in (
        "cli/docs/COMMANDS.md",
        "cli/docs/EXAMPLES.md",
        "cli/docs/TROUBLESHOOTING.md",
    ):
        text = (ROOT / relative).read_text()
        assert f"**Version:** v{VERSION}" in text
        assert f"**CLI Version:** v{VERSION}" in text
        assert "v0.4.0" not in text
        assert "March 17, 2026" not in text
        assert "All features complete - Production ready" not in text


def test_security_policy_supports_only_current_patch():
    security = (ROOT / "SECURITY.md").read_text()

    assert re.search(r"\|\s*0\.16\.0\s*\|\s*:white_check_mark:\s*\|", security)
    assert re.search(r"\|\s*<=\s*0\.15\.0\s*\|\s*:x:\s*\|", security)
    assert "current 0.9.x line" not in security


def _release_notes(document: str, next_heading: str | None = None) -> str:
    start = document.index(RELEASE_HEADING)
    if next_heading is None:
        return document[start:]
    return document[start : document.index(next_heading, start)]


def test_changelog_dates_v0_16_0_and_preserves_history():
    changelog = (ROOT / "CHANGELOG.md").read_text()
    headings = re.findall(r"^## (.+)$", changelog, re.MULTILINE)
    assert headings[:2] == ["[Unreleased]", RELEASE_HEADING.removeprefix("## ")]
    assert "Changes after v0.9.12" not in changelog
    assert "## [0.9.12] - 2026-10-11" not in changelog
    assert "## [0.9.13] - 2026-10-11" not in changelog
    assert "## [0.10.0] - 2026-10-11" not in changelog
    assert "## [0.11.0] - 2026-10-29" not in changelog
    unreleased = changelog.index("## [Unreleased]")
    release = changelog.index(RELEASE_HEADING)
    pending = changelog[unreleased + len("## [Unreleased]") : release].strip()
    # Unreleased is empty or holds only Keep a Changelog subsections.
    assert pending == "" or pending.startswith("### ")
    v0150 = changelog.index(PREVIOUS_HEADING)
    v0140 = changelog.index(V0140_HEADING)
    v0130 = changelog.index(V0130_HEADING)
    v0122 = changelog.index(V0122_HEADING)
    v0121 = changelog.index(V0121_HEADING)
    v0120 = changelog.index(V0120_HEADING)
    v0111 = changelog.index(V0111_HEADING)
    v0110 = changelog.index(V0110_HEADING)
    v0100 = changelog.index(V0100_HEADING)
    v0913 = changelog.index(V0913_HEADING)
    v0912 = changelog.index(V0912_HEADING)
    v0911 = changelog.index("## [0.9.11] - 2026-09-12")
    historical = changelog.index("## [0.9.8] - 2026-09-08")
    assert (
        unreleased
        < release
        < v0150
        < v0140
        < v0130
        < v0122
        < v0121
        < v0120
        < v0111
        < v0110
        < v0100
        < v0913
        < v0912
        < v0911
        < historical
    )
    current_notes = _release_notes(changelog, PREVIOUS_HEADING)
    for phrase in (
        "docs/releases/v0.16.0.md",
        "### Added",
        "### Fixed",
        "### Dependencies",
        "### Security",
        "[#1180]",
        "[#1192]",
        "[#708]",
        "[#648]",
        "[#1128]",
        "[#1131]",
        "[#1137]",
        "[#1171]",
        "[#1142]",
        "[#1164]",
        "[#1134]",
        "[#1187]",
    ):
        assert phrase in current_notes
    assert set(re.findall(r"^### (.+)$", current_notes, re.MULTILINE)) == {
        "Added",
        "Fixed",
        "Dependencies",
        "Security",
    }
    v0150_notes = changelog[v0150:v0140]
    for phrase in (
        "docs/releases/v0.15.0.md",
        "### Changed",
        "### Fixed",
        "### Security",
        "### Dependencies",
        "[#1076]",
        "[#1077]",
        "[#1078]",
        "[#1079]",
        "[#1080]",
        "[#1082]",
        "[#1083]",
        "[#1087]",
        "[#1088]",
        "[#1091]",
        "[#1104]",
        "[#1113]",
        "[#1114]",
        "[#1116]",
        "[#1051]",
        "[#1053]",
        "[#1060]",
        "[#1074]",
        "[#1051]",
        "[#933]",
        "[#958]",
        "[#724]",
        "[#692]",
        "[#698]",
        "[#709]",
        "[#716]",
        "[#719]",
        "[#800]",
        "[#824]",
        "[#786]",
        "[#755]",
    ):
        assert phrase in v0150_notes
    # A minor section lists its behaviour changes under Changed; dependency
    # pull requests land in Dependencies, written by scripts/dependency_changelog.ts.
    assert set(re.findall(r"^### (.+)$", v0150_notes, re.MULTILINE)) == {
        "Changed",
        "Fixed",
        "Security",
        "Dependencies",
    }
    v0140_notes = changelog[v0140:v0130]
    for phrase in (
        "docs/releases/v0.14.0.md",
        "### Changed",
        "### Fixed",
        "### Security",
        "[#1004]",
        "[#1015]",
        "[#1016]",
        "[#1013]",
        "[#1014]",
        "[#998]",
        "[#949]",
        "[#963]",
        "[#999]",
        "[#957]",
        "[#960]",
        "[#943]",
        "[#1011]",
        "[#1008]",
        "[#1000]",
        "[#946]",
        "[#989]",
        "[#992]",
    ):
        assert phrase in v0140_notes
    assert set(re.findall(r"^### (.+)$", v0140_notes, re.MULTILINE)) == {
        "Changed",
        "Fixed",
        "Security",
    }
    v0130_notes = changelog[v0130:v0122]
    for phrase in (
        "docs/releases/v0.13.0.md",
        "### Added",
        "### Fixed",
        "### Security",
        "[#905]",
        "[#907]",
        "[#911]",
        "[#866]",
        "[#801]",
        "[#803]",
        "[#734]",
        "[#735]",
        "[#887]",
        "[#834]",
        "[#818]",
        "[#828]",
        "[#829]",
        "[#762]",
        "[#839]",
        "[#924]",
        "[#922]",
    ):
        assert phrase in v0130_notes
    assert set(re.findall(r"^### (.+)$", v0130_notes, re.MULTILINE)) == {
        "Added",
        "Fixed",
        "Security",
    }
    v0122_notes = changelog[v0122:v0121]
    for phrase in (
        "docs/releases/v0.12.2.md",
        "### Fixed",
        "### Security",
        "[#874]",
        "[#873]",
        "[#887]",
        "[#889]",
        "[#750]",
    ):
        assert phrase in v0122_notes
    assert set(re.findall(r"^### (.+)$", v0122_notes, re.MULTILINE)) == {
        "Fixed",
        "Security",
    }
    v0121_notes = changelog[v0121:v0120]
    for phrase in (
        "docs/releases/v0.12.1.md",
        "### Fixed",
        "### Dependencies",
        "[#876]",
        "[#877]",
        "[#878]",
    ):
        assert phrase in v0121_notes
    assert set(re.findall(r"^### (.+)$", v0121_notes, re.MULTILINE)) == {
        "Fixed",
        "Dependencies",
    }
    v0120_notes = changelog[v0120:v0111]
    for phrase in (
        "docs/releases/v0.12.0.md",
        "### Changed",
        "### Fixed",
        "### Security",
        "[#736]",
        "[#804]",
        "[#816]",
        "[#830]",
        "[#831]",
        "[#832]",
        "[#856]",
        "[#859]",
        "[#860]",
        "[#863]",
        "[#871]",
        "[#872]",
        "[#873]",
    ):
        assert phrase in v0120_notes
    assert set(re.findall(r"^### (.+)$", v0120_notes, re.MULTILINE)) == {
        "Changed",
        "Fixed",
        "Security",
    }
    v0111_notes = changelog[v0111:v0110]
    for phrase in (
        "docs/releases/v0.11.1.md",
        "GHSA-7pr5-834v-2wp5",
        "[#847]",
        "[#855]",
    ):
        assert phrase in v0111_notes
    assert set(re.findall(r"^### (.+)$", v0111_notes, re.MULTILINE)) == {"Security"}
    previous_notes = changelog[v0110:v0100]
    for phrase in (
        "adds one database migration, `20261028_webhook_secret`",
        "Microsoft webhook subscriptions created before 0.11.0",
        "GHSA-cxmg-mrg8-j7r6",
        "GHSA-724p-6r8m-h85x",
    ):
        assert phrase in previous_notes


def test_historical_v0_9_11_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.9.11.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "ab33bfa703407085214be04c1c9bf86f574e936660ffe1cfedfb67c4a8e3d54d"
    )


def test_historical_v0_9_12_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.9.12.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "555d4a67be94d7cb221174a73050824f524986621e101170ef4f0c27cc6afd63"
    )


def test_historical_v0_9_13_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.9.13.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "7ad1cc61e88797a8078b4f9c15e87ef45d24ea2240d746495fa5def844acd972"
    )


def test_historical_v0_10_0_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.10.0.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "0bcce92d5cef65f880fa31b97693e1990c5ebd48de5afb9775609a4d0fa4e5c2"
    )


def test_historical_v0_11_0_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.11.0.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "e9600033692813df686b193ca8268c4b8ae93fd1a22c725dda60cac0ff941a0d"
    )


def test_historical_v0_11_1_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.11.1.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "532b7dc6dc80a898ec5de350f7a2bfa95a7005f94401dc5227d5891240285db9"
    )


def test_historical_v0_12_0_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.12.0.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "4bc51cfe1615b3bd88b0cd8a137b3154d422231e7d9e2e2d0b94bb6f187afc44"
    )


def test_historical_v0_12_1_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.12.1.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "20798616233cb5578a875b82d3a4239312a1a090d525da990a5168254ec6dbe7"
    )


def test_historical_v0_12_2_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.12.2.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "4e1160be9aeea2ccb0fad9c1804eff60472863ac8742363dbdc96be714ffc5a5"
    )


def test_historical_v0_13_0_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.13.0.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "13172a7795367a16949593792b8976b4c34df84865dc5e1b1a67fe4f32971537"
    )


def test_historical_v0_14_0_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.14.0.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "ca0faca6c87587176791610907c70c916f853906bb1232cc4ff3e4facb308382"
    )


def test_historical_v0_15_0_release_body_is_unchanged():
    body = (ROOT / "docs/releases/v0.15.0.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == (
        "7426b9433172a7ba087b55681476b93f4547655b24603063f2b29c1bb575b926"
    )


def test_checked_in_github_release_body_has_operator_notice_and_evidence():
    body = RELEASE_BODY.read_text()

    assert body.startswith(f"# Aelira v{VERSION}\n")
    assert "release candidate as of" not in body
    assert "open draft" not in body
    assert f"No v{VERSION} tag" not in body
    assert "This release adds no database migration" not in body
    assert "adds one database migration" not in body
    assert "Uploads behave differently in this release" not in body
    assert "Check the workflow result and published artifacts before upgrading" in body
    for phrase in (
        "## Added",
        "## Fixes",
        "## Security",
        "It is a minor release under",
        "pause new intake",
        "Drain",
        "coordinated backup",
        "PostgreSQL",
        "uploads",
        "artifacts",
        "configuration and encryption keys",
        "same release",
        "pre-upgrade database",
        "external writebacks",
        "working file",
        "human approval",
        "Unsafe or unsupported output is withheld",
        "linux/amd64",
        "linux/arm64",
        "signed annotated tag",
        "GitHub-verified",
        "ci.yml",
        "protected `release` environment",
        "signed image provenance",
        "npm trusted publishing",
        "seven-file SBOM",
        "consumed verbatim",
        "[#373]",
        "[#376]",
        "[#375]",
        "[#377]",
        "[#583]",
        "[#648]",
        "[#708]",
        "[#755]",
        "[#1078]",
        "[#1080]",
        "[#1134]",
        "[#1142]",
        "[#1164]",
        "[#1171]",
        "[#1180]",
        "[#1187]",
        "[#1192]",
        "CVE-2026-112036",
        "CVE-2026-143945",
        "CVE-2026-144776",
        "CVE-2026-137201",
        "AELIRA_ALLOW_CROSS_MODEL_CONSENSUS",
        "20261031_totp_mfa",
        "## Known limits and open security items",
        "`setuptools` 70.3.0",
        "Chrome for Testing",
    ):
        assert phrase in body


def test_current_alembic_head_and_release_migration_chain():
    revisions = {}
    descendants = set()
    for path in (ROOT / "alembic/versions").glob("*.py"):
        values = {}
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in {
                        "revision",
                        "down_revision",
                    }:
                        values[target.id] = ast.literal_eval(node.value)
        revision = values.get("revision")
        if revision:
            revisions[revision] = values.get("down_revision")
            parents = values.get("down_revision")
            descendants.update(parents if isinstance(parents, tuple) else [parents])

    assert set(revisions) - descendants == {"20261031_totp_mfa"}
    assert revisions["20261031_totp_mfa"] == "20261031_webauthn_passkeys"
    assert revisions["20261031_webauthn_passkeys"] == "20261028_webhook_secret"
    assert revisions["20261028_webhook_secret"] == "20261020_media_captions"
    assert revisions["20261020_media_captions"] == "20261018_media_truth"
    assert revisions["20261018_media_truth"] == "20261017_canvas_scope"
    assert revisions["20261017_canvas_scope"] == "20260928_pdf_edit_pub"
    assert revisions["20260928_pdf_edit_pub"] == "20260917_unknown_confidence"
    assert revisions["20260917_unknown_confidence"] == "20260905_visual_analysis"


def test_release_workflow_preflights_and_consumes_exact_checked_in_body():
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    assignment = 'RELEASE_BODY_PATH="docs/releases/$TAG_NAME.md"'
    body_check = '[ -f "$RELEASE_BODY_PATH" ] && [ -s "$RELEASE_BODY_PATH" ]'

    tag_validation = workflow.index(
        'node --experimental-strip-types scripts/release_channel.ts "$TAG_NAME"'
    )
    preflight_assignment = workflow.index(assignment, tag_validation)
    preflight_check = workflow.index(body_check, preflight_assignment)
    docker_publish = workflow.index("docker-publish:")

    assert tag_validation < preflight_assignment < preflight_check < docker_publish
    assert workflow.count(assignment) == 2
    assert workflow.count(body_check) == 2
    assert '--notes-file "$RELEASE_BODY_PATH"' in workflow
    assert "Generate release notes" not in workflow


def test_historical_and_dependency_references_remain_intact():
    cli_lock = (ROOT / "cli/package-lock.json").read_text()
    dashboard_lock = (ROOT / "dashboard/package-lock.json").read_text()
    changelog = (ROOT / "CHANGELOG.md").read_text()

    assert "## [0.9.7] - 2026-08-31" in changelog
    assert "## [0.9.8] - 2026-09-08" in changelog
    assert "## [0.9.6] - 2026-08-26" in changelog
    assert "## [0.9.5] - 2026-08-22" in changelog
    assert "## [0.9.4] - 2026-08-19" in changelog
    assert '"optionator": "^0.9.3"' in cli_lock
    assert '"optionator": "^0.9.3"' in dashboard_lock
