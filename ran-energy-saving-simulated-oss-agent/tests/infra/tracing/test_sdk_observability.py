"""Tests of the sample-side A2A-T SDK observability switch (``local|both``)."""

from __future__ import annotations

import base64
import logging
from types import SimpleNamespace

import pytest
from infra.tracing import sdk as sdk_observability


def _config(**overrides: object) -> SimpleNamespace:
    """Build the subset of ``SampleConfig`` the switch reads."""
    values: dict[str, object] = {
        "trace_source": "local",
        "trace_backend": "langfuse",
        "sdk_otlp_endpoint": "",
        "sdk_otlp_protocol": "http/protobuf",
        "langfuse_base_url": "https://lf.example",
        "langfuse_public_key": "pk-lf-test",
        "langfuse_secret_key": "sk-lf-test",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_local_is_the_default_and_disables_every_sdk_surface() -> None:
    config = _config()

    assert sdk_observability.sdk_trace_enabled(config) is False
    assert sdk_observability.sdk_observability_config(config) is None
    assert sdk_observability.sdk_child_env(config, service_name="ui") == {}


def test_both_derives_the_langfuse_otlp_endpoint_and_auth_headers() -> None:
    config = _config(trace_source="both")

    sdk_config = sdk_observability.sdk_observability_config(config)

    assert sdk_config is not None
    assert sdk_config.endpoint == "https://lf.example/api/public/otel"
    assert sdk_config.protocol == "http/protobuf"
    auth = base64.b64encode(b"pk-lf-test:sk-lf-test").decode("ascii")
    assert dict(sdk_config.otlp_headers or {}) == {
        "Authorization": f"Basic {auth}",
        "x-langfuse-public-key": "pk-lf-test",
        "x-langfuse-ingestion-version": "4",
        "x-langfuse-sdk-name": "python",
        "x-langfuse-sdk-version": "5.1.0",
    }
    # Langfuse ingests traces only.
    assert sdk_config.metric_enabled is False
    assert sdk_config.log_enabled is False
    assert sdk_config.attribute_provider is not None

    env = sdk_observability.sdk_child_env(config, service_name="ran-energy-saving-ui")
    assert env == {
        "A2AT_SAMPLE_TRACE_SOURCE": "both",
        "OTEL_SERVICE_NAME": "ran-energy-saving-ui",
    }


def test_both_derives_the_langsmith_otlp_endpoint_and_headers() -> None:
    config = _config(
        trace_source="both",
        trace_backend="langsmith",
        langsmith_api_key="lsv2-test",
        langsmith_endpoint="https://api.smith.langchain.com",
        langsmith_workspace_id="ws-1",
        langsmith_agent_id="default",
        langsmith_agent_environment="production",
    )

    sdk_config = sdk_observability.sdk_observability_config(config)

    assert sdk_config is not None
    # The SDK appends /v1/traces itself; LangSmith's base is <endpoint>/otel.
    assert sdk_config.endpoint == "https://api.smith.langchain.com/otel"
    assert dict(sdk_config.otlp_headers or {}) == {
        "x-api-key": "lsv2-test",
        "X-Tenant-Id": "ws-1",
        "Langsmith-Agent-Id": "default",
        "Langsmith-Agent-Environment": "production",
    }
    assert sdk_config.metric_enabled is False
    assert sdk_config.log_enabled is False

    env = sdk_observability.sdk_child_env(config, service_name="ran-energy-saving-ui")
    assert env == {
        "A2AT_SAMPLE_TRACE_SOURCE": "both",
        "OTEL_SERVICE_NAME": "ran-energy-saving-ui",
    }


def test_langsmith_both_without_a_key_fails_loudly() -> None:
    config = _config(
        trace_source="both",
        trace_backend="langsmith",
        langsmith_api_key="",
        langsmith_endpoint="",
    )

    with pytest.raises(ValueError, match="A2AT_SAMPLE_SDK_OTLP_ENDPOINT"):
        sdk_observability.sdk_child_env(config, service_name="ui")


def test_an_explicit_collector_endpoint_works_without_langfuse_keys() -> None:
    config = _config(
        trace_source="both",
        sdk_otlp_endpoint="http://127.0.0.1:4318",
        langfuse_public_key="",
        langfuse_secret_key="",
    )

    sdk_config = sdk_observability.sdk_observability_config(config)

    assert sdk_config is not None
    assert sdk_config.endpoint == "http://127.0.0.1:4318"
    assert sdk_config.otlp_headers is None


def test_both_without_an_endpoint_or_keys_fails_loudly() -> None:
    config = _config(
        trace_source="both",
        langfuse_base_url="",
        langfuse_public_key="",
        langfuse_secret_key="",
    )

    with pytest.raises(ValueError, match="A2AT_SAMPLE_SDK_OTLP_ENDPOINT"):
        sdk_observability.sdk_child_env(config, service_name="ui")


def test_a_missing_global_provider_is_reported_only_in_both_mode(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        sdk_observability,
        "_sdk_status",
        lambda: (False, "user", "user-installed provider detected; auto-config skipped"),
    )
    caplog.set_level(logging.WARNING, logger="infra.tracing.sdk")

    sdk_observability.warn_if_sdk_unconfigured(_config())
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    sdk_observability.warn_if_sdk_unconfigured(_config(trace_source="both"))
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "SDK OTel provider" in message
    assert "provider_owner=user" in message


def test_a_configured_sdk_provider_is_not_reported(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sdk_observability, "_sdk_status", lambda: (True, "sdk", "sdk auto-configured"))
    caplog.set_level(logging.WARNING, logger="infra.tracing.sdk")

    sdk_observability.warn_if_sdk_unconfigured(_config(trace_source="both"))

    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_flushing_without_a_provider_is_a_no_op() -> None:
    class Provider:
        def __init__(self) -> None:
            self.calls: list[float] = []

        def force_flush(self, timeout_millis: float | None = None) -> bool:
            self.calls.append(timeout_millis or 0.0)
            return True

    provider = Provider()
    sdk_observability.flush_sdk_trace_provider(timeout_seconds=5, provider=provider)

    assert provider.calls == [5000]

    sdk_observability.flush_sdk_trace_provider(timeout_seconds=5, provider=object())


def test_flush_is_registered_at_exit_only_in_both_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registered: list[object] = []
    monkeypatch.setattr(sdk_observability.atexit, "register", registered.append)

    sdk_observability.install_flush_at_exit(_config())
    assert registered == []

    sdk_observability.install_flush_at_exit(_config(trace_source="both"))
    assert registered == [sdk_observability.flush_sdk_trace_provider]


def test_flush_without_an_explicit_provider_uses_the_sdk_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import a2a_t.observability as observability

    calls: list[int] = []
    monkeypatch.setattr(observability, "flush", lambda timeout_seconds=5: calls.append(timeout_seconds))

    sdk_observability.flush_sdk_trace_provider(timeout_seconds=2)

    assert calls == [2]


_TRACEPARENT = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"


def test_push_linker_is_a_no_op_in_local_mode() -> None:
    link = sdk_observability.push_linker(_config())

    with link(_TRACEPARENT, "task-1", "ctx-1") as span:
        assert span is None


def test_push_linker_links_the_push_in_both_mode() -> None:
    link = sdk_observability.push_linker(_config(trace_source="both"))

    with link(_TRACEPARENT, "task-1", "ctx-1") as span:
        assert span is not None


def test_push_linker_ignores_a_malformed_traceparent() -> None:
    link = sdk_observability.push_linker(_config(trace_source="both"))

    with link("not-a-traceparent", "task-1", "ctx-1") as span:
        assert span is None
