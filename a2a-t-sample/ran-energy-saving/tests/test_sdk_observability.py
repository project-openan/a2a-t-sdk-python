"""Tests of the sample-side A2A-T SDK observability switch (``local|both``)."""

from __future__ import annotations

import base64
import logging
from types import SimpleNamespace

import pytest
from shared import sdk_observability


def _config(**overrides: object) -> SimpleNamespace:
    """Build the subset of ``SampleConfig`` the switch reads."""
    values: dict[str, object] = {
        "trace_source": "local",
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

    env = sdk_observability.sdk_child_env(config, service_name="ran-energy-saving-ui")
    auth = base64.b64encode(b"pk-lf-test:sk-lf-test").decode("ascii")
    assert env == {
        "A2AT_SAMPLE_TRACE_SOURCE": "both",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://lf.example/api/public/otel",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_HEADERS": (
            f"Authorization=Basic {auth}"
            ",x-langfuse-public-key=pk-lf-test"
            ",x-langfuse-ingestion-version=4"
            ",x-langfuse-sdk-name=python"
            ",x-langfuse-sdk-version=5.1.0"
        ),
        "A2AT_OBSERVABILITY_ENABLED": "true",
        "A2AT_TRACE_ENABLED": "true",
        "A2AT_METRIC_ENABLED": "false",
        "A2AT_LOG_ENABLED": "false",
        "A2AT_CONSOLE_EXPORTER": "false",
        "A2AT_EXPORTER_PROTOCOL": "http/protobuf",
        "OTEL_SERVICE_NAME": "ran-energy-saving-ui",
    }


def test_an_explicit_collector_endpoint_works_without_langfuse_keys() -> None:
    config = _config(
        trace_source="both",
        sdk_otlp_endpoint="http://127.0.0.1:4318",
        langfuse_public_key="",
        langfuse_secret_key="",
    )

    env = sdk_observability.sdk_child_env(config, service_name="ran-agent")

    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:4318"
    assert "OTEL_EXPORTER_OTLP_HEADERS" not in env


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
    monkeypatch.setattr(sdk_observability, "_is_configured", lambda: False)
    caplog.set_level(logging.WARNING, logger="shared.sdk_observability")

    sdk_observability.warn_if_sdk_unconfigured(_config())
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]

    sdk_observability.warn_if_sdk_unconfigured(_config(trace_source="both"))
    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "SDK OTel provider" in warnings[0].getMessage()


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
