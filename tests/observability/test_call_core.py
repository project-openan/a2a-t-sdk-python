import asyncio
import time

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from a2a_t.observability.call_core import (
    ClientCallFields,
    inject_traceparent_from_span,
    record_client_call_metrics,
    set_call_status,
    write_client_call_attributes,
)
from a2a_t.observability.config import A2ATObservabilityConfig
from a2a_t.observability.llm_stash import clear_llm_usage

# spec §3.1.1 豁免键：usage 仅装饰器经 LLMUsageStash 自动写入，
# 手工 API 无 stash 语义（"不适用"），不参与 parity 键集比较。
_SPEC_EXEMPT_USAGE_KEYS = frozenset({
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.request.model",
})


@pytest.fixture(autouse=True)
def _clean_llm_usage_stash():
    # 等价输入原则：清理上游测试泄漏的 LLMUsageStash ContextVar（全量套件下
    # tests/llm 触发 llm_decorator.set_llm_usage 后未清理），两侧都从空 stash 起跑。
    clear_llm_usage()
    yield
    clear_llm_usage()


@pytest.fixture()
def exporter():
    exporter = InMemorySpanExporter()
    trace.set_tracer_provider(TracerProvider())
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture(autouse=True)
def _meter():
    reader = InMemoryMetricReader()
    from opentelemetry import metrics as metrics_api
    metrics_api.set_meter_provider(MeterProvider(metric_readers=[reader]))
    import a2a_t.observability.call_core as cc
    cc._METRICS.clear()
    yield reader
    cc._METRICS.clear()


def _span(name="s"):
    return trace.get_tracer("t").start_span(name)


_TASK_T_URI = "https://projects.tmforum.org/a2aproject/telecommunication/extensions/Task-T"


def test_write_attributes_full_parity_set(exporter):
    span = _span()
    fields = ClientCallFields(
        operation="SendMessage", task_id="T1", context_id="C1", message_id="M1",
        role="user", extensions=("ext-a",), parts_count=3, protocol="http_json",
        message_metadata={
            _TASK_T_URI: "prompt",
            "negotiationContext": {"id": "N1", "round": 1, "maxRounds": 5, "performative": "PROPOSE"},
            "promptText": "## 任务类型(Task Type)\n\n fault-query",
        },
        config=A2ATObservabilityConfig(),
    )
    write_client_call_attributes(span, fields)
    span.end()
    attrs = exporter.get_finished_spans()[-1].attributes or {}
    assert attrs["gen_ai.operation.name"] == "SendMessage"
    assert attrs["gen_ai.agent.a2a.operation.name"] == "SendMessage"
    assert attrs["gen_ai.agent.a2a.task_id"] == "T1"
    assert attrs["gen_ai.agent.a2at.task.id"] == "T1"
    assert attrs["gen_ai.agent.a2a.context_id"] == "C1"
    assert attrs["gen_ai.conversation.id"] == "C1"
    assert attrs["gen_ai.agent.a2a.message_id"] == "M1"
    assert attrs["gen_ai.agent.a2a.role"] == "user"
    assert attrs["gen_ai.agent.a2a.extensions"] == "ext-a"
    assert attrs["gen_ai.agent.a2a.parts.number"] == 3
    assert attrs["gen_ai.agent.a2a.protocol"] == "http_json"
    assert attrs["gen_ai.agent.a2at.extension.name"] == "Task-T"
    assert attrs["gen_ai.agent.a2at.negotiation.id"] == "N1"
    assert attrs["gen_ai.agent.a2at.negotiation.round"] == 1
    assert attrs["gen_ai.agent.a2at.negotiation.max_rounds"] == 5
    assert attrs["gen_ai.agent.a2at.negotiation.performative"] == "PROPOSE"
    assert attrs["gen_ai.agent.a2at.task.type"] == "fault-query"


async def test_write_attributes_parity_guard_vs_decorator(exporter):
    """口径守护（spec §3.1.1）：等价输入下，a2at_client_call 与装饰器 entry span 的属性键集与取值一致。"""
    from a2a_t.observability.client.transport_decorator import A2ATClientTransportDecorator
    from a2a_t.observability.client_call import a2at_client_call
    from tests.observability.stubs import FakeClientTransport, FakeContext, make_send_request

    metadata = {
        _TASK_T_URI: "prompt",
        "negotiationContext": {"id": "N1", "round": 1, "maxRounds": 5, "performative": "PROPOSE"},
        "promptText": "## 任务类型(Task Type)\n\n fault-management query",
    }

    request = make_send_request(metadata, task_id="T1", context_id="C1")
    request.message.message_id = "M1"
    request.message.parts = ["part-1"]
    decorator = A2ATClientTransportDecorator(FakeClientTransport())
    await decorator.send_message(request, context=FakeContext())
    decorator_span = exporter.get_finished_spans()[-1]

    with a2at_client_call(
        "SendMessage", task_id="T1", context_id="C1", message_id="M1",
        role="ROLE_USER", parts_count=1, message_metadata=metadata,
    ) as call:
        assert call.span is not None
    manual_span = exporter.get_finished_spans()[-1]

    decorator_attrs = dict(decorator_span.attributes or {})
    manual_attrs = dict(manual_span.attributes or {})
    # spec 豁免：gen_ai.usage.* / gen_ai.request.model 仅装饰器经 stash 写，
    # 手工 API 不参与（§3.1.1 "不适用"）。
    decorator_keys = set(decorator_attrs) - _SPEC_EXEMPT_USAGE_KEYS
    manual_keys = set(manual_attrs) - _SPEC_EXEMPT_USAGE_KEYS
    assert decorator_keys == manual_keys, (
        f"only-decorator={decorator_keys - manual_keys} "
        f"only-manual={manual_keys - decorator_keys}"
    )
    comparable = {k: v for k, v in decorator_attrs.items() if k not in _SPEC_EXEMPT_USAGE_KEYS}
    assert {k: v for k, v in manual_attrs.items() if k not in _SPEC_EXEMPT_USAGE_KEYS} == comparable


@pytest.mark.parametrize("error,expected", [
    (None, "OK"),
    (ValueError("boom"), "ERROR"),
    (asyncio.CancelledError(), "ERROR"),
])
def test_set_call_status(exporter, error, expected):
    from opentelemetry.trace import StatusCode
    span = _span()
    set_call_status(span, error)
    span.end()
    finished = exporter.get_finished_spans()[-1]
    assert finished.status.status_code == getattr(StatusCode, expected)
    if isinstance(error, asyncio.CancelledError):
        assert finished.status.description == "cancelled"


def test_set_call_status_generator_exit_leaves_unset(exporter):
    from opentelemetry.trace import StatusCode
    span = _span()
    set_call_status(span, GeneratorExit())
    span.end()
    assert exporter.get_finished_spans()[-1].status.status_code == StatusCode.UNSET


def test_record_dual_metrics(_meter):
    started = time.perf_counter() - 0.5
    record_client_call_metrics("SendMessage", started, A2ATObservabilityConfig())
    data = _meter.get_metrics_data()
    names = {m.name for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics}
    assert "gen_ai.client.operation.duration" in names
    assert "a2at.task.request.duration" in names


def test_record_metrics_respects_config_switch(_meter):
    record_client_call_metrics("SendMessage", time.perf_counter(), A2ATObservabilityConfig(metric_enabled=False))
    data = _meter.get_metrics_data()
    assert data is None or not any(
        m.name.endswith("duration") for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics)


def test_inject_traceparent_from_span(exporter):
    span = _span()
    headers: dict[str, str] = {}
    inject_traceparent_from_span(headers, span)
    assert "traceparent" in headers
    assert headers["traceparent"].split("-")[2] == f"{span.get_span_context().span_id:016x}"
