import asyncio
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from a2a_t.observability.client_call import a2at_client_call


@pytest.fixture()
def exporter():
    exporter = InMemorySpanExporter()
    trace.set_tracer_provider(TracerProvider())
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture()
def _meter_reader():
    from opentelemetry import metrics as metrics_api
    reader = InMemoryMetricReader()
    metrics_api.set_meter_provider(MeterProvider(metric_readers=[reader]))
    import a2a_t.observability.call_core as cc
    cc._METRICS.clear()
    yield reader
    cc._METRICS.clear()


def _headers_with_parent():
    root = trace.get_tracer("t").start_span("root")
    from a2a_t.observability.propagation import traceparent_from_span_context
    tp = traceparent_from_span_context(root.get_span_context())
    return {"traceparent": tp}, root.get_span_context()


class TestA2atClientCall:
    def test_span_created_with_attributes_and_kind(self, exporter):
        with a2at_client_call("SendMessage", task_id="T1", context_id="C1",
                              message_id="M1", extensions=("ext-a",), parts_count=2,
                              protocol="http_json") as call:
            assert call.span is not None
        span = exporter.get_finished_spans()[-1]
        assert span.name == "SendMessage"
        from opentelemetry.trace import SpanKind
        assert span.kind == SpanKind.CLIENT
        attrs = span.attributes or {}
        assert attrs["gen_ai.operation.name"] == "SendMessage"
        assert attrs["gen_ai.agent.a2a.task_id"] == "T1"

    def test_headers_traceparent_injected(self, exporter):
        with a2at_client_call("SendMessage") as call:
            assert "traceparent" in call.headers
            tp = call.headers["traceparent"]
        span = exporter.get_finished_spans()[-1]
        assert tp.split("-")[2] == f"{span.context.span_id:016x}"   # span_id 是第 3 段（结尾是 flags）

    def test_existing_traceparent_used_as_parent(self, exporter):
        headers, root_sc = _headers_with_parent()
        with a2at_client_call("SendMessage", headers=headers):
            pass
        span = exporter.get_finished_spans()[-1]
        assert span.parent is not None and span.parent.span_id == root_sc.span_id

    def test_ambient_used_when_no_traceparent(self, exporter):
        with trace.get_tracer("t").start_as_current_span("biz") as biz:
            with a2at_client_call("SendMessage"):
                pass
        span = [s for s in exporter.get_finished_spans() if s.name == "SendMessage"][-1]
        assert span.parent is not None and span.parent.span_id == biz.get_span_context().span_id

    def test_reused_headers_dict_second_call_parents_first(self, exporter):
        # 复用坑回归（与装饰器 service_parameters 语义一致）：同一 dict 第二次调用
        # 以第一次的 span 为 parent——文档化的行为，不是 bug；断言其确定性
        headers: dict[str, str] = {}
        with a2at_client_call("SendMessage", headers=headers) as c1:
            first_span = c1.span
        with a2at_client_call("SendMessage", headers=headers) as c2:
            second_span = c2.span
        assert first_span.context.span_id != second_span.context.span_id
        assert second_span.parent is not None
        assert second_span.parent.span_id == first_span.context.span_id

    def test_current_span_inside_block(self, exporter):
        from a2a_t.observability import _otel_compat
        with a2at_client_call("SendMessage") as call:
            current = _otel_compat.get_current_span()
            assert current.get_span_context().span_id == call.span.get_span_context().span_id
        assert not _otel_compat.get_current_span().get_span_context().is_valid  # 退出后无残留

    def test_exception_sets_error_status(self, exporter):
        from opentelemetry.trace import StatusCode
        with pytest.raises(ValueError, match="boom"):
            with a2at_client_call("SendMessage"):
                raise ValueError("boom")
        span = exporter.get_finished_spans()[-1]
        assert span.status.status_code == StatusCode.ERROR

    async def test_cancelled_sets_error_cancelled(self, exporter):
        from opentelemetry.trace import StatusCode
        with pytest.raises(asyncio.CancelledError):
            with a2at_client_call("SendMessage"):
                raise asyncio.CancelledError()
        span = exporter.get_finished_spans()[-1]
        assert span.status.status_code == StatusCode.ERROR
        assert span.status.description == "cancelled"

    def test_trace_off_noop_headers_untouched(self, exporter, monkeypatch):
        from a2a_t.observability import _otel_compat
        monkeypatch.setattr(_otel_compat, "_TRACE_ENABLED", False)
        headers = {"x-custom": "v"}
        with a2at_client_call("SendMessage", headers=headers) as call:
            assert call.span is None
        assert headers == {"x-custom": "v"}
        assert not exporter.get_finished_spans()

    def test_metrics_recorded_when_trace_off(self, _meter_reader):
        # 信号独立：trace 关时指标照记（spec：退出记双指标，信号独立）
        from a2a_t.observability import _otel_compat
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(_otel_compat, "_TRACE_ENABLED", False)
        try:
            with a2at_client_call("SendMessage") as call:
                assert call.span is None
        finally:
            monkeypatch.undo()
        data = _meter_reader.get_metrics_data()
        names = {m.name for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics}
        assert "gen_ai.client.operation.duration" in names

    def test_metrics_only_path_triggers_auto_config(self, exporter, _meter_reader, monkeypatch):
        # 指南 §4 降级表承诺：A2AT_TRACE_ENABLED=false 时指标照记——auto-config
        # 必须在 trace 分支之外触发，否则 metrics-only 路径记到 proxy meter（静默不可见）
        import importlib

        from a2a_t.observability import _otel_compat

        obs_setup = importlib.import_module("a2a_t.observability.setup")

        monkeypatch.setattr(_otel_compat, "_TRACE_ENABLED", False)
        monkeypatch.setattr(obs_setup, "_otel_configured", False)
        spy_calls: list[Any] = []
        monkeypatch.setattr(
            obs_setup, "ensure_otel_configured",
            lambda config=None: spy_calls.append(config),
        )
        with a2at_client_call("SendMessage") as call:
            assert call.span is None  # trace 关：无 span
        assert len(spy_calls) == 1  # auto-config 仍被触发（metrics-only 路径）
        assert spy_calls[0] is not None
        data = _meter_reader.get_metrics_data()
        names = {m.name for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics}
        assert "gen_ai.client.operation.duration" in names  # 指标路径真实走到
        assert "a2at.task.request.duration" in names

    def test_headers_none_owns_dict(self, exporter):
        with a2at_client_call("SendMessage") as call:
            assert isinstance(call.headers, dict)
            assert "traceparent" in call.headers

    def test_metadata_negotiation_attributes(self, exporter):
        with a2at_client_call("SendMessage", message_metadata={
            "negotiationContext": {"id": "N9", "round": 2, "maxRounds": 5, "performative": "PROPOSE"},
        }):
            pass
        attrs = exporter.get_finished_spans()[-1].attributes or {}
        assert attrs["gen_ai.agent.a2at.negotiation.id"] == "N9"
        assert attrs["gen_ai.agent.a2at.negotiation.round"] == 2

    def test_master_off_total_noop(self, exporter, _meter_reader, monkeypatch):
        from a2a_t.observability import _otel_compat
        monkeypatch.setattr(_otel_compat, "_ENABLED", False)
        headers = {}
        with a2at_client_call("SendMessage", headers=headers) as call:
            assert call.span is None
        assert headers == {}
        data = _meter_reader.get_metrics_data()
        assert data is None

    # ----------------------------------------------------------------------------------
    # F: data volume control — span_filter（创建点过滤；异常吞掉 + WARN + 默认创建）
    # ----------------------------------------------------------------------------------

    def test_span_filter_drops_client_call_span(self, exporter, _meter_reader):
        from a2a_t.observability.config import A2ATObservabilityConfig

        config = A2ATObservabilityConfig(span_filter=lambda name, attrs: name != "SendMessage")
        headers: dict[str, str] = {}
        with a2at_client_call("SendMessage", headers=headers, config=config) as call:
            assert call.span is None
        assert "traceparent" not in headers  # span 未创建 → 无注入
        assert not exporter.get_finished_spans()

    def test_span_filter_sees_operation_and_attribute_snapshot(self, exporter):
        from a2a_t.observability.config import A2ATObservabilityConfig

        seen: list[tuple[str, dict]] = []

        def keep(name, attrs):
            seen.append((name, dict(attrs)))
            return True

        config = A2ATObservabilityConfig(span_filter=keep)
        with a2at_client_call("SendMessage", task_id="T2", context_id="C2", config=config):
            pass
        name, attrs = seen[-1]
        assert name == "SendMessage"
        assert attrs["gen_ai.operation.name"] == "SendMessage"
        assert attrs["gen_ai.agent.a2a.task_id"] == "T2"

    def test_span_filter_exception_still_creates(self, exporter, caplog):
        import logging as _logging

        from a2a_t.observability.config import A2ATObservabilityConfig

        def bad_filter(name, attrs):
            raise RuntimeError("filter boom")

        config = A2ATObservabilityConfig(span_filter=bad_filter)
        with caplog.at_level(_logging.WARNING, logger="a2at.observability"):
            with a2at_client_call("SendMessage", config=config) as call:
                assert call.span is not None
        assert exporter.get_finished_spans()

    def test_span_filter_off_behavior_unchanged(self, exporter):
        """F 控制组：未配置 filter → 现行为（span + traceparent 注入）。"""
        headers: dict[str, str] = {}
        with a2at_client_call("SendMessage", headers=headers) as call:
            assert call.span is not None
        assert "traceparent" in headers
        assert exporter.get_finished_spans()
