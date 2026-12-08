# Copyright (c) 2026 Huawei Technologies Co., Ltd.
# All Rights Reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""A2ATRequestHandlerDecorator tests: SERVER entry spans, per-event PARENT spans, push LINK, negotiation metrics, degradation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry import metrics as metrics_api
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

from a2a_t.observability import _otel_compat
from a2a_t.observability.attributes import (
    ATTR_A2A_CONTEXT_ID,
    ATTR_A2A_MESSAGE_ID,
    ATTR_A2A_OPERATION_NAME,
    ATTR_A2A_PARTS_NUMBER,
    ATTR_A2A_REQUEST,
    ATTR_A2A_RESPONSE,
    ATTR_A2A_ROLE,
    ATTR_A2A_TASK_ID,
    ATTR_A2A_TRANSPORT,
    ATTR_A2AT_NEGOTIATION_TYPE,
    ATTR_A2AT_TEMPLATE_URI,
    ATTR_EXTENSION_NAME,
    ATTR_GEN_AI_CONVERSATION_ID,
    ATTR_GEN_AI_OPERATION_NAME,
    ATTR_PUSH_NOTIFICATION_URL,
    ATTR_STREAMING_EVENT_KIND,
    ATTR_TASK_ID,
    ATTR_TASK_STATUS,
    ATTR_TASK_TYPE,
)
from a2a_t.observability.config import A2ATObservabilityConfig
from a2a_t.observability.current_span import current_span
from a2a_t.observability.negotiation_metrics import _METRIC_INSTRUMENTS as _NEGOTIATION_METRIC_INSTRUMENTS
from a2a_t.observability.negotiation_metrics import report_negotiation_rounds
from a2a_t.observability.server import handler_decorator
from a2a_t.observability.server.handler_decorator import (
    A2ATAgentExecutorDecorator,
    A2ATPushSenderDecorator,
    A2ATRequestHandlerDecorator,
)
from tests.observability.stubs import (
    FakeDescriptor,
    FakeEnumType,
    FakeEnumValue,
    FakeEventQueue,
    FakeFieldDescriptor,
    FakeMessage,
    FakeRequestContext,
    FakeRequestHandler,
    FakeServerCallContext,
    FakeStreamResponse,
    make_artifact_event,
    make_final_event,
    make_send_request,
    make_status_event,
)

_EXTENSION_BASE = "https://projects.tmforum.org/a2aproject/telecommunication/extensions/"
_TASK_T_URI = f"{_EXTENSION_BASE}Task-T"
_NEGOTIATION_T_URI = f"{_EXTENSION_BASE}Negotiation-T"


class FakeSimpleHandler:
    """RequestHandler-shaped stub: on_message_send / on_get_task + decorator-touchable attrs."""

    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, Any, Any]] = []
        self.agent_executor: Any = None
        self._push_sender: Any = None
        self.observed_trace_id: str | None = None

    async def on_message_send(self, params: Any, context: Any) -> Any:
        self.calls.append(("on_message_send", params, context))
        span = current_span()
        self.observed_trace_id = span.trace_id if span is not None else None
        if self.error is not None:
            raise self.error
        return self.result

    async def on_get_task(self, params: Any, context: Any) -> Any:
        self.calls.append(("on_get_task", params, context))
        if self.error is not None:
            raise self.error
        return self.result


class FakeExecutor:
    """AgentExecutor-shaped stub enqueuing events into the queue handed to it."""

    def __init__(self, events: list[Any] | None = None) -> None:
        self.events = events or []
        self.received_queues: list[Any] = []
        self.observed_trace_id: str | None = None

    async def execute(self, context: Any, event_queue: Any) -> None:
        self.received_queues.append(event_queue)
        span = current_span()
        self.observed_trace_id = span.trace_id if span is not None else None
        for event in self.events:
            await event_queue.enqueue_event(event)

    async def cancel(self, context: Any, event_queue: Any) -> None:
        self.received_queues.append(event_queue)


class FakeStreamingHandler:
    """Simulates DefaultRequestHandler: creates its own queue, executor enqueues into it."""

    def __init__(self, executor: Any, error: BaseException | None = None) -> None:
        self.agent_executor = executor
        self._push_sender: Any = None
        self.error = error
        self.calls = 0

    async def on_message_send_stream(self, params: Any, context: Any) -> Any:
        self.calls += 1
        queue = FakeEventQueue()
        request_context = SimpleNamespace(
            task_id=params.message.task_id,
            context_id=params.message.context_id,
            call_context=context,
        )
        await self.agent_executor.execute(request_context, queue)
        if self.error is not None:
            raise self.error
        for event in list(queue.events):
            yield event


class GatedStreamingHandler(FakeStreamingHandler):
    """FakeStreamingHandler whose executor dispatch waits on a gate (concurrency control)."""

    def __init__(self, executor: Any, gate: asyncio.Event) -> None:
        super().__init__(executor)
        self._gate = gate

    async def on_message_send_stream(self, params: Any, context: Any) -> Any:
        await self._gate.wait()
        async for event in super().on_message_send_stream(params, context):
            yield event


class FakeSyncQueueHandler:
    """DefaultRequestHandler-shaped sync handler: creates a queue and hands it to the executor."""

    def __init__(self, executor: Any, result: Any = None) -> None:
        self.agent_executor = executor
        self._push_sender: Any = None
        self.result = result

    async def on_message_send(self, params: Any, context: Any) -> Any:
        queue = FakeEventQueue()
        request_context = SimpleNamespace(
            task_id=params.message.task_id,
            context_id=params.message.context_id,
            call_context=context,
        )
        await self.agent_executor.execute(request_context, queue)
        return self.result


class FakePushSender:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    async def send_notification(self, task_id: str, event: Any) -> None:
        self.calls.append((task_id, event))


class FakePushInfo:
    def __init__(self, url: str) -> None:
        self.url = url


class FakeDispatchPushSender:
    """BasePushNotificationSender-shaped stub: fans out one dispatch per push_info."""

    def __init__(self, urls: list[str]) -> None:
        self.push_infos = [FakePushInfo(url) for url in urls]
        self.dispatched: list[tuple[str, str]] = []

    async def send_notification(self, task_id: str, event: Any) -> None:
        for push_info in self.push_infos:
            await self._dispatch_notification(event, push_info, task_id)

    async def _dispatch_notification(self, event: Any, push_info: Any, task_id: str) -> bool:
        self.dispatched.append((task_id, push_info.url))
        return True


@pytest.fixture()
def exporter() -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    trace.set_tracer_provider(TracerProvider())
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    return exporter


@pytest.fixture(autouse=True)
def _isolated_meter_provider() -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    metrics_api.set_meter_provider(MeterProvider(metric_readers=[reader]))
    handler_decorator._METRIC_INSTRUMENTS.clear()
    _NEGOTIATION_METRIC_INSTRUMENTS.clear()
    yield reader
    handler_decorator._TASK_SPAN_REGISTRY.clear()


@pytest.fixture()
def metric_reader(_isolated_meter_provider: InMemoryMetricReader) -> InMemoryMetricReader:
    return _isolated_meter_provider


def _make_traceparent() -> tuple[str, Any]:
    tracer = trace.get_tracer("test-parent")
    parent = tracer.start_span("parent")
    span_context = parent.get_span_context()
    return f"00-{span_context.trace_id:032x}-{span_context.span_id:016x}-01", span_context


def _metric_names(reader: InMemoryMetricReader) -> set[str]:
    data = reader.get_metrics_data()
    if data is None:
        return set()
    return {
        metric.name
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


def _histogram_point_attributes(reader: InMemoryMetricReader, name: str) -> list[dict[str, Any]]:
    data = reader.get_metrics_data()
    if data is None:
        return []
    points: list[dict[str, Any]] = []
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == name:
                    points.extend(dict(point.attributes) for point in metric.data.data_points)
    return points


def _negotiation_points(reader: InMemoryMetricReader) -> list[Any]:
    data = reader.get_metrics_data()
    if data is None:
        return []
    points: list[Any] = []
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name == "a2at.negotiation.total_rounds":
                    points.extend(metric.data.data_points)
    return points


async def test_on_message_send_server_entry_span(exporter: InMemorySpanExporter) -> None:
    traceparent, parent_span_context = _make_traceparent()
    params = make_send_request({_TASK_T_URI: "## 任务类型(Task Type)\n配置下发"}, task_id="T1", context_id="C1")
    inner = FakeSimpleHandler(result=FakeMessage(metadata={}, task_id="T1", context_id="C1"))
    decorator = A2ATRequestHandlerDecorator(inner)
    context = FakeServerCallContext(headers={"traceparent": traceparent})

    result = await decorator.on_message_send(params, context)

    assert result is inner.result
    assert inner.calls == [("on_message_send", params, context)]
    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == ["SendMessage"]
    span = spans[0]
    assert span.kind == SpanKind.SERVER
    assert span.context.trace_id == parent_span_context.trace_id
    assert span.parent is not None
    assert span.parent.span_id == parent_span_context.span_id
    attrs = span.attributes or {}
    assert attrs[ATTR_GEN_AI_OPERATION_NAME] == "SendMessage"
    assert attrs[ATTR_A2A_OPERATION_NAME] == "SendMessage"
    assert attrs[ATTR_GEN_AI_CONVERSATION_ID] == "C1"
    assert attrs[ATTR_A2A_CONTEXT_ID] == "C1"
    assert attrs[ATTR_TASK_ID] == "T1"
    assert attrs[ATTR_A2A_TASK_ID] == "T1"
    assert attrs[ATTR_EXTENSION_NAME] == "Task-T"
    assert attrs[ATTR_TASK_TYPE] == "配置下发"
    assert attrs[ATTR_A2A_PARTS_NUMBER] == 0
    assert span.status.status_code == StatusCode.OK


async def test_current_span_is_server_entry_inside_handler(exporter: InMemorySpanExporter) -> None:
    traceparent, parent_span_context = _make_traceparent()
    inner = FakeSimpleHandler(result=FakeMessage(metadata={}, task_id="T1", context_id="C1"))
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(
        make_send_request({}, task_id="T1", context_id="C1"),
        FakeServerCallContext(headers={"traceparent": traceparent}),
    )

    assert inner.observed_trace_id == format(parent_span_context.trace_id, "032x")


async def test_stream_entry_and_per_event_link_spans(exporter: InMemorySpanExporter) -> None:
    events = [
        make_status_event("T9", "TASK_STATE_WORKING"),
        FakeStreamResponse("artifact_update", make_artifact_event("T9")),
        make_final_event("T9"),
    ]
    executor = FakeExecutor(events=events)
    inner = FakeStreamingHandler(executor)
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({}, task_id="T9", context_id="C9")

    collected = [event async for event in decorator.on_message_send_stream(params, FakeServerCallContext())]

    assert collected == events
    assert len(executor.received_queues) == 1
    assert not isinstance(executor.received_queues[0], FakeEventQueue)
    spans = exporter.get_finished_spans()
    entry = next(span for span in spans if span.name == "SendStreamingMessage")
    assert entry.kind == SpanKind.SERVER
    event_spans = [span for span in spans if span.name == "SendStreamingMessage-event"]
    assert len(event_spans) == 3
    for span in event_spans:
        assert span.kind == SpanKind.SERVER
        # D7: -event 与入口同 trace 但无父子（LINK 关联）——长程异步任务中
        # 入口 span 必须能独立关闭上报，不被事件 span 生命周期绑定
        assert span.context.trace_id == entry.context.trace_id
        assert span.parent is None or span.parent.span_id != entry.context.span_id
        links = span.links or ()
        assert any(link.context.span_id == entry.context.span_id for link in links)
        attrs = span.attributes or {}
        assert attrs[ATTR_GEN_AI_OPERATION_NAME] == "SendStreamingMessage"
        assert attrs[ATTR_GEN_AI_CONVERSATION_ID] == "C9"
    assert [(span.attributes or {})[ATTR_STREAMING_EVENT_KIND] for span in event_spans] == [
        "status",
        "artifact",
        "completed",
    ]
    status_attrs = event_spans[0].attributes or {}
    assert status_attrs[ATTR_TASK_ID] == "T9"
    assert status_attrs[ATTR_TASK_STATUS] == "working"


async def test_push_sender_span_links_to_entry(exporter: InMemorySpanExporter) -> None:
    executor = FakeExecutor(events=[make_status_event("T9", "TASK_STATE_WORKING")])
    inner = FakeStreamingHandler(executor)
    inner._push_sender = FakePushSender()
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({}, task_id="T9", context_id="C9")

    async for _ in decorator.on_message_send_stream(params, FakeServerCallContext()):
        pass
    await inner._push_sender.send_notification("T9", make_status_event("T9", "TASK_STATE_WORKING"))

    spans = exporter.get_finished_spans()
    entry = next(span for span in spans if span.name == "SendStreamingMessage")
    push = next(span for span in spans if span.name == "SendMessage-pushNotification")
    assert push.kind == SpanKind.CLIENT
    links = push.links or ()
    assert any(link.context.span_id == entry.context.span_id for link in links)
    attrs = push.attributes or {}
    assert attrs[ATTR_TASK_ID] == "T9"
    assert attrs[ATTR_STREAMING_EVENT_KIND] == "status"


async def test_executor_decorator_delegates_cancel_and_attrs() -> None:
    executor = FakeExecutor()
    executor.custom_field = "business-value"
    decorator = A2ATAgentExecutorDecorator(executor)

    assert decorator.custom_field == "business-value"
    await decorator.cancel(SimpleNamespace(task_id="T1"), FakeEventQueue())
    assert len(executor.received_queues) == 1


async def test_push_sender_decorator_wraps_send_notification() -> None:
    sender = FakePushSender()
    decorator = A2ATPushSenderDecorator(sender)

    await decorator.send_notification("T1", make_status_event("T1", "TASK_STATE_WORKING"))

    assert sender.calls == [("T1", sender.calls[0][1])]


async def test_get_task_creates_named_server_span(exporter: InMemorySpanExporter) -> None:
    inner = FakeSimpleHandler(result=SimpleNamespace(id="T8"))
    decorator = A2ATRequestHandlerDecorator(inner)

    result = await decorator.on_get_task(SimpleNamespace(id="T8"), FakeServerCallContext())

    assert result is inner.result
    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == ["GetTask"]
    assert spans[0].kind == SpanKind.SERVER
    assert (spans[0].attributes or {})[ATTR_GEN_AI_OPERATION_NAME] == "GetTask"


async def test_getattr_delegates_to_inner() -> None:
    inner = FakeSimpleHandler()
    inner.custom_field = "business-value"
    decorator = A2ATRequestHandlerDecorator(inner)

    assert decorator.custom_field == "business-value"


async def test_report_negotiation_rounds_records_histogram(metric_reader: InMemoryMetricReader) -> None:
    report_negotiation_rounds("N1", "accept", 3)

    points = _negotiation_points(metric_reader)
    assert len(points) == 1
    point = points[0]
    assert point.count == 1
    assert point.sum == 3
    attrs = dict(point.attributes)
    assert attrs["gen_ai.agent.a2at.negotiation.id"] == "N1"
    assert attrs["outcome"] == "accept"
    assert attrs[ATTR_EXTENSION_NAME] == "Negotiation-T"


async def test_negotiation_metric_disabled_records_nothing(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_otel_compat, "_METRIC_ENABLED", False)

    report_negotiation_rounds("N1", "accept", 3)

    assert _metric_names(metric_reader) == set()


async def test_trace_disabled_no_spans_but_metrics_and_logs(
    exporter: InMemorySpanExporter,
    metric_reader: InMemoryMetricReader,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§8.1: A2AT_TRACE_ENABLED=false → zero spans; metrics + logs still recorded."""
    monkeypatch.setattr(_otel_compat, "_TRACE_ENABLED", False)
    inner = FakeSimpleHandler(result=FakeMessage(metadata={}, task_id="T5", context_id="C5"))
    decorator = A2ATRequestHandlerDecorator(inner)
    assert (
        await decorator.on_message_send(make_send_request({}, task_id="T5", context_id="C5"), FakeServerCallContext())
        is inner.result
    )

    events = [make_status_event("T5", "TASK_STATE_WORKING"), make_final_event("T5")]
    executor = FakeExecutor(events=events)
    streaming_inner = FakeStreamingHandler(executor)
    streaming_decorator = A2ATRequestHandlerDecorator(streaming_inner)
    with caplog.at_level(logging.DEBUG, logger="a2at.observability"):
        collected = [
            event
            async for event in streaming_decorator.on_message_send_stream(
                make_send_request({}, task_id="T5", context_id="C5"), FakeServerCallContext()
            )
        ]

    assert collected == events
    assert not exporter.get_finished_spans()
    names = _metric_names(metric_reader)
    assert "a2at.task.request.duration" in names
    points = _histogram_point_attributes(metric_reader, "a2at.task.request.duration")
    assert points
    assert all(p.get("a2at.span.side") == "server" for p in points)
    assert any("task.status_changed" in record.getMessage() for record in caplog.records)


async def test_sync_negotiation_log_fires_when_trace_off(
    exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    """§8.1/§4.2：sync 路径 trace-off 时协商日志仍发（span 缺席不吞日志）。"""
    config = A2ATObservabilityConfig(trace_enabled=False)
    result = FakeMessage(
        {
            _NEGOTIATION_T_URI: "final accept",
            "negotiationContext": {"id": "N9", "round": 3, "maxRounds": 5, "performative": "ACCEPT"},
        },
        task_id="T25",
        context_id="C25",
    )
    inner = FakeSyncQueueHandler(FakeExecutor(events=[result]), result=result)
    decorator = A2ATRequestHandlerDecorator(inner, config=config)

    with caplog.at_level(logging.DEBUG, logger="a2at.observability"):
        await decorator.on_message_send(
            make_send_request({}, task_id="T25", context_id="C25"), FakeServerCallContext()
        )

    assert not exporter.get_finished_spans()
    assert any("negotiation.message" in record.getMessage() for record in caplog.records)


async def test_config_enabled_false_full_pass_through(
    exporter: InMemorySpanExporter, metric_reader: InMemoryMetricReader
) -> None:
    config = A2ATObservabilityConfig(enabled=False)
    inner = FakeSimpleHandler(result=FakeMessage(metadata={}, task_id="T6", context_id="C6"))
    decorator = A2ATRequestHandlerDecorator(inner, config=config)

    result = await decorator.on_message_send(
        make_send_request({}, task_id="T6", context_id="C6"), FakeServerCallContext()
    )

    assert result is inner.result
    assert not exporter.get_finished_spans()
    assert _metric_names(metric_reader) == set()


async def test_decorator_failure_never_breaks_business_flow(
    exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ExplodingTracer:
        def start_span(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("otel exploded")

    monkeypatch.setattr(_otel_compat, "get_tracer", lambda *args, **kwargs: ExplodingTracer())
    inner = FakeSimpleHandler(result=FakeMessage(metadata={}, task_id="T10", context_id="C10"))
    decorator = A2ATRequestHandlerDecorator(inner)

    result = await decorator.on_message_send(
        make_send_request({}, task_id="T10", context_id="C10"), FakeServerCallContext()
    )

    assert result is inner.result
    assert not exporter.get_finished_spans()


async def test_stream_error_sets_error_status_and_propagates(exporter: InMemorySpanExporter) -> None:
    executor = FakeExecutor(events=[make_status_event("T4", "TASK_STATE_WORKING")])
    inner = FakeStreamingHandler(executor, error=RuntimeError("stream boom"))
    decorator = A2ATRequestHandlerDecorator(inner)

    with pytest.raises(RuntimeError, match="stream boom"):
        async for _ in decorator.on_message_send_stream(
            make_send_request({}, task_id="T4", context_id="C4"), FakeServerCallContext()
        ):
            pass

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert spans["SendStreamingMessage"].status.status_code == StatusCode.ERROR


async def test_sync_send_message_no_phantom_event_spans(
    exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    """Sync on_message_send also routes a queue through the executor (DefaultRequestHandler):
    the wrapped queue must NOT emit SendStreamingMessage-event spans for the sync operation."""
    events = [make_status_event("T1", "TASK_STATE_WORKING"), make_final_event("T1")]
    executor = FakeExecutor(events=events)
    inner = FakeSyncQueueHandler(executor, result=FakeMessage(metadata={}, task_id="T1", context_id="C1"))
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({}, task_id="T1", context_id="C1")

    with caplog.at_level(logging.INFO, logger="a2at.observability"):
        result = await decorator.on_message_send(params, FakeServerCallContext())

    assert result is inner.result
    assert [span.name for span in exporter.get_finished_spans()] == ["SendMessage"]
    assert not isinstance(executor.received_queues[0], FakeEventQueue)
    assert any("task.status_changed" in record.getMessage() for record in caplog.records)


async def test_two_concurrent_same_context_id_requests_no_stale_parent(exporter: InMemorySpanExporter) -> None:
    """Concurrent requests sharing a context_id (no client task_id): the context_id registry
    key is overwritten by the newer request; a late executor dispatch must not adopt the
    stale record whose entry span has already ended."""
    shared = "C-shared"
    gate_a = asyncio.Event()
    events_a = [make_status_event("T-a", "TASK_STATE_WORKING"), make_final_event("T-a")]
    events_b = [make_status_event("T-b", "TASK_STATE_WORKING"), make_final_event("T-b")]

    decorator_a = A2ATRequestHandlerDecorator(GatedStreamingHandler(FakeExecutor(events=events_a), gate_a))
    decorator_b = A2ATRequestHandlerDecorator(FakeStreamingHandler(FakeExecutor(events=events_b)))
    params_a = make_send_request({}, task_id="", context_id=shared)
    params_b = make_send_request({}, task_id="", context_id=shared)

    async def collect(decorator: A2ATRequestHandlerDecorator, params: Any) -> list[Any]:
        return [event async for event in decorator.on_message_send_stream(params, FakeServerCallContext())]

    task_a = asyncio.create_task(collect(decorator_a, params_a))
    await asyncio.sleep(0)  # A registers its entry record, then blocks on the gate
    task_b = asyncio.create_task(collect(decorator_b, params_b))
    await asyncio.sleep(0)  # B registers (overwrites the shared key) and completes

    finished = exporter.get_finished_spans()
    assert [span.name for span in finished if span.name == "SendStreamingMessage"] == ["SendStreamingMessage"]
    assert all(
        (span.attributes or {}).get(ATTR_TASK_ID) == "T-b"
        for span in finished
        if span.name == "SendStreamingMessage-event"
    )

    gate_a.set()
    collected_a, collected_b = await asyncio.gather(task_a, task_b)

    assert collected_a == events_a
    assert collected_b == events_b
    spans = exporter.get_finished_spans()
    entries = [span for span in spans if span.name == "SendStreamingMessage"]
    assert len(entries) == 2
    event_spans = [span for span in spans if span.name == "SendStreamingMessage-event"]
    assert all((span.attributes or {}).get(ATTR_TASK_ID) == "T-b" for span in event_spans)
    entry_b = next(span for span in entries if (span.attributes or {}).get(ATTR_A2A_CONTEXT_ID) == shared)
    for span in event_spans:
        # D7: LINK 关联（无父子）——links 指向 B 的 entry（registry 未采纳 stale 的 A 记录）
        assert span.links and any(link.context.span_id == entry_b.context.span_id for link in span.links)
        assert span.parent is None or span.parent.span_id != entry_b.context.span_id


async def test_push_dispatch_span_per_fanout_carries_push_info_url(exporter: InMemorySpanExporter) -> None:
    """BasePushNotificationSender shape: one CLIENT span per fanout push_info with
    ``push.notification.url`` taken from push_info (not the dead event .url)."""
    executor = FakeExecutor(events=[make_status_event("T9", "TASK_STATE_WORKING")])
    inner = FakeStreamingHandler(executor)
    sender = FakeDispatchPushSender(["https://hook-two", "https://hook-one"])
    inner._push_sender = sender
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({}, task_id="T9", context_id="C9")

    async for _ in decorator.on_message_send_stream(params, FakeServerCallContext()):
        pass
    await inner._push_sender.send_notification("T9", make_status_event("T9", "TASK_STATE_WORKING"))

    spans = exporter.get_finished_spans()
    entry = next(span for span in spans if span.name == "SendStreamingMessage")
    push_spans = [span for span in spans if span.name == "SendMessage-pushNotification"]
    assert len(push_spans) == 2
    urls = sorted((span.attributes or {}).get(ATTR_PUSH_NOTIFICATION_URL) for span in push_spans)
    assert urls == ["https://hook-one", "https://hook-two"]
    for span in push_spans:
        assert span.kind == SpanKind.CLIENT
        assert (span.attributes or {})[ATTR_TASK_ID] == "T9"
        links = span.links or ()
        assert any(link.context.span_id == entry.context.span_id for link in links)
    assert sender.dispatched == [("T9", "https://hook-two"), ("T9", "https://hook-one")]


async def test_push_sender_without_dispatch_notification_still_wraps_abc_surface(
    exporter: InMemorySpanExporter,
) -> None:
    """Senders without ``_dispatch_notification`` keep the ABC-surface wrap (span + LINK)."""
    executor = FakeExecutor(events=[make_status_event("T9", "TASK_STATE_WORKING")])
    inner = FakeStreamingHandler(executor)
    inner._push_sender = FakePushSender()
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({}, task_id="T9", context_id="C9")

    async for _ in decorator.on_message_send_stream(params, FakeServerCallContext()):
        pass
    await inner._push_sender.send_notification("T9", make_status_event("T9", "TASK_STATE_WORKING"))

    spans = exporter.get_finished_spans()
    entry = next(span for span in spans if span.name == "SendStreamingMessage")
    push = next(span for span in spans if span.name == "SendMessage-pushNotification")
    assert push.kind == SpanKind.CLIENT
    assert any(link.context.span_id == entry.context.span_id for link in push.links or ())
    assert ATTR_PUSH_NOTIFICATION_URL not in (push.attributes or {})


async def test_wrap_collaborators_idempotent_and_dispatch_not_double_wrapped() -> None:
    inner = FakeStreamingHandler(FakeExecutor())
    A2ATRequestHandlerDecorator(inner)
    assert isinstance(inner.agent_executor, A2ATAgentExecutorDecorator)
    wrapped_executor = inner.agent_executor

    A2ATRequestHandlerDecorator(inner)
    assert inner.agent_executor is wrapped_executor

    inner._push_sender = FakeDispatchPushSender(["https://hook"])
    A2ATRequestHandlerDecorator(inner)
    assert not isinstance(inner._push_sender, A2ATPushSenderDecorator)
    wrapped_dispatch = inner._push_sender._dispatch_notification
    assert getattr(wrapped_dispatch, "_a2at_wrapped", False) is True

    A2ATRequestHandlerDecorator(inner)
    assert inner._push_sender._dispatch_notification is wrapped_dispatch


async def test_metric_disabled_records_no_metrics_but_spans(
    exporter: InMemorySpanExporter,
    metric_reader: InMemoryMetricReader,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§8.1: A2AT_METRIC_ENABLED=false → no metric samples; spans keep working."""
    monkeypatch.setattr(_otel_compat, "_METRIC_ENABLED", False)
    inner = FakeSimpleHandler(result=FakeMessage(metadata={}, task_id="T20", context_id="C20"))
    decorator = A2ATRequestHandlerDecorator(inner)

    result = await decorator.on_message_send(
        make_send_request({}, task_id="T20", context_id="C20"), FakeServerCallContext()
    )

    assert result is inner.result
    assert [span.name for span in exporter.get_finished_spans()] == ["SendMessage"]
    assert _metric_names(metric_reader) == set()


async def test_log_disabled_no_auto_logs_but_spans_and_metrics(
    exporter: InMemorySpanExporter,
    metric_reader: InMemoryMetricReader,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§8.1: A2AT_LOG_ENABLED=false → no auto logs; spans + metrics keep working."""
    monkeypatch.setattr(_otel_compat, "_LOG_ENABLED", False)
    events = [make_status_event("T21", "TASK_STATE_WORKING"), make_final_event("T21")]
    inner = FakeSyncQueueHandler(
        FakeExecutor(events=events), result=FakeMessage(metadata={}, task_id="T21", context_id="C21")
    )
    decorator = A2ATRequestHandlerDecorator(inner)

    with caplog.at_level(logging.DEBUG, logger="a2at.observability"):
        result = await decorator.on_message_send(
            make_send_request({}, task_id="T21", context_id="C21"), FakeServerCallContext()
        )

    assert result is inner.result
    assert [span.name for span in exporter.get_finished_spans()] == ["SendMessage"]
    assert "a2at.task.request.duration" in _metric_names(metric_reader)
    assert not [
        record
        for record in caplog.records
        if "task.status_changed" in record.getMessage() or "task.artifact" in record.getMessage()
    ]


async def test_traceparent_extracted_from_request_context_fallback(exporter: InMemorySpanExporter) -> None:
    """RequestContext-shaped context: traceparent read from ``call_context.state["headers"]``."""
    traceparent, parent_span_context = _make_traceparent()
    message = FakeMessage(metadata={}, task_id="T22", context_id="C22")
    inner = FakeSimpleHandler(result=message)
    decorator = A2ATRequestHandlerDecorator(inner)
    context = FakeRequestContext(message, headers={"traceparent": traceparent})

    result = await decorator.on_message_send(make_send_request({}, task_id="T22", context_id="C22"), context)

    assert result is inner.result
    span = exporter.get_finished_spans()[0]
    assert span.parent is not None
    assert span.parent.span_id == parent_span_context.span_id
    assert span.context.trace_id == parent_span_context.trace_id


async def test_payload_attributes_via_env_switch(
    exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A2AT_EXTRACT_REQUEST/RESPONSE env switches → payload attrs on the SERVER entry span."""
    monkeypatch.setenv("A2AT_EXTRACT_REQUEST", "true")
    monkeypatch.setenv("A2AT_EXTRACT_RESPONSE", "true")
    inner = FakeSimpleHandler(result=FakeMessage(metadata={}, task_id="T23", context_id="C23"))
    decorator = A2ATRequestHandlerDecorator(inner)

    result = await decorator.on_message_send(
        make_send_request({}, task_id="T23", context_id="C23"), FakeServerCallContext()
    )

    assert result is inner.result
    attrs = exporter.get_finished_spans()[-1].attributes or {}
    assert ATTR_A2A_REQUEST in attrs
    assert ATTR_A2A_RESPONSE in attrs


@pytest.mark.parametrize(
    ("method", "span_name"),
    [
        ("on_list_tasks", "ListTasks"),
        ("on_cancel_task", "CancelTask"),
        ("on_create_task_push_notification_config", "CreateTaskPushNotificationConfig"),
        ("on_get_task_push_notification_config", "GetTaskPushNotificationConfig"),
        ("on_list_task_push_notification_configs", "ListTaskPushNotificationConfigs"),
        ("on_delete_task_push_notification_config", "DeleteTaskPushNotificationConfig"),
        ("on_get_extended_agent_card", "GetExtendedAgentCard"),
    ],
)
async def test_simple_methods_create_named_server_spans(
    exporter: InMemorySpanExporter, method: str, span_name: str
) -> None:
    inner = FakeRequestHandler(result=SimpleNamespace(id="T24"))
    decorator = A2ATRequestHandlerDecorator(inner)

    result = await getattr(decorator, method)(SimpleNamespace(id="T24"), FakeServerCallContext())

    assert result is inner.result
    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == [span_name]
    assert spans[0].kind == SpanKind.SERVER
    assert (spans[0].attributes or {})[ATTR_GEN_AI_OPERATION_NAME] == span_name


async def test_subscribe_to_task_stream_entry_span(exporter: InMemorySpanExporter) -> None:
    """on_subscribe_to_task: re-attach stream → single SERVER entry span, no per-event spans."""
    inner = FakeRequestHandler(events=[make_status_event("T25", "TASK_STATE_WORKING"), make_final_event("T25")])
    decorator = A2ATRequestHandlerDecorator(inner)
    params = SimpleNamespace(task_id="T25")

    collected = [event async for event in decorator.on_subscribe_to_task(params, FakeServerCallContext())]

    assert collected == inner.events
    spans = exporter.get_finished_spans()
    assert [span.name for span in spans] == ["SubscribeToTask"]
    assert spans[0].kind == SpanKind.SERVER
    assert spans[0].status.status_code == StatusCode.OK


class _FakeV2Registry:
    """Accepts the ActiveTaskRegistry constructor kwargs, records them."""

    def __init__(self, **kwargs: Any) -> None:
        self.created_with = kwargs


class _StrictRegistry:
    """Constructor signature incompatible with the rebuilt registry (degradation path)."""

    def __init__(self) -> None: ...


async def test_v2_handler_registry_rebuilt_with_decorated_collaborators(
    exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    """D9：V2 handler（``_active_task_registry`` 存在）→ 装饰器用装饰版 executor/push_sender
    重建 registry（构造期裸引用被替换），并打 INFO 适配日志。"""
    import logging

    inner = FakeSimpleHandler(result=FakeMessage(metadata={}, task_id="T26", context_id="C26"))
    inner.agent_executor = FakeExecutor(events=[])
    inner._push_sender = FakeDispatchPushSender(["https://hook.example"])
    inner._active_task_registry = _FakeV2Registry()

    with caplog.at_level(logging.INFO, logger="a2at.observability"):
        A2ATRequestHandlerDecorator(inner)

    assert isinstance(inner.agent_executor, A2ATAgentExecutorDecorator)
    assert isinstance(inner._push_sender, A2ATPushSenderDecorator)
    registry = inner._active_task_registry
    assert isinstance(registry, _FakeV2Registry)
    assert registry.created_with["agent_executor"] is inner.agent_executor
    assert registry.created_with["push_sender"] is inner._push_sender
    assert any("V2" in record.getMessage() and "rebuilt" in record.getMessage() for record in caplog.records)


async def test_v2_registry_rebuild_failure_degrades_gracefully(
    exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    """registry 签名不兼容（版本变化）→ WARNING 降级：入口 span 仍工作（spec §8.2）。"""
    import logging

    inner = FakeStreamingHandler(FakeExecutor(events=[]))
    inner._push_sender = FakeDispatchPushSender(["https://hook.example"])
    inner._active_task_registry = _StrictRegistry()

    with caplog.at_level(logging.WARNING, logger="a2at.observability"):
        A2ATRequestHandlerDecorator(inner)

    assert any("V2 registry rebuild failed" in record.getMessage() for record in caplog.records), (
        "expected the rebuild-failure WARNING"
    )

    # D9 test-plan item 5: 入口 span 仍工作——一次流式请求仍产生 SERVER 入口 span
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({}, task_id="T26c", context_id="C26c")
    _ = [event async for event in decorator.on_message_send_stream(params, FakeServerCallContext())]
    entry = [s for s in exporter.get_finished_spans() if s.name == "SendStreamingMessage"]
    assert len(entry) == 1 and entry[0].kind is SpanKind.SERVER


async def test_stream_negotiation_message_creates_server_negotiation_span(
    exporter: InMemorySpanExporter,
) -> None:
    metadata = {
        _NEGOTIATION_T_URI: "counter-offer",
        "negotiationContext": {"id": "N2", "round": 3, "maxRounds": 5, "performative": "ACCEPT"},
    }
    message = FakeMessage(metadata, task_id="T11", context_id="C11")
    inner = FakeStreamingHandler(FakeExecutor(events=[message]))
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({}, task_id="T11", context_id="C11")

    collected = [event async for event in decorator.on_message_send_stream(params, FakeServerCallContext())]

    assert collected == [message]
    spans = exporter.get_finished_spans()
    assert sorted(span.name for span in spans) == ["SendStreamingMessage", "SendStreamingMessage-negotiation"]
    entry = next(span for span in spans if span.name == "SendStreamingMessage")
    negotiation = next(span for span in spans if span.name.endswith("-negotiation"))
    assert negotiation.kind == SpanKind.SERVER
    assert negotiation.parent is not None
    assert negotiation.parent.span_id == entry.context.span_id
    attrs = negotiation.attributes or {}
    assert attrs[ATTR_EXTENSION_NAME] == "Negotiation-T"
    assert attrs[ATTR_GEN_AI_OPERATION_NAME] == "SendStreamingMessage"
    assert attrs[ATTR_GEN_AI_CONVERSATION_ID] == "C11"
    assert attrs[ATTR_TASK_ID] == "T11"
    assert attrs["gen_ai.agent.a2at.negotiation.id"] == "N2"
    assert attrs["gen_ai.agent.a2at.negotiation.round"] == 3
    assert attrs["gen_ai.agent.a2at.negotiation.performative"] == "ACCEPT"


async def test_stream_negotiation_message_replaces_event_span(
    exporter: InMemorySpanExporter,
) -> None:
    """D1 replace semantics: no SendStreamingMessage-event span for a negotiation Message."""
    message = FakeMessage({_NEGOTIATION_T_URI: "offer"}, task_id="T12", context_id="C12")
    inner = FakeStreamingHandler(FakeExecutor(events=[message]))
    decorator = A2ATRequestHandlerDecorator(inner)

    _ = [event async for event in decorator.on_message_send_stream(
        make_send_request({}, task_id="T12", context_id="C12"), FakeServerCallContext()
    )]

    assert not [span for span in exporter.get_finished_spans() if span.name == "SendStreamingMessage-event"]


async def test_stream_negotiation_log_fires_when_trace_off(
    exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    """§8.1: trace off → no span, negotiation.message log still fires."""
    config = A2ATObservabilityConfig(trace_enabled=False)
    message = FakeMessage(
        {_NEGOTIATION_T_URI: "offer", "negotiationContext": {"id": "N3", "round": 1, "performative": "PROPOSE"}},
        task_id="T13",
        context_id="C13",
    )
    inner = FakeStreamingHandler(FakeExecutor(events=[message]))
    decorator = A2ATRequestHandlerDecorator(inner, config=config)

    with caplog.at_level(logging.DEBUG, logger="a2at.observability"):
        _ = [event async for event in decorator.on_message_send_stream(
            make_send_request({}, task_id="T13", context_id="C13"), FakeServerCallContext()
        )]

    assert not exporter.get_finished_spans()
    assert any("negotiation.message" in record.getMessage() for record in caplog.records)


async def test_stream_plain_message_still_gets_event_span(
    exporter: InMemorySpanExporter,
) -> None:
    """非协商 message 仍走 -event span（D1 只替换协商 Message），kind=SERVER。"""
    message = FakeMessage({_TASK_T_URI: "regular reply"}, task_id="T17", context_id="C17")
    inner = FakeStreamingHandler(FakeExecutor(events=[message]))
    decorator = A2ATRequestHandlerDecorator(inner)

    _ = [event async for event in decorator.on_message_send_stream(
        make_send_request({}, task_id="T17", context_id="C17"), FakeServerCallContext()
    )]

    spans = exporter.get_finished_spans()
    event_spans = [span for span in spans if span.name == "SendStreamingMessage-event"]
    assert len(event_spans) == 1
    assert event_spans[0].kind == SpanKind.SERVER
    assert (event_spans[0].attributes or {})[ATTR_STREAMING_EVENT_KIND] == "message"


async def test_sync_negotiation_message_creates_send_message_negotiation_span(
    exporter: InMemorySpanExporter,
) -> None:
    metadata = {
        _NEGOTIATION_T_URI: "final accept",
        "negotiationContext": {"id": "N4", "round": 4, "maxRounds": 5, "performative": "ACCEPT"},
    }
    result = FakeMessage(metadata, task_id="T14", context_id="C14")
    inner = FakeSyncQueueHandler(FakeExecutor(events=[result]), result=result)
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({_NEGOTIATION_T_URI: "propose"}, task_id="T14", context_id="C14")

    returned = await decorator.on_message_send(params, FakeServerCallContext())

    assert returned is result
    spans = exporter.get_finished_spans()
    assert sorted(span.name for span in spans) == ["SendMessage", "SendMessage-negotiation"]
    entry = next(span for span in spans if span.name == "SendMessage")
    negotiation = next(span for span in spans if span.name.endswith("-negotiation"))
    assert negotiation.kind == SpanKind.SERVER
    assert negotiation.parent is not None
    assert negotiation.parent.span_id == entry.context.span_id
    attrs = negotiation.attributes or {}
    assert attrs[ATTR_EXTENSION_NAME] == "Negotiation-T"
    assert attrs["gen_ai.agent.a2at.negotiation.performative"] == "ACCEPT"


async def test_sync_negotiation_result_skips_entry_response_attrs(
    exporter: InMemorySpanExporter,
) -> None:
    """Early-return mirror: negotiation attrs live on the negotiation span, not the entry span.

    注：入口 span 的 ATTR_TASK_ID 来自 request 侧提取，不受 early-return 影响，故只断言
    response 侧的 extension 不再写入。
    """
    metadata = {_NEGOTIATION_T_URI: "final accept"}
    result = FakeMessage(metadata, task_id="T15", context_id="C15")
    inner = FakeSyncQueueHandler(FakeExecutor(events=[result]), result=result)
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(
        make_send_request({}, task_id="T15", context_id="C15"), FakeServerCallContext()
    )

    entry = next(span for span in exporter.get_finished_spans() if span.name == "SendMessage")
    attrs = entry.attributes or {}
    assert ATTR_EXTENSION_NAME not in attrs


async def test_stream_negotiation_final_event_no_double_span(
    exporter: InMemorySpanExporter,
) -> None:
    """Streaming final == negotiation Message: EventQueue already emitted; _capture_response must not re-emit."""
    message = FakeMessage({_NEGOTIATION_T_URI: "offer"}, task_id="T16", context_id="C16")
    inner = FakeStreamingHandler(FakeExecutor(events=[message]))
    decorator = A2ATRequestHandlerDecorator(inner)

    _ = [event async for event in decorator.on_message_send_stream(
        make_send_request({}, task_id="T16", context_id="C16"), FakeServerCallContext()
    )]

    spans = exporter.get_finished_spans()
    assert len([span for span in spans if span.name.endswith("-negotiation")]) == 1


class AbortTrackingStreamingHandler:
    """FakeStreamingHandler-shaped stub whose stream generator tracks deterministic closure."""

    def __init__(self, executor: Any) -> None:
        self.agent_executor = executor
        self._push_sender: Any = None
        self.closed = False

    async def on_message_send_stream(self, params: Any, context: Any) -> Any:
        try:
            queue = FakeEventQueue()
            request_context = SimpleNamespace(
                task_id=params.message.task_id,
                context_id=params.message.context_id,
                call_context=context,
            )
            await self.agent_executor.execute(request_context, queue)
            for event in list(queue.events):
                yield event
        finally:
            self.closed = True


async def test_consumer_abort_closes_inner_stream_and_ends_entry_span(
    exporter: InMemorySpanExporter,
) -> None:
    """消费者中途放弃流（break + aclose）时：内层 handler 流必须被确定性关闭（aclosing）、
    entry span 必须确定性结束——都不能等 asyncgen GC 兜底（client 侧对称行为，SSE 断连
    场景下长寿命 server 进程不得悬挂 span）。consumer abort 不是成功路径：状态保持 UNSET。"""
    events = [make_status_event("T30", "TASK_STATE_WORKING"), make_final_event("T30")]
    inner = AbortTrackingStreamingHandler(FakeExecutor(events=events))
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({}, task_id="T30", context_id="C30")

    gen = decorator.on_message_send_stream(params, FakeServerCallContext())
    received = 0
    async for _event in gen:
        received += 1
        if received == 1:
            break
    assert received == 1
    assert not inner.closed  # 消费者 break 本身不会立即关闭内层流
    await gen.aclose()
    assert inner.closed  # aclose 后内层流被确定性关闭（aclosing）
    # entry span 已确定性结束（不等 GC），且 consumer abort 不记为 OK（M1）
    entries = [span for span in exporter.get_finished_spans() if span.name == "SendStreamingMessage"]
    assert len(entries) == 1
    assert entries[0].status.status_code == StatusCode.UNSET


async def test_cancelled_send_message_marks_span_error(exporter: InMemorySpanExporter) -> None:
    """M1: asyncio.CancelledError 是 BaseException（不继承 Exception）——被取消的请求
    不得记为 OK。entry span 必须标 ERROR + "cancelled"，异常照常向上传播。"""
    inner = FakeSimpleHandler(error=asyncio.CancelledError())
    decorator = A2ATRequestHandlerDecorator(inner)

    with pytest.raises(asyncio.CancelledError):
        await decorator.on_message_send(
            make_send_request({}, task_id="T32", context_id="C32"), FakeServerCallContext()
        )

    entry = next(span for span in exporter.get_finished_spans() if span.name == "SendMessage")
    assert entry.status.status_code == StatusCode.ERROR
    assert entry.status.description == "cancelled"


async def test_sync_business_error_marks_span_error(exporter: InMemorySpanExporter) -> None:
    """M1 回归防护：普通业务异常（Exception）路径不受 BaseException 捕获改动影响——
    record_exception + ERROR + 描述含异常信息，异常向上传播。"""
    inner = FakeSimpleHandler(error=ValueError("boom"))
    decorator = A2ATRequestHandlerDecorator(inner)

    with pytest.raises(ValueError, match="boom"):
        await decorator.on_message_send(
            make_send_request({}, task_id="T33", context_id="C33"), FakeServerCallContext()
        )

    entry = next(span for span in exporter.get_finished_spans() if span.name == "SendMessage")
    assert entry.status.status_code == StatusCode.ERROR
    assert "boom" in (entry.status.description or "")
    assert any(event.name == "exception" for event in entry.events)


async def test_stream_activation_restores_ambient_when_detach_fails(
    exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B3: 流式 span 激活跨 yield 挂起，消费者从不同执行上下文恢复时 OTel ``detach``
    静默失败（"Token was created in a different Context" 被 opentelemetry.context.detach
    内部吞掉，仅日志）——entry span 泄漏为 ambient current，后续无关工作串进被中止请求
    的 trace。激活侧必须 snapshot ambient + detach 失败后 force-restore（client 侧
    ``_use_entry_span_current`` 对称）。"""
    import opentelemetry.context as otel_context

    def silently_failing_detach(token: Any) -> None:
        return None  # 模拟真实形态：detach 内部吞掉跨 Context token 错误

    monkeypatch.setattr(otel_context, "detach", silently_failing_detach)

    events = [make_status_event("T34", "TASK_STATE_WORKING"), make_final_event("T34")]
    inner = FakeStreamingHandler(FakeExecutor(events=events))
    decorator = A2ATRequestHandlerDecorator(inner)
    params = make_send_request({}, task_id="T34", context_id="C34")

    collected = [event async for event in decorator.on_message_send_stream(params, FakeServerCallContext())]
    assert len(collected) == 2

    # 请求结束后 ambient 必须恢复——current span 不得是泄漏的 entry/event span
    current = _otel_compat.get_current_span()
    assert not current.get_span_context().is_valid


async def test_metric_config_disabled_records_no_metrics_but_spans(
    exporter: InMemorySpanExporter, metric_reader: InMemoryMetricReader
) -> None:
    """M2: 实例级 A2ATObservabilityConfig(metric_enabled=False) 与全局 env 开关同等生效
    （client 侧对称补齐——旧行为只查全局开关）；entry/event spans 照常。"""
    config = A2ATObservabilityConfig(metric_enabled=False)
    events = [make_status_event("T35", "TASK_STATE_WORKING"), make_final_event("T35")]
    inner = FakeStreamingHandler(FakeExecutor(events=events))
    decorator = A2ATRequestHandlerDecorator(inner, config=config)

    collected = [
        event
        async for event in decorator.on_message_send_stream(
            make_send_request({}, task_id="T35", context_id="C35"), FakeServerCallContext()
        )
    ]

    assert len(collected) == 2
    assert [span for span in exporter.get_finished_spans() if span.name == "SendStreamingMessage"]
    assert _metric_names(metric_reader) == set()


class TestParentContextProvider:
    """C1: three-tier parent resolution — headers > state[a2at.parent_traceparent] > provider > ambient."""

    async def test_state_carrier_parent(self, exporter: InMemorySpanExporter) -> None:
        """非 HTTP 入站：适配层在 state 写 a2at.parent_traceparent → server span 挂到该 traceparent"""
        parent = _make_traceparent()
        ctx = FakeServerCallContext(state={"a2at.parent_traceparent": parent[0]})
        inner = FakeSimpleHandler(result=FakeMessage({}, task_id="T40", context_id="C40"))
        decorator = A2ATRequestHandlerDecorator(inner)
        await decorator.on_message_send(make_send_request({}, task_id="T40", context_id="C40"), ctx)
        span = next(s for s in exporter.get_finished_spans() if s.name == "SendMessage")
        assert span.parent is not None
        assert span.parent.span_id == parent[1].span_id

    async def test_call_context_state_carrier(self, exporter: InMemorySpanExporter) -> None:
        """RequestContext 形态：call_context.state 写载体也能取到"""
        parent = _make_traceparent()
        ctx = FakeServerCallContext(state={})
        ctx.call_context = SimpleNamespace(state={"a2at.parent_traceparent": parent[0]})
        inner = FakeSimpleHandler(result=FakeMessage({}, task_id="T41", context_id="C41"))
        decorator = A2ATRequestHandlerDecorator(inner)
        await decorator.on_message_send(make_send_request({}, task_id="T41", context_id="C41"), ctx)
        span = next(s for s in exporter.get_finished_spans() if s.name == "SendMessage")
        assert span.parent is not None
        assert span.parent.span_id == parent[1].span_id

    async def test_provider_returns_traceparent_string(self, exporter: InMemorySpanExporter) -> None:
        """provider 返回 traceparent 字符串 → 统一转换 → parent"""
        parent = _make_traceparent()

        def provider(ctx: Any) -> str:
            return parent[0]

        config = A2ATObservabilityConfig(parent_context_provider=provider)
        inner = FakeSimpleHandler(result=FakeMessage({}, task_id="T42", context_id="C42"))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)
        await decorator.on_message_send(make_send_request({}, task_id="T42", context_id="C42"), FakeServerCallContext())
        span = next(s for s in exporter.get_finished_spans() if s.name == "SendMessage")
        assert span.parent is not None
        assert span.parent.span_id == parent[1].span_id

    async def test_provider_returns_span_context(self, exporter: InMemorySpanExporter) -> None:
        """provider 返回 SpanContext → 统一转换 → parent"""
        parent = _make_traceparent()

        def provider(ctx: Any) -> Any:
            return parent[1]

        config = A2ATObservabilityConfig(parent_context_provider=provider)
        inner = FakeSimpleHandler(result=FakeMessage({}, task_id="T43", context_id="C43"))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)
        await decorator.on_message_send(make_send_request({}, task_id="T43", context_id="C43"), FakeServerCallContext())
        span = next(s for s in exporter.get_finished_spans() if s.name == "SendMessage")
        assert span.parent is not None
        assert span.parent.span_id == parent[1].span_id

    async def test_provider_raises_swallows_and_falls_back(self, exporter: InMemorySpanExporter) -> None:
        """provider 抛异常 → 吞掉 + WARN → 回落 ambient（新根）"""

        def bad_provider(ctx: Any) -> Any:
            raise RuntimeError("provider boom")

        config = A2ATObservabilityConfig(parent_context_provider=bad_provider)
        inner = FakeSimpleHandler(result=FakeMessage({}, task_id="T44", context_id="C44"))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)
        await decorator.on_message_send(make_send_request({}, task_id="T44", context_id="C44"), FakeServerCallContext())
        span = next(s for s in exporter.get_finished_spans() if s.name == "SendMessage")
        assert span.parent is None

    async def test_header_beats_state_carrier_beats_provider(self, exporter: InMemorySpanExporter) -> None:
        """优先级：headers > state 载体 > provider"""
        tp_header, sc_header = _make_traceparent()
        tp_state, sc_state = _make_traceparent()
        tp_provider, _ = _make_traceparent()

        def provider(ctx: Any) -> str:
            return tp_provider

        config = A2ATObservabilityConfig(parent_context_provider=provider)
        ctx = FakeServerCallContext(
            state={"a2at.parent_traceparent": tp_state},
            headers={"traceparent": tp_header},
        )
        inner = FakeSimpleHandler(result=FakeMessage({}, task_id="T45", context_id="C45"))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)
        await decorator.on_message_send(make_send_request({}, task_id="T45", context_id="C45"), ctx)
        span = next(s for s in exporter.get_finished_spans() if s.name == "SendMessage")
        assert span.parent is not None
        assert span.parent.span_id == sc_header.span_id  # headers 最高

        # 去掉 headers → state 载体胜
        ctx2 = FakeServerCallContext(state={"a2at.parent_traceparent": tp_state})
        inner2 = FakeSimpleHandler(result=FakeMessage({}, task_id="T46", context_id="C46"))
        decorator2 = A2ATRequestHandlerDecorator(inner2, config=config)
        await decorator2.on_message_send(make_send_request({}, task_id="T46", context_id="C46"), ctx2)
        span2 = next(s for s in exporter.get_finished_spans() if s.attributes.get("gen_ai.agent.a2at.task.id") == "T46")
        assert span2.parent is not None
        assert span2.parent.span_id == sc_state.span_id

    async def test_no_config_no_change(self, exporter: InMemorySpanExporter) -> None:
        """不配置 provider/state → 行为与批次一一致"""
        inner = FakeSimpleHandler(result=FakeMessage({}, task_id="T47", context_id="C47"))
        decorator = A2ATRequestHandlerDecorator(inner)
        await decorator.on_message_send(make_send_request({}, task_id="T47", context_id="C47"), FakeServerCallContext())
        span = next(s for s in exporter.get_finished_spans() if s.name == "SendMessage")
        assert span.parent is None


class TestPushDeliveryOutcome:
    """D1: push 投递结果 + config_id（a2a-java #1229 parity）。"""

    async def test_dispatch_true_sets_ok(self, exporter: InMemorySpanExporter) -> None:
        """a2a-python _dispatch_notification 返回 True → set_status(OK)"""
        push_sender = FakeDispatchPushSender(urls=["https://example.com/push"])
        events = [make_status_event("T50", "TASK_STATE_WORKING")]
        executor = FakeExecutor(events=events)
        inner = FakeStreamingHandler(executor)
        inner._push_sender = push_sender
        decorator = A2ATRequestHandlerDecorator(inner)
        params = make_send_request({}, task_id="T50", context_id="C50")

        async for _ in decorator.on_message_send_stream(params, FakeServerCallContext()):
            pass
        await inner._push_sender.send_notification("T50", make_status_event("T50", "TASK_STATE_WORKING"))

        push_spans = [s for s in exporter.get_finished_spans() if s.name == "SendMessage-pushNotification"]
        assert len(push_spans) >= 1
        for span in push_spans:
            assert span.status.status_code == StatusCode.OK

    async def test_dispatch_false_sets_error(self, exporter: InMemorySpanExporter) -> None:
        """dispatch 返回 False → set_status(ERROR, 'push delivery failed')"""
        push_sender: Any = _FailingDispatchPushSender(urls=["https://example.com/push"])
        events = [make_status_event("T51", "TASK_STATE_WORKING")]
        executor = FakeExecutor(events=events)
        inner = FakeStreamingHandler(executor)
        inner._push_sender = push_sender
        decorator = A2ATRequestHandlerDecorator(inner)
        params = make_send_request({}, task_id="T51", context_id="C51")

        async for _ in decorator.on_message_send_stream(params, FakeServerCallContext()):
            pass
        await inner._push_sender.send_notification("T51", make_status_event("T51", "TASK_STATE_WORKING"))

        push_spans = [s for s in exporter.get_finished_spans() if s.name == "SendMessage-pushNotification"]
        assert len(push_spans) >= 1
        for span in push_spans:
            assert span.status.status_code == StatusCode.ERROR
            assert span.status.description == "push delivery failed"

    async def test_config_id_attribute(self, exporter: InMemorySpanExporter) -> None:
        """push span 携带 gen_ai.agent.a2a.config_id = push_info.id"""
        push_sender = _ConfigIdDispatchPushSender(urls=["https://example.com/push"], config_id="cfg-123")
        events = [make_status_event("T52", "TASK_STATE_WORKING")]
        executor = FakeExecutor(events=events)
        inner = FakeStreamingHandler(executor)
        inner._push_sender = push_sender
        decorator = A2ATRequestHandlerDecorator(inner)
        params = make_send_request({}, task_id="T52", context_id="C52")

        async for _ in decorator.on_message_send_stream(params, FakeServerCallContext()):
            pass
        await inner._push_sender.send_notification("T52", make_status_event("T52", "TASK_STATE_WORKING"))

        push_spans = [s for s in exporter.get_finished_spans() if s.name == "SendMessage-pushNotification"]
        assert len(push_spans) >= 1
        attrs = push_spans[0].attributes or {}
        assert attrs.get("gen_ai.agent.a2a.config_id") == "cfg-123"


class _FailingDispatchPushSender(FakeDispatchPushSender):
    """Simulates a2a-python swallowing a business exception → returns False."""

    async def _dispatch_notification(self, event: Any, push_info: Any, task_id: str) -> bool:
        return False


class _ConfigIdDispatchPushSender(FakeDispatchPushSender):
    """TaskPushNotificationConfig shape: push_info.id exists before dispatch (a2a-python
    fetches the config from the store; it is never mutated during dispatch)."""

    def __init__(self, urls: list[str], config_id: str) -> None:
        super().__init__(urls)
        for push_info in self.push_infos:
            push_info.id = config_id


class TestPushOutboundTraceparent:
    """D1: push 出站 traceparent 注入（httpx client event hook）。"""

    def test_hook_installed_and_idempotent(self):
        """_install_push_traceparent_hook 装上 request hook；二次安装幂等"""
        import httpx

        class HookTestSender:
            def __init__(self) -> None:
                self._client = httpx.AsyncClient(event_hooks={"request": []})

            async def send_notification(self, task_id: str, event: Any) -> None:
                pass

        sender = HookTestSender()
        decorator = A2ATPushSenderDecorator(sender)
        assert decorator._install_push_traceparent_hook() is True
        hooks = sender._client._event_hooks.get("request", [])
        assert len(hooks) == 1
        assert getattr(hooks[0], "_a2at_push_hook", False) is True
        # 幂等
        assert decorator._install_push_traceparent_hook() is True
        assert len(sender._client._event_hooks.get("request", [])) == 1

    def test_no_client_returns_false(self):
        """sender 无 _client → False，不抛异常"""
        class NoClientSender:
            async def send_notification(self, task_id: str, event: Any) -> None:
                pass

        decorator = A2ATPushSenderDecorator(NoClientSender())
        assert decorator._install_push_traceparent_hook() is False

    async def test_existing_hooks_preserved(self):
        """已有 event_hooks 保留（追加不替换）"""
        import httpx

        async def existing_hook(request: Any) -> None:
            pass

        class Sender:
            def __init__(self) -> None:
                self._client = httpx.AsyncClient(event_hooks={"request": [existing_hook]})

            async def send_notification(self, task_id: str, event: Any) -> None:
                pass

        sender = Sender()
        decorator = A2ATPushSenderDecorator(sender)
        assert decorator._install_push_traceparent_hook() is True
        hooks = sender._client._event_hooks.get("request", [])
        assert len(hooks) == 2  # existing + ours
        assert hooks[0] is existing_hook  # 保留在前面

    async def test_injects_when_span_active(self):
        """有活跃 push span 时出站请求头写入 traceparent；不覆盖已有 traceparent"""
        import httpx

        class RecordingSender:
            def __init__(self) -> None:
                self._client = httpx.AsyncClient(event_hooks={"request": []})

            async def send_notification(self, task_id: str, event: Any) -> None:
                pass

        sender = RecordingSender()
        decorator = A2ATPushSenderDecorator(sender)
        decorator._install_push_traceparent_hook()

        # 模拟：在 push span 激活期间发起 httpx 请求
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

        exporter = InMemorySpanExporter()
        trace.set_tracer_provider(TracerProvider())
        trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))

        with trace.get_tracer("t").start_as_current_span("push-span") as span:
            # 构造 httpx Request，调用 hook
            req = httpx.Request("POST", "https://example.com/push", headers={})
            hook = sender._client._event_hooks["request"][0]
            await hook(req)
            assert "traceparent" in req.headers
            expected_span_id = f"{span.get_span_context().span_id:016x}"
            assert req.headers["traceparent"].split("-")[2] == expected_span_id

            # 已有 traceparent 不覆盖（须在 span 激活期间验证，守卫才真正被测到）
            req2 = httpx.Request("POST", "https://example.com/push", headers={"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"})
            await hook(req2)
            assert req2.headers["traceparent"] == "00-" + "a" * 32 + "-" + "b" * 16 + "-01"  # 未变

    async def test_injects_task_id_header_during_dispatch(self, exporter: InMemorySpanExporter) -> None:
        """D1: 出站 push 请求同时传播 a2at-task-id——wrapped _dispatch_notification 期间发出的
        httpx 请求头带上 task_id（receiver 侧任务关联），与 traceparent 同在。"""
        import httpx

        captured: dict[str, str] = {}

        def transport_handler(request: httpx.Request) -> httpx.Response:
            for key in ("traceparent", "a2at-task-id"):
                if key in request.headers:
                    captured[key] = request.headers[key]
            return httpx.Response(200)

        class HttpxDispatchSender:
            def __init__(self) -> None:
                self._client = httpx.AsyncClient(
                    transport=httpx.MockTransport(transport_handler),
                    event_hooks={"request": []},
                )

            async def send_notification(self, task_id: str, event: Any) -> None:
                pass

            async def _dispatch_notification(self, event: Any, push_info: Any, task_id: str) -> bool:
                await self._client.post(push_info.url)
                return True

        sender = HttpxDispatchSender()
        decorator = A2ATPushSenderDecorator(sender)
        assert decorator.install_dispatch_wrapper() is True

        await sender._dispatch_notification(SimpleNamespace(), FakePushInfo("https://example.com/push"), "T-D1")

        # push span 激活期间：traceparent 与 a2at-task-id 同时注入
        assert captured["a2at-task-id"] == "T-D1"
        assert "traceparent" in captured
        push_spans = [s for s in exporter.get_finished_spans() if s.name == "SendMessage-pushNotification"]
        assert len(push_spans) == 1
        assert (push_spans[0].attributes or {}).get(ATTR_TASK_ID) == "T-D1"

    async def test_task_id_header_never_overwritten_and_reset_after_dispatch(self) -> None:
        """D1: 已有 a2at-task-id 不覆盖；dispatch 结束后 contextvar 复位（后续请求不误带旧 task_id）。"""
        import httpx

        class HookOnlySender:
            def __init__(self) -> None:
                self._client = httpx.AsyncClient(event_hooks={"request": []})

            async def send_notification(self, task_id: str, event: Any) -> None:
                pass

        sender = HookOnlySender()
        decorator = A2ATPushSenderDecorator(sender)
        decorator._install_push_traceparent_hook()
        hook = sender._client._event_hooks["request"][0]

        token = handler_decorator._PUSH_TASK_ID.set("T-current")
        try:
            req = httpx.Request("POST", "https://example.com/push", headers={"a2at-task-id": "preset"})
            await hook(req)
            assert req.headers["a2at-task-id"] == "preset"  # 已有值不覆盖
        finally:
            handler_decorator._PUSH_TASK_ID.reset(token)

        # 无 task_id 上下文（contextvar 已复位/未设置）→ 不注入
        req2 = httpx.Request("POST", "https://example.com/push")
        await hook(req2)
        assert "a2at-task-id" not in req2.headers


# --------------------------------------------------------------------------------------
# F: data volume control — event_span_enabled + span_filter（默认 = 现行为，全部 opt-in）
# --------------------------------------------------------------------------------------


async def _collect_stream(decorator: A2ATRequestHandlerDecorator, task_id: str, context_id: str) -> None:
    _ = [
        event
        async for event in decorator.on_message_send_stream(
            make_send_request({}, task_id=task_id, context_id=context_id), FakeServerCallContext()
        )
    ]


class TestEventSpanGate:
    """F: event span 开关与 span_filter 只减 span 不减日志；entry/negotiation/push 不受影响。"""

    async def test_event_span_disabled_no_event_spans(self, exporter: InMemorySpanExporter) -> None:
        config = A2ATObservabilityConfig(event_span_enabled=False)
        events = [make_status_event("T60", "TASK_STATE_WORKING"), make_final_event("T60")]
        inner = FakeStreamingHandler(FakeExecutor(events=events))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        await _collect_stream(decorator, "T60", "C60")

        names = [span.name for span in exporter.get_finished_spans()]
        assert "SendStreamingMessage" in names  # entry span 存在
        assert "SendStreamingMessage-event" not in names  # event span 不存在

    async def test_event_span_disabled_logs_still_fire(
        self, exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F: gate 只控制 span——event log 照常（channel 2 不动）。"""
        config = A2ATObservabilityConfig(event_span_enabled=False)
        events = [make_status_event("T61", "TASK_STATE_WORKING"), make_final_event("T61")]
        inner = FakeStreamingHandler(FakeExecutor(events=events))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        with caplog.at_level(logging.INFO, logger="a2at.observability"):
            await _collect_stream(decorator, "T61", "C61")

        assert "SendStreamingMessage-event" not in [s.name for s in exporter.get_finished_spans()]
        assert any("task.status_changed" in record.getMessage() for record in caplog.records)

    async def test_event_span_disabled_via_env(self, exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch) -> None:
        """F: A2AT_EVENT_SPAN_ENABLED=false（无显式 config 字段）同样生效。"""
        monkeypatch.setenv("A2AT_EVENT_SPAN_ENABLED", "false")
        events = [make_status_event("T62", "TASK_STATE_WORKING"), make_final_event("T62")]
        inner = FakeStreamingHandler(FakeExecutor(events=events))
        decorator = A2ATRequestHandlerDecorator(inner)  # 内部 config 走 env 懒解析

        await _collect_stream(decorator, "T62", "C62")

        names = [span.name for span in exporter.get_finished_spans()]
        assert "SendStreamingMessage" in names
        assert "SendStreamingMessage-event" not in names

    async def test_span_filter_drops_matching(self, exporter: InMemorySpanExporter) -> None:
        """F: filter 返回 False 的 span 不创建；entry span 照常。"""
        config = A2ATObservabilityConfig(span_filter=lambda name, attrs: not name.endswith("-event"))
        events = [make_status_event("T63", "TASK_STATE_WORKING"), make_final_event("T63")]
        inner = FakeStreamingHandler(FakeExecutor(events=events))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        await _collect_stream(decorator, "T63", "C63")

        names = [span.name for span in exporter.get_finished_spans()]
        assert "SendStreamingMessage" in names
        assert "SendStreamingMessage-event" not in names

    async def test_span_filter_receives_name_and_attribute_snapshot(self, exporter: InMemorySpanExporter) -> None:
        """F: filter 收到（span 名, 属性快照）——事件 span 至少含 kind/task_id。"""
        seen: list[tuple[str, dict[str, Any]]] = []

        def record_filter(name: str, attrs: dict[str, Any]) -> bool:
            seen.append((name, dict(attrs)))
            return True

        config = A2ATObservabilityConfig(span_filter=record_filter)
        events = [make_status_event("T64", "TASK_STATE_WORKING")]
        inner = FakeStreamingHandler(FakeExecutor(events=events))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        await _collect_stream(decorator, "T64", "C64")

        event_calls = [(n, a) for n, a in seen if n == "SendStreamingMessage-event"]
        assert len(event_calls) == 1
        assert event_calls[0][1][ATTR_STREAMING_EVENT_KIND] == "status"
        assert event_calls[0][1][ATTR_TASK_ID] == "T64"

    async def test_span_filter_exception_still_creates(
        self, exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F: filter 抛异常 → 吞掉 + WARN + 默认创建（不因 filter 挂掉而丢 span）。"""

        def bad_filter(name: str, attrs: object) -> bool:
            raise RuntimeError("filter boom")

        config = A2ATObservabilityConfig(span_filter=bad_filter)
        events = [make_status_event("T65", "TASK_STATE_WORKING"), make_final_event("T65")]
        inner = FakeStreamingHandler(FakeExecutor(events=events))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        with caplog.at_level(logging.WARNING, logger="a2at.observability"):
            await _collect_stream(decorator, "T65", "C65")

        names = [span.name for span in exporter.get_finished_spans()]
        assert "SendStreamingMessage" in names
        assert "SendStreamingMessage-event" in names
        assert any("span_filter" in record.getMessage() for record in caplog.records)

    async def test_span_filter_drops_entry_span(self, exporter: InMemorySpanExporter) -> None:
        """F: entry span 也走 filter（返回 False → 不创建，业务与指标照常）。"""
        config = A2ATObservabilityConfig(span_filter=lambda name, attrs: name != "SendStreamingMessage")
        events = [make_status_event("T66", "TASK_STATE_WORKING")]
        inner = FakeStreamingHandler(FakeExecutor(events=events))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        await _collect_stream(decorator, "T66", "C66")  # 业务流不受影响

        assert "SendStreamingMessage" not in [s.name for s in exporter.get_finished_spans()]

    async def test_span_filter_drops_negotiation_span(
        self, exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F: 协商 span 走 filter；协商日志照常。"""
        config = A2ATObservabilityConfig(span_filter=lambda name, attrs: not name.endswith("-negotiation"))
        message = FakeMessage(
            {
                _NEGOTIATION_T_URI: "counter-offer",
                "negotiationContext": {"id": "N60", "round": 3, "maxRounds": 5, "performative": "ACCEPT"},
            },
            task_id="T67",
            context_id="C67",
        )
        inner = FakeStreamingHandler(FakeExecutor(events=[message]))
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        with caplog.at_level(logging.DEBUG, logger="a2at.observability"):
            await _collect_stream(decorator, "T67", "C67")

        names = [span.name for span in exporter.get_finished_spans()]
        assert "SendStreamingMessage" in names
        assert "SendStreamingMessage-negotiation" not in names
        assert any("negotiation.message" in record.getMessage() for record in caplog.records)

    async def test_span_filter_drops_push_span(self, exporter: InMemorySpanExporter) -> None:
        """F: push span 走 filter（返回 False → 不创建，推送业务照常）。"""
        config = A2ATObservabilityConfig(
            span_filter=lambda name, attrs: name != "SendMessage-pushNotification"
        )
        executor = FakeExecutor(events=[make_status_event("T68", "TASK_STATE_WORKING")])
        inner = FakeStreamingHandler(executor)
        sender = FakeDispatchPushSender(["https://hook-one"])
        inner._push_sender = sender
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        await _collect_stream(decorator, "T68", "C68")
        await inner._push_sender.send_notification("T68", make_status_event("T68", "TASK_STATE_WORKING"))

        names = [span.name for span in exporter.get_finished_spans()]
        assert "SendStreamingMessage" in names
        assert "SendMessage-pushNotification" not in names
        assert sender.dispatched == [("T68", "https://hook-one")]  # 推送本身不受影响

    async def test_no_filter_event_spans_unchanged(self, exporter: InMemorySpanExporter) -> None:
        """F 控制组：默认配置下 event span 数量与现行为一致（默认 = 现行为）。"""
        events = [make_status_event("T69", "TASK_STATE_WORKING"), make_final_event("T69")]
        inner = FakeStreamingHandler(FakeExecutor(events=events))
        decorator = A2ATRequestHandlerDecorator(inner)

        await _collect_stream(decorator, "T69", "C69")

        assert len([s for s in exporter.get_finished_spans() if s.name == "SendStreamingMessage-event"]) == 2


# --------------------------------------------------------------------------------------
# G: 语义属性补齐 — server-side message_id/role + transport + template.uri + negotiation.type
# --------------------------------------------------------------------------------------


async def test_server_message_id_and_role_attributes(exporter: InMemorySpanExporter) -> None:
    """G: 服务端补写 message_id/role（a2a-java 已核实写入，原 client-only 是对齐遗漏）。"""
    params = make_send_request({}, task_id="T70", context_id="C70", message_id="M70")
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(params, FakeServerCallContext())

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert attrs[ATTR_A2A_MESSAGE_ID] == "M70"
    assert attrs[ATTR_A2A_ROLE] == "ROLE_USER"


async def test_server_message_id_absent_when_unset(exporter: InMemorySpanExporter) -> None:
    """G: message_id 为空（未设/零值）→ 不写属性。"""
    params = make_send_request({}, task_id="T71", context_id="C71")
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(params, FakeServerCallContext())

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert ATTR_A2A_MESSAGE_ID not in attrs


async def test_server_role_absent_when_none(exporter: InMemorySpanExporter) -> None:
    """G: role 为 None → 不写属性（结构访问永不抛）。"""
    params = make_send_request({}, task_id="T72", context_id="C72")
    params.message.role = None
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(params, FakeServerCallContext())

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert ATTR_A2A_ROLE not in attrs


async def test_server_role_proto_int_resolves_to_enum_name(exporter: InMemorySpanExporter) -> None:
    """G: 真实 a2a-sdk 的 Message.role 是 proto int（Role.ROLE_USER == 1）→ 经 DESCRIPTOR 解析为枚举名。"""
    params = make_send_request({}, task_id="T75", context_id="C75")
    params.message.role = 1
    params.message.DESCRIPTOR = FakeDescriptor(
        {"role": FakeFieldDescriptor(FakeEnumType({1: FakeEnumValue("ROLE_USER")}))}
    )
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(params, FakeServerCallContext())

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert attrs[ATTR_A2A_ROLE] == "ROLE_USER"


async def test_transport_attribute_from_context_state(exporter: InMemorySpanExporter) -> None:
    """G: gen_ai.agent.a2a.transport ← ServerCallContext.state['transport']（a2a-java parity）。"""
    params = make_send_request({}, task_id="T73", context_id="C73")
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(params, FakeServerCallContext(state={"transport": "grpc"}))

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert attrs[ATTR_A2A_TRANSPORT] == "grpc"


async def test_transport_attribute_call_context_fallback(exporter: InMemorySpanExporter) -> None:
    """G: RequestContext 形状时从 call_context.state 兜底（与 _extract_headers 同一查找范围）。"""
    params = make_send_request({}, task_id="T74", context_id="C74")
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)
    context = SimpleNamespace(call_context=FakeServerCallContext(state={"transport": "http_json"}))

    await decorator.on_message_send(params, context)

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert attrs[ATTR_A2A_TRANSPORT] == "http_json"


async def test_transport_attribute_absent_without_state_value(exporter: InMemorySpanExporter) -> None:
    """G: state 无 transport 值 → 不写属性（默认路径行为不变）。"""
    params = make_send_request({}, task_id="T75", context_id="C75")
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(params, FakeServerCallContext())

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert ATTR_A2A_TRANSPORT not in attrs


@pytest.mark.parametrize(
    ("template_uri", "expected_type"),
    [
        ("Negotiation-T/information-negotiation/propose/v1", "INFORMATION"),
        ("Negotiation-T/target-negotiation/accept-reject/v1", "TARGET"),
        ("Negotiation-T/feasibility-negotiation/propose/v1", "FEASIBILITY"),
    ],
)
async def test_template_uri_and_negotiation_type_attributes(
    exporter: InMemorySpanExporter, template_uri: str, expected_type: str
) -> None:
    """G: templateUri 元数据 → template.uri；协商模板 URI → negotiation.type。"""
    params = make_send_request(
        {_NEGOTIATION_T_URI: "offer", "templateUri": template_uri},
        task_id="T76",
        context_id="C76",
    )
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(params, FakeServerCallContext())

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert attrs[ATTR_A2AT_TEMPLATE_URI] == template_uri
    assert attrs[ATTR_A2AT_NEGOTIATION_TYPE] == expected_type


async def test_template_uri_without_negotiation_type(exporter: InMemorySpanExporter) -> None:
    """G: 非协商模板 → 只写 template.uri，不写 negotiation.type。"""
    params = make_send_request(
        {_TASK_T_URI: "prompt", "templateUri": "Task-T/network-layer/ran-energy-saving/v1"},
        task_id="T77",
        context_id="C77",
    )
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(params, FakeServerCallContext())

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert attrs[ATTR_A2AT_TEMPLATE_URI] == "Task-T/network-layer/ran-energy-saving/v1"
    assert ATTR_A2AT_NEGOTIATION_TYPE not in attrs


async def test_template_attributes_absent_without_template_uri(exporter: InMemorySpanExporter) -> None:
    """G: metadata 无 templateUri → 两个属性都不写（默认行为不变）。"""
    params = make_send_request({}, task_id="T78", context_id="C78")
    inner = FakeSimpleHandler()
    decorator = A2ATRequestHandlerDecorator(inner)

    await decorator.on_message_send(params, FakeServerCallContext())

    attrs = exporter.get_finished_spans()[0].attributes or {}
    assert ATTR_A2AT_TEMPLATE_URI not in attrs
    assert ATTR_A2AT_NEGOTIATION_TYPE not in attrs


class TestAttributeProviderG:
    """G: attribute_provider — 用户扩展属性（不暴露原始 span）。"""

    async def test_extra_attributes_written(self, exporter: InMemorySpanExporter) -> None:
        """G: provider 收到（span 名, 属性快照），返回的 Mapping 写入 entry span。"""
        seen: list[tuple[str, dict[str, Any]]] = []

        def provider(name: str, attrs: dict[str, Any]) -> dict[str, str]:
            seen.append((name, dict(attrs)))
            return {"custom.attribute": "custom-value"}

        config = A2ATObservabilityConfig(attribute_provider=provider)
        params = make_send_request({}, task_id="T79", context_id="C79")
        inner = FakeSimpleHandler()
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        await decorator.on_message_send(params, FakeServerCallContext())

        attrs = exporter.get_finished_spans()[0].attributes or {}
        assert attrs["custom.attribute"] == "custom-value"
        assert seen[0][0] == "SendMessage"
        assert seen[0][1][ATTR_TASK_ID] == "T79"  # 快照含请求属性

    async def test_provider_raises_omits_and_warns(
        self, exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
    ) -> None:
        """G: provider 抛异常 → 吞掉 + WARN，业务与 span 照常。"""

        def boom(name: str, attrs: object) -> dict[str, str]:
            raise RuntimeError("provider boom")

        config = A2ATObservabilityConfig(attribute_provider=boom)
        params = make_send_request({}, task_id="T80", context_id="C80")
        inner = FakeSimpleHandler()
        decorator = A2ATRequestHandlerDecorator(inner, config=config)

        with caplog.at_level(logging.WARNING, logger="a2at.observability"):
            await decorator.on_message_send(params, FakeServerCallContext())

        assert [span.name for span in exporter.get_finished_spans()] == ["SendMessage"]
        assert any("attribute_provider" in record.getMessage() for record in caplog.records)

