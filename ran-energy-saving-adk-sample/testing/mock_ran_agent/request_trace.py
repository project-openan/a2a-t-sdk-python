"""Per-request server trace subtree of the mock EMS.

One inbound A2A message owns one subtree: an ``Inbound message`` root, lazily created stage
nodes (``Negotiation`` / ``Validation`` / ``Execution``), and a ``Request finished`` child. The
sample trace model is append-only, so the root is a grouping marker and the closing child carries
the duration and outcome.

The span ids are stored in a :class:`~contextvars.ContextVar` set by
:class:`testing.mock_ran_agent.server_executor.NegotiationAgentExecutor`, which lets the pre-task
handler, the executor and the traced event queue attach their spans to the same tree without
passing ids through every call.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Final

from a2a.server.events import Event as A2AEvent
from a2a.server.events.event_queue import EventQueue
from a2a.types import Task, TaskState, TaskStatusUpdateEvent
from a2a_t.core.metadata import NEGOTIATION_T_EXTENSION_URI, TASK_T_EXTENSION_URI
from shared.trace import (
    PHASE_DISPATCH,
    PHASE_EXECUTION,
    PHASE_NEGOTIATION,
    PHASE_TASK_VALIDATION,
    Span,
    emit_span,
)
from shared.trace_propagation import current_conversation_id

#: Stage id -> (title, phase).
_STAGES: Final[dict[str, tuple[str, str]]] = {
    "negotiation": ("Negotiation", PHASE_NEGOTIATION),
    "validation": ("Validation", PHASE_TASK_VALIDATION),
    "execution": ("Execution", PHASE_EXECUTION),
}

#: Status states that belong to the negotiation stage instead of execution.
_NEGOTIATION_STATES: Final[frozenset[int]] = frozenset(
    {TaskState.TASK_STATE_INPUT_REQUIRED}
)


@dataclass
class RequestTrace:
    """Span identities of one inbound request."""

    run_id: str
    root_span_id: str
    context_id: str | None = None
    task_id: str | None = None
    stages: dict[str, str] = field(default_factory=dict)


_CURRENT: ContextVar[RequestTrace | None] = ContextVar(
    "a2at_mock_ran_agent_request_trace", default=None
)

#: Stage override for frames whose protocol state alone does not identify their stage. The Task
#: creation frame is ``SUBMITTED`` both for an accepted request (execution) and for one that opens
#: a negotiation; only the caller knows which, so it sets the stage around the enqueue.
_STAGE_HINT: ContextVar[str | None] = ContextVar("a2at_mock_status_stage_hint", default=None)


@contextmanager
def status_stage(stage: str) -> Iterator[None]:
    """Group the Task frames enqueued inside the block under one trace stage."""
    token = _STAGE_HINT.set(stage)
    try:
        yield
    finally:
        _STAGE_HINT.reset(token)


def begin_request(
    context: object,
    *,
    run_id: str,
    detail: Mapping[str, object] | None = None,
) -> tuple[RequestTrace | None, Token[RequestTrace | None] | None]:
    """Emit the request root and make it current; returns ``None`` without a run id."""
    if not run_id:
        return None, None
    context_id = _text(getattr(context, "context_id", None))
    task_id = _text(getattr(context, "task_id", None))
    root_id = f"request_server_{uuid.uuid4().hex}"
    emit_span(
        Span(
            run_id=run_id,
            span_id=root_id,
            context_id=context_id,
            task_id=task_id,
            phase=PHASE_DISPATCH,
            actor="server",
            side="server",
            kind="request",
            title="Inbound message",
            purpose="One inbound A2A message and everything the server does for it.",
            status="ok",
            direction="client->server",
            detail=dict(detail or {}),
        )
    )
    trace = RequestTrace(
        run_id=run_id,
        root_span_id=root_id,
        context_id=context_id,
        task_id=task_id,
    )
    return trace, _CURRENT.set(trace)


def reset_request_trace(token: Token[RequestTrace | None] | None) -> None:
    """Restore the previous request trace context."""
    if token is not None:
        _CURRENT.reset(token)


def finish_request(
    trace: RequestTrace | None,
    *,
    status: str,
    outcome: str,
    duration_ms: float,
    error: str | None = None,
) -> None:
    """Emit the closing child of one request subtree."""
    if trace is None:
        return
    detail: dict[str, object] = {"outcome": outcome}
    if trace.task_id:
        detail["taskId"] = trace.task_id
    if trace.context_id:
        detail["contextId"] = trace.context_id
    if error:
        detail["error"] = error
    emit_span(
        Span(
            run_id=trace.run_id,
            span_id=f"request_finished_{uuid.uuid4().hex}",
            parent_span_id=trace.root_span_id,
            context_id=trace.context_id,
            task_id=trace.task_id,
            phase=PHASE_DISPATCH,
            actor="server",
            side="server",
            kind="request",
            title="Request finished",
            purpose="End of the server-side handling of one inbound message.",
            status=status,
            duration_ms=round(duration_ms, 3),
            error=error,
            detail=detail,
        )
    )


def stage_span(stage: str) -> str | None:
    """Return the stage span id, creating the stage node on first use."""
    trace = _CURRENT.get()
    if trace is None or stage not in _STAGES:
        return None
    existing = trace.stages.get(stage)
    if existing is not None:
        return existing
    title, phase = _STAGES[stage]
    span_id = f"stage_server_{stage}_{uuid.uuid4().hex}"
    emit_span(
        Span(
            run_id=trace.run_id,
            span_id=span_id,
            parent_span_id=trace.root_span_id,
            context_id=trace.context_id,
            task_id=trace.task_id,
            phase=phase,
            actor="server",
            side="server",
            kind="stage",
            title=title,
            purpose=f"Server-side {stage} stage of one inbound message.",
            status="ok",
            detail={"stage": stage},
        )
    )
    trace.stages[stage] = span_id
    return span_id


def current_request_context() -> tuple[str | None, str | None]:
    """Return the ``(context_id, task_id)`` of the current request trace."""
    trace = _CURRENT.get()
    if trace is None:
        return None, None
    return trace.context_id, trace.task_id


def emit_validation_span(
    *,
    stage: str,
    title: str,
    status: str,
    duration_ms: float,
    error_codes: list[str] | None = None,
    error: str | None = None,
) -> None:
    """Emit one Task-T / Negotiation-T validation result under the Validation stage."""
    trace = _CURRENT.get()
    parent = stage_span("validation")
    if trace is None or parent is None:
        return
    emit_span(
        Span(
            run_id=trace.run_id,
            span_id=f"validation_server_{uuid.uuid4().hex}",
            parent_span_id=parent,
            context_id=trace.context_id,
            task_id=trace.task_id,
            phase=PHASE_TASK_VALIDATION,
            actor="server",
            side="server",
            kind="validation",
            title=title,
            purpose=f"Validate one {title} request.",
            status=status,
            duration_ms=round(duration_ms, 3),
            error=error,
            detail={
                "stage": stage,
                "errorCodes": list(error_codes or []),
                "errorCount": len(error_codes or []),
            },
        )
    )


def emit_question_span(
    *,
    text: str,
    round_number: int | None,
    max_rounds: int | None,
    phase: str | None,
) -> None:
    """Emit one pure-A2A question under the Negotiation stage."""
    _emit_negotiation_text(
        kind="question",
        title="Question sent",
        text=text,
        round_number=round_number,
        max_rounds=max_rounds,
        phase=phase,
    )


def emit_answer_span(
    *,
    text: str,
    round_number: int | None,
    max_rounds: int | None,
    phase: str | None,
) -> None:
    """Emit one pure-A2A answer under the Negotiation stage."""
    _emit_negotiation_text(
        kind="answer",
        title="Answer received",
        text=text,
        round_number=round_number,
        max_rounds=max_rounds,
        phase=phase,
    )


def _emit_negotiation_text(
    *,
    kind: str,
    title: str,
    text: str,
    round_number: int | None,
    max_rounds: int | None,
    phase: str | None,
) -> None:
    trace = _CURRENT.get()
    parent = stage_span("negotiation")
    if trace is None or parent is None:
        return
    detail: dict[str, object] = {"text": text}
    if round_number is not None:
        detail["round"] = round_number
    if max_rounds is not None:
        detail["maxRounds"] = max_rounds
    if phase:
        detail["negotiationKind"] = phase
    emit_span(
        Span(
            run_id=trace.run_id,
            span_id=f"negotiation_server_{uuid.uuid4().hex}",
            parent_span_id=parent,
            context_id=trace.context_id,
            task_id=trace.task_id,
            phase=PHASE_NEGOTIATION,
            actor="server",
            side="server",
            kind=kind,
            title=title,
            purpose="Pure A2A negotiation message.",
            status="ok",
            direction="server->client" if kind == "question" else "client->server",
            detail=detail,
        )
    )


def emit_status_span(event: object) -> None:
    """Emit one span for a Task or status frame enqueued by the server."""
    task_id: str | None = None
    context_id: str | None = None
    state: int | None = None
    text = ""
    event_type = ""
    if isinstance(event, Task):
        task_id = event.id or None
        context_id = event.context_id or None
        state = int(event.status.state)
        text = _parts_text(event.status.message)
        event_type = "task"
    elif isinstance(event, TaskStatusUpdateEvent):
        task_id = event.task_id or None
        context_id = event.context_id or None
        state = int(event.status.state)
        text = _parts_text(event.status.message)
        event_type = "statusUpdate"
    else:
        return
    if state is None:
        return
    hinted = _STAGE_HINT.get()
    if hinted in _STAGES:
        stage = str(hinted)
    elif state in _NEGOTIATION_STATES:
        stage = "negotiation"
    else:
        stage = "execution"
    trace = _CURRENT.get()
    parent = stage_span(stage)
    if trace is None or parent is None:
        return
    state_name = TaskState.Name(state)
    phase = PHASE_NEGOTIATION if stage == "negotiation" else PHASE_EXECUTION
    emit_span(
        Span(
            run_id=trace.run_id,
            span_id=f"status_server_{uuid.uuid4().hex}",
            parent_span_id=parent,
            context_id=context_id or trace.context_id,
            task_id=task_id or trace.task_id,
            phase=phase,
            actor="server",
            side="server",
            kind="status",
            title=f"Status · {state_name}",
            purpose="Status frame pushed to the client.",
            status="ok",
            direction="server->client",
            detail={
                "state": state_name,
                "text": text,
                "eventType": event_type,
                "taskId": task_id or "",
                "contextId": context_id or "",
            },
        )
    )


class TracedEventQueue(EventQueue):
    """Event queue proxy that records every Task/status frame as a span."""

    def __init__(self, inner: EventQueue) -> None:
        """Wrap one server event queue."""
        self._inner = inner

    async def enqueue_event(self, event: A2AEvent) -> None:
        """Record the frame, then delegate to the real queue."""
        emit_status_span(event)
        await self._inner.enqueue_event(event)

    def __getattr__(self, name: str) -> object:
        """Delegate every other queue method unchanged."""
        return getattr(self._inner, name)


def _parts_text(message: object) -> str:
    """Return the concatenated text parts of one A2A message."""
    parts = list(getattr(message, "parts", ()) or ())
    return "".join(str(getattr(part, "text", "") or "") for part in parts)


def _text(value: object) -> str | None:
    """Return a stripped string, or ``None``."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def message_kind(metadata: Mapping[str, object], task_t_uri: str, negotiation_t_uri: str) -> str:
    """Classify one inbound message from its extension metadata."""
    if task_t_uri in metadata:
        return "task-t"
    if negotiation_t_uri in metadata:
        return "negotiation-t"
    return "message"


def request_detail(
    *,
    protocol: str,
    metadata: Mapping[str, object],
    message_id: str | None,
    template_uri: str | None,
    run_id: str,
    context_id: str | None,
    task_id: str | None,
) -> dict[str, object]:
    """Build the root span detail of one inbound message."""
    detail: dict[str, object] = {
        "protocol": protocol,
        "messageKind": message_kind(metadata, TASK_T_EXTENSION_URI, NEGOTIATION_T_EXTENSION_URI),
        "runId": run_id,
    }
    if message_id:
        detail["messageId"] = message_id
    if template_uri:
        detail["templateUri"] = template_uri
    if context_id:
        detail["contextId"] = context_id
    if task_id:
        detail["taskId"] = task_id
    conversation_id = current_conversation_id()
    if conversation_id:
        detail["conversationId"] = conversation_id
    return detail


def now() -> float:
    """Return a monotonic timestamp for duration measurement."""
    return time.perf_counter()
