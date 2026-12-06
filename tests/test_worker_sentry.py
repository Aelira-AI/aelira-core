from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, call


def test_worker_sentry_is_optional_and_uses_bounded_configuration(
    monkeypatch,
) -> None:
    from src.monitoring.worker_sentry import init_worker_sentry

    initialize = MagicMock()
    set_tag = MagicMock()
    monkeypatch.setattr("sentry_sdk.init", initialize)
    monkeypatch.setattr("sentry_sdk.set_tag", set_tag)
    monkeypatch.delenv("SENTRY_DSN", raising=False)

    assert init_worker_sentry(SimpleNamespace(env="test", api_version="0.9.7")) is False
    initialize.assert_not_called()

    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "production")
    monkeypatch.setenv("SENTRY_RELEASE", "aelira-backend@test-release")

    assert init_worker_sentry(SimpleNamespace(env="test", api_version="0.9.7")) is True
    initialize.assert_called_once()
    assert initialize.call_args.kwargs["dsn"] == "https://public@example.invalid/1"
    assert initialize.call_args.kwargs["environment"] == "production"
    assert initialize.call_args.kwargs["release"] == "aelira-backend@test-release"
    assert "send_default_pii" not in initialize.call_args.kwargs
    data_collection = initialize.call_args.kwargs["data_collection"]
    assert data_collection["user_info"] is False
    assert data_collection["http_bodies"] == []
    assert initialize.call_args.kwargs["attach_stacktrace"] is False
    set_tag.assert_called_once_with("service", "worker")


def test_worker_sentry_init_is_a_pii_posture_tripwire(monkeypatch) -> None:
    """Guard the explicit PII-safe posture against sentry-sdk 3.x defaults.

    sentry-sdk 3.0 removed send_default_pii (passing it now raises
    TypeError) and made data_collection defaults more permissive than the
    old send_default_pii=False, so this asserts the init call omits the
    removed option, pins user_info off / http_bodies empty, and that the
    map validates against the installed 3.x SDK resolver.
    """
    from src.monitoring.worker_sentry import init_worker_sentry

    initialize = MagicMock()
    monkeypatch.setattr("sentry_sdk.init", initialize)
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")

    assert init_worker_sentry(SimpleNamespace(env="test", api_version="0.9.7")) is True

    kwargs = initialize.call_args.kwargs
    assert "send_default_pii" not in kwargs
    assert kwargs["attach_stacktrace"] is False
    data_collection = kwargs["data_collection"]
    assert data_collection["user_info"] is False
    assert data_collection["http_bodies"] == []
    assert data_collection["database_query_data"] is False

    # The map must be accepted by the installed 3.x SDK and resolve to the
    # same PII-safe posture (fails if a key drifts out of the option surface).
    from sentry_sdk.data_collection import _resolve_data_collection

    resolved = _resolve_data_collection({"data_collection": data_collection})
    assert resolved["user_info"] is False
    assert resolved["http_bodies"] == []
    assert resolved["database_query_data"] is False
    assert resolved["queues"] is False
    assert resolved["http_headers"] == {
        "request": {
            "mode": "denylist",
            "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
        }
    }

    # The API init shares the same constant: no init site may revive the
    # removed send_default_pii option.
    from pathlib import Path

    main_src = (Path(__file__).resolve().parents[1] / "src/api/main.py").read_text()
    assert "send_default_pii=" not in main_src  # kwarg form, not the prose
    assert "data_collection=PII_SAFE_DATA_COLLECTION" in main_src


def test_terminal_job_failure_event_is_bounded_and_tenant_safe(monkeypatch) -> None:
    from src.monitoring.worker_sentry import capture_terminal_job_failure

    scope = MagicMock()
    capture = MagicMock(return_value="event-id")
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setattr("sentry_sdk.new_scope", lambda: nullcontext(scope))
    monkeypatch.setattr("sentry_sdk.capture_message", capture)

    event_id = capture_terminal_job_failure(
        job_id="job-a",
        job_type="scan",
        error_code="local_scan_input_unavailable",
        failure_kind="deterministic",
        attempt_count=1,
        max_retries=3,
    )

    assert event_id == "event-id"
    assert scope.set_tag.call_args_list == [
        call("job_type", "scan"),
        call("error_code", "local_scan_input_unavailable"),
        call("failure_kind", "deterministic"),
    ]
    scope.set_context.assert_called_once_with(
        "durable_job",
        {
            "job_id": "job-a",
            "attempt_count": 1,
            "max_retries": 3,
        },
    )
    assert "payload" not in repr(scope.mock_calls)
    assert "department" not in repr(scope.mock_calls)
    capture.assert_called_once_with(
        "Durable job failed: scan/local_scan_input_unavailable",
        level="error",
    )


def test_expected_cancellation_does_not_emit_sentry_event(monkeypatch) -> None:
    from src.monitoring.worker_sentry import capture_terminal_job_failure

    capture = MagicMock()
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setattr("sentry_sdk.capture_message", capture)

    assert (
        capture_terminal_job_failure(
            job_id="job-a",
            job_type="scan",
            error_code="scan_cancelled",
            failure_kind="deterministic",
            attempt_count=1,
            max_retries=3,
        )
        is None
    )
    capture.assert_not_called()


def test_worker_entrypoint_initializes_sentry_before_event_loop(monkeypatch) -> None:
    from src.jobs import worker

    events: list[str] = []
    settings = SimpleNamespace(env="test", api_version="0.9.7")

    def run(coroutine) -> None:
        coroutine.close()
        events.append("event_loop")

    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(
        worker,
        "init_worker_sentry",
        lambda actual: events.append("sentry") if actual is settings else None,
    )
    monkeypatch.setattr(worker.asyncio, "run", run)

    worker.main()

    assert events == ["sentry", "event_loop"]
