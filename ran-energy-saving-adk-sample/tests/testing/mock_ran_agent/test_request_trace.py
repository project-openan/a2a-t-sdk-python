"""Tests for the per-request mock-EMS trace subtree."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.context import ServerCallContext, UnauthenticatedUser
from a2a.server.events import Event as A2AEvent
from a2a.server.events.event_queue import EventQueue
from a2a.types import (
    Message,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
)
from shared.trace import set_global_sink
from shared.trace_propagation import reset_active_trace, set_active_trace
from testing.mock_ran_agent.pre_task_negotiation import NegotiationOutcome
from testing.mock_ran_agent.request_trace import (
    begin_request,
    emit_validation_span,
    reset_request_trace,
    stage_span,
)
from testing.mock_ran_agent.server_executor import NegotiationAgentExecutor, _emit_execution_span


class _RecordingQueue(EventQueue):
    """Collect the events an executor enqueues."""

    def __init__(self) -> None:
        self.events: list[A2AEvent] = []

    async def enqueue_event(self, event: A2AEvent) -> None:
        self.events.append(event)


class _NoopExecutor(AgentExecutor):
    """Inner executor double; these tests only exercise the request shell."""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        del context, event_queue

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        del context, event_queue


def _context(
    text: str = "Please provide the target.",
    *,
    headers: dict[str, str] | None = None,
) -> RequestContext:
    message = Message(message_id="message-1", role=Role.ROLE_USER, context_id="context-1")
    message.parts.add(text=text)
    request = SendMessageRequest(message=message)
    call_context = ServerCallContext(
        state={"headers": dict(headers or {})},
        user=UnauthenticatedUser(),
        requested_extensions=set(),
    )
    return RequestContext(call_context=call_context, request=request)


def _input_required_task() -> Task:
    message = Message(message_id="question-1", role=Role.ROLE_AGENT, context_id="context-1")
    message.parts.add(text="Please provide the guaranteed throughput target.")
    task = Task(id="task-1", context_id="context-1")
    task.status.state = TaskState.TASK_STATE_INPUT_REQUIRED
    task.status.message.CopyFrom(message)
    return task


class _InputRequiredHandler:
    async def handle(self, context: RequestContext) -> NegotiationOutcome:
        del context
        return NegotiationOutcome.input_required(_input_required_task())


class _BlockingHandler:
    def __init__(self, started: asyncio.Event) -> None:
        self._started = started

    async def handle(self, context: RequestContext) -> NegotiationOutcome:
        del context
        self._started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


def _by_title(spans: list[dict[str, object]], title: str) -> list[dict[str, object]]:
    return [span for span in spans if span.get("title") == title]


def _detail(span: dict[str, object]) -> dict[str, object]:
    detail = span.get("detail")
    assert isinstance(detail, dict)
    return detail


async def test_one_message_owns_root_negotiation_and_finish() -> None:
    spans: list[dict[str, object]] = []
    tokens = set_active_trace(run_id="run-1")
    set_global_sink(spans.append)
    try:
        executor = NegotiationAgentExecutor(
            handler=cast(Any, _InputRequiredHandler()),
            inner=_NoopExecutor(),
        )
        await executor.execute(_context(), _RecordingQueue())
    finally:
        set_global_sink(None)
        reset_active_trace(tokens)

    root = _by_title(spans, "Inbound message")
    stage = _by_title(spans, "Negotiation")
    question = _by_title(spans, "Question sent")
    finished = _by_title(spans, "Request finished")
    statuses = [span for span in spans if str(span.get("title", "")).startswith("Status ·")]

    assert len(root) == 1 and len(stage) == 1 and len(question) == 1 and len(finished) == 1
    assert _by_title(spans, "Execution") == []
    assert stage[0]["parentSpanId"] == root[0]["spanId"]
    assert question[0]["parentSpanId"] == stage[0]["spanId"]
    assert finished[0]["parentSpanId"] == root[0]["spanId"]
    assert finished[0]["status"] == "ok"
    assert _detail(finished[0])["outcome"] == "input_required"
    assert statuses
    assert all(span["parentSpanId"] == stage[0]["spanId"] for span in statuses)
    assert _detail(root[0])["protocol"] == "pure"


async def test_request_headers_win_over_the_stale_task_context() -> None:
    """A follow-up runs in the first request's task; its own headers own the trace identity."""
    spans: list[dict[str, object]] = []
    tokens = set_active_trace(run_id="baseline-run")
    set_global_sink(spans.append)
    try:
        executor = NegotiationAgentExecutor(
            handler=cast(Any, _InputRequiredHandler()),
            inner=_NoopExecutor(),
        )
        context = _context(
            headers={
                "x-a2at-run-id": "follow-up-run",
                "x-a2at-conversation-id": "conversation-2",
                "x-a2at-user-id": "tester",
                "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01",
            }
        )
        await executor.execute(context, _RecordingQueue())
        # A later request on the same context must not inherit the previous request's binding.
        await executor.execute(
            _context(headers={"x-a2at-run-id": "second-run"}),
            _RecordingQueue(),
        )
    finally:
        set_global_sink(None)
        reset_active_trace(tokens)

    roots = _by_title(spans, "Inbound message")
    assert [root["runId"] for root in roots] == ["follow-up-run", "second-run"]
    detail = _detail(roots[0])
    assert detail["conversationId"] == "conversation-2"
    # The root and its finish carry the same request-owned run id.
    finished = _by_title(spans, "Request finished")
    assert [row["runId"] for row in finished] == ["follow-up-run", "second-run"]


async def test_a_cancelled_request_records_a_cancelled_finish() -> None:
    spans: list[dict[str, object]] = []
    started = asyncio.Event()
    tokens = set_active_trace(run_id="run-2")
    set_global_sink(spans.append)
    try:
        executor = NegotiationAgentExecutor(
            handler=cast(Any, _BlockingHandler(started)),
            inner=_NoopExecutor(),
        )
        running = asyncio.create_task(executor.execute(_context(), _RecordingQueue()))
        await asyncio.wait_for(started.wait(), timeout=5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    finally:
        set_global_sink(None)
        reset_active_trace(tokens)

    finished = _by_title(spans, "Request finished")
    assert len(finished) == 1
    assert finished[0]["status"] == "cancelled"
    assert _detail(finished[0])["outcome"] == "cancelled"


def test_validation_and_execution_stages_are_lazy_and_parented() -> None:
    spans: list[dict[str, object]] = []
    set_global_sink(spans.append)
    try:
        context = _context()
        trace, token = begin_request(context, run_id="run-3", detail={"protocol": "a2a-t"})
        try:
            assert trace is not None
            assert stage_span("validation") is not None
            emit_validation_span(
                stage="task_t_server_validation",
                title="Task-T validation",
                status="ok",
                duration_ms=1.0,
            )
            execution = _emit_execution_span(context, "task-1")
        finally:
            reset_request_trace(token)
    finally:
        set_global_sink(None)

    validation_stage = _by_title(spans, "Validation")
    execution_stage = _by_title(spans, "Execution")
    validation = _by_title(spans, "Task-T validation")
    execution_span = [span for span in spans if span.get("spanId") == execution]
    assert len(validation_stage) == 1 and len(execution_stage) == 1
    assert validation[0]["parentSpanId"] == validation_stage[0]["spanId"]
    assert execution_span[0]["parentSpanId"] == execution_stage[0]["spanId"]
