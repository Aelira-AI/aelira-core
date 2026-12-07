"""
Tests for startup validation of critical environment variables (#39).

These tests instantiate src.config.settings.Settings directly with explicit
kwargs so they never depend on the process environment or a real database —
kwargs always win over both env vars and the .env file in pydantic-settings,
so passing them explicitly keeps these tests hermetic regardless of what
ambient env vars (DATABASE_URL, JWT_SECRET, ...) happen to be set in the
runner.
"""

import base64
import logging

import pytest
from cryptography.fernet import Fernet

from src.config.settings import Settings


def _base_kwargs(**overrides):
    """A minimal set of kwargs that should always pass validation.

    Individual tests override one field at a time to isolate the behaviour
    under test.
    """
    kwargs = {
        "database_url": "postgresql://user:pass@localhost:5432/aelira",
        "jwt_secret": "a-real-secret-that-is-not-a-placeholder-12345",
        "jwt_algorithm": "HS256",
        "session_replay_encryption_key": Fernet.generate_key().decode(),
        "smtp_host": "smtp.example.com",
    }
    kwargs.update(overrides)
    return kwargs


class TestValidConfig:
    def test_valid_config_passes(self):
        """A fully-populated, sane config should construct without error."""
        settings = Settings(**_base_kwargs())

        assert settings.database_url == "postgresql://user:pass@localhost:5432/aelira"
        assert settings.jwt_secret == "a-real-secret-that-is-not-a-placeholder-12345"
        assert settings.smtp_host == "smtp.example.com"

    def test_valid_config_passes_with_asyncpg_scheme(self):
        """postgresql+asyncpg:// is an explicitly supported scheme."""
        settings = Settings(
            **_base_kwargs(
                database_url="postgresql+asyncpg://user:pass@localhost:5432/aelira"
            )
        )
        assert settings.database_url.startswith("postgresql+asyncpg://")


class TestCorsOriginsParsing:
    def test_documented_comma_separated_environment_value(self, monkeypatch):
        monkeypatch.setenv(
            "CORS_ORIGINS",
            "https://dashboard.example.org, https://admin.example.org",
        )

        settings = Settings(**_base_kwargs(env="production"))

        assert settings.cors_origins == [
            "https://dashboard.example.org",
            "https://admin.example.org",
        ]

    def test_json_array_environment_value_remains_supported(self, monkeypatch):
        monkeypatch.setenv(
            "CORS_ORIGINS",
            '["https://dashboard.example.org", "https://admin.example.org"]',
        )

        settings = Settings(**_base_kwargs(env="production"))

        assert settings.cors_origins == [
            "https://dashboard.example.org",
            "https://admin.example.org",
        ]


class TestDeploymentIdentityDefaults:
    def test_dashboard_aliases_inherit_public_dashboard_url(self):
        settings = Settings(
            **_base_kwargs(
                public_dashboard_url="https://accessibility.example.edu/",
                dashboard_url="",
                magic_link_base_url="",
            )
        )

        assert settings.dashboard_url == "https://accessibility.example.edu"
        assert settings.magic_link_base_url == "https://accessibility.example.edu"

    def test_dashboard_aliases_can_be_overridden(self):
        settings = Settings(
            **_base_kwargs(
                public_dashboard_url="https://accessibility.example.edu",
                dashboard_url="https://lti.example.edu/",
                magic_link_base_url="https://login.example.edu/",
            )
        )

        assert settings.dashboard_url == "https://lti.example.edu"
        assert settings.magic_link_base_url == "https://login.example.edu"


class TestDatabaseUrlValidation:
    def test_missing_database_url_fails(self):
        """An empty DATABASE_URL must fail fast at startup, not first query."""
        with pytest.raises(ValueError, match="DATABASE_URL must be set"):
            Settings(**_base_kwargs(database_url=""))

    def test_bad_database_url_scheme_fails(self):
        """A non-Postgres scheme (e.g. mysql://, sqlite://) must fail fast."""
        with pytest.raises(ValueError, match="DATABASE_URL must start with"):
            Settings(**_base_kwargs(database_url="mysql://user:pass@localhost/db"))

    def test_database_url_without_scheme_separator_fails(self):
        """A malformed value with no '://' at all still fails cleanly."""
        with pytest.raises(ValueError, match="DATABASE_URL must start with"):
            Settings(**_base_kwargs(database_url="not-a-url-at-all"))

    def test_unsafe_default_database_url_fails(self):
        """Known-unsafe default passwords must still be rejected (pre-existing check)."""
        with pytest.raises(ValueError, match="Unsafe DATABASE_URL"):
            Settings(
                **_base_kwargs(
                    database_url="postgresql://user:change_me@localhost:5432/db"
                )
            )


class TestJwtSecretValidation:
    def test_missing_jwt_secret_fails_for_hs256(self):
        """Empty JWT_SECRET under HS256 (the default) must fail fast."""
        with pytest.raises(ValueError, match="JWT_SECRET must be set"):
            Settings(**_base_kwargs(jwt_secret=""))

    def test_missing_jwt_secret_ok_for_rs256(self):
        """RS256 deployments sign with key files and legitimately leave
        JWT_SECRET empty (see src/auth/jwt_service.py) — must not fail."""
        settings = Settings(**_base_kwargs(jwt_secret="", jwt_algorithm="RS256"))
        assert settings.jwt_secret == ""
        assert settings.jwt_algorithm == "RS256"

    @pytest.mark.parametrize(
        "placeholder",
        ["your-jwt-secret-here", "quickstart-insecure-change-me"],
    )
    def test_placeholder_jwt_secret_warns_but_passes(self, placeholder, caplog):
        """Known placeholders (incl. the quickstart's deliberate default)
        must WARN, never hard-fail — hard-failing on
        quickstart-insecure-change-me would break the zero-config quickstart."""
        with caplog.at_level(logging.WARNING):
            settings = Settings(**_base_kwargs(jwt_secret=placeholder))

        assert settings.jwt_secret == placeholder
        assert any("placeholder" in record.message.lower() for record in caplog.records)

    def test_real_jwt_secret_does_not_warn(self, caplog):
        """A real secret should not trigger the placeholder warning."""
        with caplog.at_level(logging.WARNING):
            Settings(**_base_kwargs(jwt_secret="a-genuinely-random-secret-value"))

        assert not any(
            "placeholder" in record.message.lower() for record in caplog.records
        )


class TestSmtpHostValidation:
    def test_missing_smtp_warns_but_passes(self, caplog):
        """SMTP_HOST unset should warn (email won't work) but not fail startup."""
        with caplog.at_level(logging.WARNING):
            settings = Settings(**_base_kwargs(smtp_host=""))

        assert settings.smtp_host == ""
        assert any("SMTP_HOST" in record.message for record in caplog.records)

    def test_configured_smtp_does_not_warn(self, caplog):
        with caplog.at_level(logging.WARNING):
            Settings(**_base_kwargs(smtp_host="smtp.example.com"))

        assert not any("SMTP_HOST" in record.message for record in caplog.records)


class TestCanvasOAuthAllowlistValidation:
    @pytest.mark.parametrize("env", ["staging", "production"])
    def test_deployed_environment_without_canvas_oauth_does_not_require_allowlist(
        self, env, monkeypatch
    ):
        monkeypatch.delenv("CANVAS_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.delenv("CANVAS_OAUTH_CLIENT_SECRET", raising=False)

        settings = Settings(**_base_kwargs(env=env, canvas_oauth_allowed_origins=""))

        assert settings.canvas_oauth_allowed_origins == ""

    @pytest.mark.parametrize("env", ["staging", "production"])
    def test_deployed_environment_with_canvas_oauth_requires_allowlist(
        self, env, monkeypatch
    ):
        with monkeypatch.context() as context:
            context.setenv("CANVAS_OAUTH_CLIENT_ID", "client-id")
            context.setenv("CANVAS_OAUTH_CLIENT_SECRET", "client-secret")
            with pytest.raises(ValueError, match="CANVAS_OAUTH_ALLOWED_ORIGINS"):
                Settings(
                    **_base_kwargs(
                        env=env,
                        canvas_oauth_allowed_origins="",
                    )
                )

    @pytest.mark.parametrize("env", ["development", "test"])
    def test_local_and_test_environments_do_not_require_canvas_allowlist(self, env):
        settings = Settings(
            **_base_kwargs(
                env=env,
                canvas_oauth_allowed_origins="",
            )
        )

        assert settings.canvas_oauth_allowed_origins == ""


class TestBlackboardOAuthAllowlistValidation:
    @pytest.mark.parametrize("env", ["staging", "production"])
    def test_deployed_environment_without_blackboard_oauth_does_not_require_allowlist(
        self, env, monkeypatch
    ):
        monkeypatch.delenv("BLACKBOARD_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.delenv("BLACKBOARD_OAUTH_CLIENT_SECRET", raising=False)

        settings = Settings(**_base_kwargs(env=env))

        assert settings.blackboard_oauth_allowed_origins == ""

    @pytest.mark.parametrize("env", ["staging", "production"])
    def test_deployed_executable_blackboard_requires_allowlist(self, env, monkeypatch):
        with monkeypatch.context() as context:
            context.setenv("BLACKBOARD_OAUTH_CLIENT_ID", "client-id")
            context.setenv("BLACKBOARD_OAUTH_CLIENT_SECRET", "client-secret")
            with pytest.raises(ValueError, match="BLACKBOARD_OAUTH_ALLOWED_ORIGINS"):
                Settings(
                    **_base_kwargs(
                        env=env,
                        blackboard_oauth_allowed_origins="",
                    )
                )

    @pytest.mark.parametrize("env", ["development", "test"])
    def test_local_and_test_environments_do_not_require_blackboard_allowlist(self, env):
        settings = Settings(
            **_base_kwargs(
                env=env,
                blackboard_oauth_allowed_origins="",
            )
        )

        assert settings.blackboard_oauth_allowed_origins == ""


class TestSessionReplayEncryptionKeyValidation:
    """#1113: cryptography 51.x parses Fernet keys with the strict Rust
    implementation and rejects the standard-base64 '+' and '/' characters
    that 'openssl rand -base64' emits. settings.py checks the alphabet
    itself before calling Fernet(), so the startup error names the URL-safe
    base64 requirement identically whether the pinned cryptography is the
    lenient 50.x or the strict 51.x parser."""

    # 32 raw bytes are the correct Fernet key length, so the only reason
    # these fail Fernet validation is the alphabet — exactly the openssl
    # rand -base64 failure mode from the issue.
    STD_B64_SLASH_KEY = base64.b64encode(b"\xff" * 32).decode()
    STD_B64_PLUS_KEY = base64.b64encode(b"\xf8\x00\x00" * 10 + b"\xf8\x00").decode()

    @staticmethod
    def _kwargs(env, replay_value):
        kwargs = _base_kwargs(env=env)
        kwargs["session_replay_encryption_key"] = replay_value
        return kwargs

    @pytest.mark.parametrize("env", ["staging", "production"])
    @pytest.mark.parametrize(
        "replay_value",
        [STD_B64_SLASH_KEY, STD_B64_PLUS_KEY],
        ids=["standard-b64-slash", "standard-b64-plus"],
    )
    def test_standard_base64_key_names_urlsafe_requirement(self, env, replay_value):
        assert "/" in replay_value or "+" in replay_value
        with pytest.raises(
            ValueError, match=r"SESSION_REPLAY_ENCRYPTION_KEY contains standard-base64"
        ):
            Settings(**self._kwargs(env, replay_value))

    @pytest.mark.parametrize("env", ["staging", "production"])
    def test_standard_base64_error_names_generator(self, env):
        with pytest.raises(ValueError, match=r"Fernet\.generate_key\(\)"):
            Settings(**self._kwargs(env, self.STD_B64_SLASH_KEY))

    @pytest.mark.parametrize("env", ["staging", "production"])
    def test_urlsafe_fernet_key_passes(self, env, monkeypatch):
        monkeypatch.delenv("CANVAS_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.delenv("CANVAS_OAUTH_CLIENT_SECRET", raising=False)
        monkeypatch.delenv("BLACKBOARD_OAUTH_CLIENT_ID", raising=False)
        monkeypatch.delenv("BLACKBOARD_OAUTH_CLIENT_SECRET", raising=False)
        generated = Fernet.generate_key().decode()

        settings = Settings(**self._kwargs(env, generated))

        assert settings.session_replay_encryption_key == generated

    def test_non_fernet_key_error_names_urlsafe_requirement(self):
        """Anything else Fernet rejects (wrong length, garbage) must also
        point at the URL-safe base64 / Fernet.generate_key() requirement,
        not just re-raise the parser's opaque message."""
        with pytest.raises(ValueError, match=r"URL-safe base64"):
            Settings(**self._kwargs("production", "not-a-fernet-key"))
