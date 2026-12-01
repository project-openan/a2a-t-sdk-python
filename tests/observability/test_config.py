from __future__ import annotations

import logging

import pytest

from a2a_t.observability.config import A2ATObservabilityConfig


def test_public_fields_defaults(monkeypatch) -> None:
    from a2a_t.observability.config import A2ATObservabilityConfig

    monkeypatch.delenv("A2AT_OBSERVABILITY_ENABLED", raising=False)
    monkeypatch.delenv("A2AT_TRACE_ENABLED", raising=False)
    monkeypatch.delenv("A2AT_METRIC_ENABLED", raising=False)
    monkeypatch.delenv("A2AT_LOG_ENABLED", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("A2AT_EXPORTER_PROTOCOL", raising=False)
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)
    c = A2ATObservabilityConfig()
    assert c.enabled is True
    assert c.trace_enabled is True
    assert c.metric_enabled is True
    assert c.log_enabled is True
    assert c.endpoint is None
    assert c.protocol == "grpc"
    assert c.service_name is None


def test_env_fills_unset(monkeypatch) -> None:
    from a2a_t.observability.config import A2ATObservabilityConfig

    monkeypatch.setenv("A2AT_OBSERVABILITY_ENABLED", "false")
    monkeypatch.setenv("A2AT_TRACE_ENABLED", "false")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://c:4317")
    monkeypatch.setenv("A2AT_EXPORTER_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "my-agent")
    c = A2ATObservabilityConfig()
    assert c.enabled is False
    assert c.trace_enabled is False
    assert c.endpoint == "http://c:4317"
    assert c.protocol == "http/protobuf"
    assert c.service_name == "my-agent"


def test_explicit_beats_env(monkeypatch) -> None:
    from a2a_t.observability.config import A2ATObservabilityConfig

    monkeypatch.setenv("A2AT_OBSERVABILITY_ENABLED", "true")
    c = A2ATObservabilityConfig(enabled=False)
    assert c.enabled is False


def test_internal_regex_fields() -> None:
    from a2a_t.observability.config import A2ATObservabilityConfig

    c = A2ATObservabilityConfig(
        task_type_regex=r"任务类型[:：]\s*(\S+)",
        notification_topic_regex=r"通知主题[:：]\s*(\S+)",
        authorization_policy_operation_type_regex=r"操作类型[:：]\s*(\S+)",
    )
    assert c.task_type_regex is not None
    assert c.invoke_task_type_provider is not None  # method exists from v2


def test_authorization_tail_cleanup_and_v3_key() -> None:
    from a2a_t.observability.attributes import ATTR_AUTHORIZATION_POLICY_OPERATION_TYPE

    c = A2ATObservabilityConfig(
        authorization_policy_operation_type_regex=r"##\s*授权策略的操作类型\s*\n+\s*(\S[^\n]*)"
    )
    view = {"k": "## 授权策略的操作类型\n新增授权策略（必填）\n"}
    result = c.invoke_authorization_provider(view)
    assert result is not None
    assert result[ATTR_AUTHORIZATION_POLICY_OPERATION_TYPE] == "新增授权策略"


def test_task_type_multiline_heading_extraction() -> None:
    c = A2ATObservabilityConfig(task_type_regex=r"##\s*任务类型\(Task Type\)\s*\n+\s*(\S[^\n]*)")
    view = {"prompt": "## 任务类型(Task Type)\n\n新增基站开通\n\n要求\n"}
    assert c.invoke_task_type_provider(view) == "新增基站开通"


# --------------------------------------------------------------------------------------
# E1: otlp_headers — secret-safe exporter headers (repr=False)
# --------------------------------------------------------------------------------------


def test_otlp_headers_default_none() -> None:
    from a2a_t.observability.config import A2ATObservabilityConfig

    config = A2ATObservabilityConfig()
    assert config.otlp_headers is None


def test_otlp_headers_hidden_from_repr() -> None:
    """E1: otlp_headers carries Bearer tokens; repr must never leak them into logs/exceptions."""
    from a2a_t.observability.config import A2ATObservabilityConfig

    config = A2ATObservabilityConfig(otlp_headers={"Authorization": "Bearer sk-secret"})
    assert "sk-secret" not in repr(config)
    assert "otlp_headers" not in repr(config)
    assert config.otlp_headers == {"Authorization": "Bearer sk-secret"}


# --------------------------------------------------------------------------------------
# F: data volume control — event_span_enabled / span_filter / scope_allowlist / sampler
# --------------------------------------------------------------------------------------


def test_event_span_enabled_default_true(monkeypatch) -> None:
    """F: per-event spans stay ON by default (current behavior)."""
    monkeypatch.delenv("A2AT_EVENT_SPAN_ENABLED", raising=False)
    assert A2ATObservabilityConfig().resolved_event_span_enabled is True


def test_event_span_enabled_env(monkeypatch) -> None:
    """F: A2AT_EVENT_SPAN_ENABLED env resolution (false → off, true → on)."""
    monkeypatch.setenv("A2AT_EVENT_SPAN_ENABLED", "false")
    assert A2ATObservabilityConfig().resolved_event_span_enabled is False
    monkeypatch.setenv("A2AT_EVENT_SPAN_ENABLED", "true")
    assert A2ATObservabilityConfig().resolved_event_span_enabled is True


def test_event_span_enabled_explicit_beats_env(monkeypatch) -> None:
    """F: explicit constructor value wins over the env var."""
    monkeypatch.setenv("A2AT_EVENT_SPAN_ENABLED", "true")
    assert A2ATObservabilityConfig(event_span_enabled=False).resolved_event_span_enabled is False


def test_data_volume_fields_default_none() -> None:
    """F: all four switches are opt-in — unset means current behavior."""
    config = A2ATObservabilityConfig()
    assert config.event_span_enabled is None
    assert config.span_filter is None
    assert config.scope_allowlist is None
    assert config.sampler is None


def test_invoke_span_filter_unset_allows_everything() -> None:
    """F: no filter configured → every span allowed (zero overhead path)."""
    assert A2ATObservabilityConfig().invoke_span_filter("SendMessage", {}) is True


def test_invoke_span_filter_drops_on_false() -> None:
    """F: filter returning False blocks the span; snapshot attrs are passed through."""
    seen: list[tuple[str, dict[str, object]]] = []

    def keep(name: str, attrs: dict[str, object]) -> bool:
        seen.append((name, attrs))
        return not name.endswith("-event")

    config = A2ATObservabilityConfig(span_filter=keep)
    assert config.invoke_span_filter("SendStreamingMessage-event", {"task.id": "T60"}) is False
    assert config.invoke_span_filter("SendMessage", {}) is True
    assert seen[0] == ("SendStreamingMessage-event", {"task.id": "T60"})


def test_invoke_span_filter_exception_defaults_to_create(caplog: pytest.LogCaptureFixture) -> None:
    """F: a raising filter must never silently drop spans — WARN + default create."""

    def bad_filter(name: str, attrs: object) -> bool:
        raise RuntimeError("filter boom")

    config = A2ATObservabilityConfig(span_filter=bad_filter)
    with caplog.at_level(logging.WARNING, logger="a2at.observability"):
        assert config.invoke_span_filter("SendMessage", {}) is True
    assert any("span_filter" in record.getMessage() for record in caplog.records)
