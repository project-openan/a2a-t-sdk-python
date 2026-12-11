"""Client application service: conversations, runs and negotiation audit.

The Web UI and the CLI are inbound adapters over one application service. The
service owns the run lifecycle, conversation memory and persistence; it never depends on Starlette.

This module started as the Web UI's ``RunState``/``RunManager`` pair. It now also:

* persists conversations, turns, runs and negotiation events through :class:`ClientStore`;
* enforces one active run per conversation (different conversations may run concurrently);
* injects the recent conversation turns into the client decision prompt and Task-T generation;
* marks runs left ``running`` by a previous process as ``interrupted`` on startup.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol

from a2a_t.core.metadata import NegotiationContext
from infra.config import DISCOVERY_DIRECT
from data_model.models import DecisionBasis, NegotiationDecision, NegotiationProposeView
from data_model.target_grammar import join_adjacent_segments
from data_model.run_constants import (
    MODE_AUTO,
    MODE_CONFIRM,
    MODE_MANUAL,
    PROTOCOL_A2A_T,
    RUN_MODE_CREATE,
    RUN_MODE_MODIFY,
    TASK_STATE_SUBMITTED,
)
from ossagent.a2a.a2at_client.protocol.server_intent import is_acceptance_copy, parse_server_intent
from infra.tracing.trace import (
    PHASE_DISPATCH,
    PHASE_DONE,
    PHASE_EXECUTION,
    PHASE_NEGOTIATION,
    PHASE_TASK_PROMPT,
    Span,
    TraceRecorder,
    infer_decision_phase,
    infer_event_phase,
)

from ossagent.a2a.a2at_client.protocol.pure_view import pure_negotiation_kind
from ossagent.a2a.a2at_client.flow.client_flow import ClientFlowResult, CorrectionProvider, DecisionMadeCallback
from ossagent.store.ports import (
    NEGOTIATION_DIRECTION_INBOUND,
    NEGOTIATION_DIRECTION_OUTBOUND,
    ClientStore,
    NegotiationEventRecord,
)
from ossagent.run.transcript import NegotiationTranscript, TranscriptPaths

_LOGGER = logging.getLogger("ran_energy_saving.client_service")

#: Minimum interval between run-triggered decision-session sweeps (startup sweeps ignore it).
SESSION_SWEEP_INTERVAL_SECONDS: Final[float] = 3600.0


class ClientRuntimeLike(Protocol):
    """Runtime surface the Web UI drives (the real :class:`ClientRuntime` or a test double)."""

    manual_provider: Any | None

    async def run(
        self,
        *,
        event_sink: Callable[[dict[str, object]], None] | None = None,
        on_decision_requested: Callable[[NegotiationProposeView, NegotiationContext], None] | None = None,
        on_decision_made: DecisionMadeCallback | None = None,
        on_intent_ready: Callable[[str], Awaitable[bool]] | None = None,
        trace_sink: Callable[[dict[str, object]], None] | None = None,
        activity_sink: Callable[[dict[str, object]], None] | None = None,
        run_id: str | None = None,
        user_request: str | None = None,
        conversation_context: str | None = None,
        run_mode: str = RUN_MODE_CREATE,
        target_task_id: str | None = None,
        target_context_id: str | None = None,
        target_server_task_id: str | None = None,
        target_server_context_id: str | None = None,
        apply_client_policy: bool = True,
        decision_basis: DecisionBasis | None = None,
        correction_provider: CorrectionProvider | None = None,
    ) -> ClientFlowResult: ...

    async def aclose(self) -> None: ...


#: Builds one client runtime. The protocol is keyword-only so adding it did not shift the
#: positional scenario/mode/transport/discovery arguments.
RuntimeFactory = Callable[..., Awaitable[ClientRuntimeLike]]

#: Run statuses owned by the client service.
RunStatus = Literal["running", "finished", "failed", "interrupted"]
STATUS_RUNNING: Final[RunStatus] = "running"
STATUS_FINISHED: Final[RunStatus] = "finished"
STATUS_FAILED: Final[RunStatus] = "failed"
STATUS_INTERRUPTED: Final[RunStatus] = "interrupted"

UI_MODES: Final[tuple[str, ...]] = (MODE_AUTO, MODE_MANUAL, MODE_CONFIRM)


class RunConflictError(RuntimeError):
    """Raised when a run is already active."""


@dataclass
class RunState:
    """Mutable state of one Web-UI run.

    Attributes:
        run_id: Identifier returned by ``POST /api/runs``.
        scenario: scenario name.
        mode: decision mode (``auto`` / ``manual``).
        protocol: interaction protocol (``a2a-t`` / ``pure``).
        transport: event transport.
        user_request: optional natural-language request supplied by the UI; ``None`` uses the
            scenario default.
        status: ``running`` / ``finished`` / ``failed``.
        detached: whether the page stopped watching while the remote Task still runs; tracking
            continues at the background cadence and the run does not end.
        messages: every SSE message broadcast so far (replayed to late subscribers).
        activity: latest ephemeral wait-state signal (never replayed as a timeline row).
        subscribers: live SSE queues.
        transcript: transcript recorded while the run executes.
        runtime: assembled client runtime, once built.
        result: client flow result, once finished.
        paths: transcript file paths, once written.
        error: failure message of a failed run.
        transcript_error: failure message when the transcript could not be written.
        pending_decision: whether the manual provider currently waits for a decision.
        pending_intent: whether the run waits for approval 1 (the intent review).
        intent_future: resolver of the pending intent review.
        cancel_requested: whether the operator asked to cancel the run.
        cancel_reason: error label of a non-operator stop (handover); ``None`` for the defaults.
        remote_task_id: last Task id observed on the remote side (cancel target).
        remote_context_id: last Task context id observed on the remote side.
        latest_task_state: last Task state the remote side *pushed*; a poll never updates it.
        server_intent: structured Task payload the downstream returned with any status frame, i.e.
            its own understanding of the Task-T (``None`` when it returns none).
        intent_mode: ``processed`` or ``raw`` for this run.
        run_mode: ``create`` or ``modify`` (Modify-only against an existing Task).
        target_task_id: existing Task a Modify-only run continues.
        target_context_id: context of the Task a Modify-only run continues.
        raw_request: operator request before the business intent layer.
        normalized_request: canonical text produced by the business intent layer.
        processed_intent: structured intent document, once the layer has run.
        client_conditions: optional case-level acceptance conditions shown to the agent.
        negotiation_principles: shared client negotiation principles frozen for the batch.
        principles_version: version identifier of the shared principles.
        decision_basis: basis handed to the decision agent; ``None`` keeps the old prompt.
        apply_client_policy: whether the deterministic policy may rewrite an automatic decision.
        proposals: inbound proposals in order.
        discovery: discovery mode of the run.
        traces: every trace span produced/ingested for the run.
        spans: span lookup by id.
        task: background task of the run.
        finished_at: monotonic time the terminal frame was broadcast, when it is known.
        conversation_id: client conversation owning this run.
        trace_id: Stable vendor-facing trace id; a retry can inherit it from the blocked run.
        external_conversation_id: caller-side conversation id (for example a direct API caller).
        user_id: caller identity.
        idempotency_key: optional caller key preventing a duplicate run.
        conversation_context: rendered recent turns injected into prompts.
        store: optional client persistence store.
        langfuse_exporter: optional Langfuse exporter of this run (``None`` when disabled).
        langfuse: Langfuse trace snapshot shown by the API and the presentation UI.
        source: Request origin (page, caller, remote address) recorded at creation.
    """

    run_id: str
    scenario: str
    mode: str
    transport: str
    protocol: str = PROTOCOL_A2A_T
    discovery: str = DISCOVERY_DIRECT
    user_request: str | None = None
    status: RunStatus = STATUS_RUNNING
    detached: bool = False
    conversation_id: str | None = None
    trace_id: str = ""
    #: Chain-scoped neutral anchor span id; empty for a legacy or non-workflow run.
    workflow_root_span_id: str = ""
    #: Stable id of one operator's correction chain. Every retry of a blocked attempt keeps it
    #: while getting a new run/conversation/trace; Langfuse groups the attempts by this session.
    chain_id: str = ""
    #: Immediately preceding attempt of the same chain, when this run is a retry.
    parent_run_id: str = ""
    external_conversation_id: str | None = None
    user_id: str | None = None
    idempotency_key: str = ""
    conversation_context: str | None = None
    messages: list[dict[str, object]] = field(default_factory=list)
    #: Latest ``activity`` frame of this run (a wait-state signal, not a timeline row). It is
    #: replaced in place instead of appended to ``messages``: a long task polls for days, and one
    #: replay entry per poll would make every page load walk an unbounded backlog.
    activity: dict[str, object] | None = None
    subscribers: set[asyncio.Queue[dict[str, object]]] = field(default_factory=set)
    transcript: NegotiationTranscript | None = None
    runtime: ClientRuntimeLike | None = None
    result: ClientFlowResult | None = None
    paths: TranscriptPaths | None = None
    error: str | None = None
    transcript_error: str | None = None
    pending_decision: bool = False
    #: Provenance of the decision about to be submitted by the page (``ai_recommendation`` /
    #: ``ai_structured`` / ``operator_edited``). Recorded on the decision span, then cleared.
    pending_answer_source: str | None = None
    pending_intent: bool = False
    intent_future: asyncio.Future[bool] | None = None
    cancel_requested: bool = False
    #: Error label recorded when the run was stopped; ``None`` keeps the operator/shutdown default.
    #: A handover sets it so the stopped run is not reported as an operator cancel.
    cancel_reason: str | None = None
    #: Reason a caller deliberately ended its observation window (the tester stopping at a stage).
    #: A released run finishes normally with no error instead of being reported as a cancel.
    release_reason: str | None = None
    remote_task_id: str | None = None
    #: Context id paired with :attr:`remote_task_id`, when a status event or a poll carried one.
    remote_context_id: str | None = None
    #: Latest Task state the remote side pushed. A ``GET /tasks/{id}`` poll refreshes the identity
    #: only: the vendor's push channel is the authoritative state signal.
    latest_task_state: str | None = None
    #: Status timestamp that produced :attr:`latest_task_state`. A buffered/replayed frame from
    #: before a follow-up must not regress a newer state (the tester's acceptance check reads it).
    latest_status_timestamp: str | None = None
    #: The vendor's submission success copy, latched the first time it is pushed. The contract
    #: appends ``Task creation succeeded{...}`` / ``Task modification succeeded{...}`` to the status
    #: that accepts a request, and a bare ``TASK_STATE_SUBMITTED`` without it is only an
    #: acknowledgement (the real EMS sometimes omits it -- a vendor defect). Latching matters: a
    #: later status message (the vendor's fixed "Task submitted." reply) overwrites the latest text
    #: and carries no success meaning of its own.
    acceptance_copy: str | None = None
    #: Structured Task payload the downstream returned on a status frame. Any state may carry it:
    #: a real EMS reports an accepted Modify as ``TASK_STATE_WORKING`` or, on its pure-A2A hop, as
    #: ``TASK_STATE_INPUT_REQUIRED``. The payload is the downstream's own reading of the Task-T
    #: (the vendor EMS appends it to the localized copy), kept verbatim.
    server_intent: dict[str, object] | None = None
    #: Downstream Task the server continued on its own far side (EMS / RAN Agent), when it reports
    #: one. These never replace ``result.task_id``/``context_id``: those belong to this run's hop.
    downstream_task_id: str | None = None
    downstream_context_id: str | None = None
    downstream_hop: str = ""
    intent_mode: str = ""
    #: ``create`` for a new A2A Task, ``modify`` for a Modify-only run against an existing one.
    run_mode: str = RUN_MODE_CREATE
    target_task_id: str | None = None
    target_context_id: str | None = None
    #: A2A peer's Task a pure Modify continues (the forwarding peer's outer Task). Kept separately from
    #: ``target_task_id`` so cancel matching still compares the vendor-facing picker id.
    target_server_task_id: str | None = None
    target_server_context_id: str | None = None
    raw_request: str | None = None
    normalized_request: str | None = None
    processed_intent: dict[str, object] | None = None
    #: A Task-T the caller already generated and validated (the tester's interception preflight).
    #: When set, the run reuses it instead of re-extracting and re-validating the same request.
    prepared_task_t: str | None = None
    #: A repaired operator request the run may apply when its pre-send gate blocks (the tester's
    #: ``blocked_followup.input``). It is a run-phase input, not a replacement run request.
    correction_request: str | None = None
    prepared_filled: dict[str, object] | None = None
    #: Optional case-level acceptance conditions handed to the decision agent.
    client_conditions: str = ""
    #: Body of the shared client negotiation principles (frozen per tester batch).
    negotiation_principles: str = ""
    #: Version identifier of :attr:`negotiation_principles`.
    principles_version: str = ""
    #: Client decision basis handed to the agent; ``None`` keeps the historical prompt.
    decision_basis: DecisionBasis | None = None
    #: Whether the deterministic client policy may rewrite an automatic decision.
    apply_client_policy: bool = True
    proposals: list[NegotiationProposeView] = field(default_factory=list)
    traces: list[dict[str, object]] = field(default_factory=list)
    spans: dict[str, dict[str, object]] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None
    finished_at: float | None = None
    langfuse_exporter: Any | None = field(default=None, repr=False)
    langfuse: dict[str, object] = field(default_factory=dict)
    source: dict[str, object] = field(default_factory=dict)
    store: ClientStore | None = field(default=None, repr=False)
    _seq: int = field(default=0, repr=False)
    _phase_steps: dict[str, int] = field(default_factory=dict, repr=False)
    _span_id_map: dict[str, str] = field(default_factory=dict, repr=False)
    _producer_spans: dict[str, str] = field(default_factory=dict, repr=False)
    _nego_seq: int = field(default=0, repr=False)
    _user_turn_id: str | None = field(default=None, repr=False)
    #: The first Task creation/modification success is recorded once per run (acceptance-report `AN`).
    _task_created_emitted: bool = field(default=False, repr=False)
    #: The business intent is promoted to its own span once per run (A2A-T or pure hop).
    _intent_span_emitted: bool = field(default=False, repr=False)
    #: Wall-clock and monotonic time the engineer answered a negotiation (acceptance-report `AQ`).
    _decision_answered_at: tuple[str, float] | None = field(default=None, repr=False)
    _persist_tasks: set[asyncio.Task[object]] = field(default_factory=set, repr=False)
    _recorder: TraceRecorder = field(init=False, repr=False)
    #: Guards the span/sequence stores: an in-process server may ingest spans from another thread.
    _trace_lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)
    #: Loop that owns the subscriber queues; worker threads marshal frames to it.
    _loop: asyncio.AbstractEventLoop | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Create the per-run span recorder (UI ids never collide with client-flow ids)."""
        self._recorder = TraceRecorder(self.run_id, id_prefix="ui")

    def next_negotiation_seq(self) -> int:
        """Allocate the next negotiation-event sequence number."""
        self._nego_seq += 1
        return self._nego_seq

    def persist(self, awaitable: Coroutine[Any, Any, object]) -> None:
        """Schedule one persistence operation without blocking the protocol loop.

        Persistence must never break a run, so the scheduled task swallows exceptions (the store
        already logs them) and the result is ignored. ``drain_persistence`` awaits every pending
        write before the run publishes its terminal frame.
        """
        if self.store is None:
            self._close_awaitable(awaitable)
            return
        try:
            task = asyncio.create_task(awaitable)
        except RuntimeError:
            # No running loop (synchronous test helper): the write is simply skipped.
            self._close_awaitable(awaitable)
            return
        self._persist_tasks.add(task)
        task.add_done_callback(self._persist_tasks.discard)

    @staticmethod
    def _close_awaitable(awaitable: Coroutine[Any, Any, object]) -> None:
        """Close an unused coroutine without triggering a 'never awaited' warning."""
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()

    async def drain_persistence(self) -> None:
        """Wait for every scheduled persistence write of this run."""
        while self._persist_tasks:
            await asyncio.gather(*tuple(self._persist_tasks), return_exceptions=True)

    @property
    def manual_provider(self) -> Any | None:
        """The manual provider of the runtime, when the run uses one."""
        return self.runtime.manual_provider if self.runtime is not None else None

    @property
    def manual_structurer(self) -> Any | None:
        """The live decision model that structures a manual answer, when the run has one."""
        return getattr(self.runtime, "manual_structurer", None) if self.runtime is not None else None

    def resolve_intent(self, approved: bool) -> bool:
        """Resolve the pending intent review, returning whether one was waiting."""
        future = self.intent_future
        if not self.pending_intent or future is None or future.done():
            return False
        future.set_result(approved)
        return True

    def mark_decision_answered(self) -> None:
        """Record the engineer's answer time before the decision is structured and grounded.

        The decision span is written after the manual structurer and the grounding pass, so its
        own timestamp is later than the click. The acceptance metric's negotiation latency uses the answer moment.
        """
        self._decision_answered_at = (_now_iso(), time.perf_counter())

    def next_seq(self) -> int:
        """Allocate the next global ``seq`` without consuming a phase step."""
        with self._trace_lock:
            self._seq += 1
            return self._seq

    def allocate(self, phase: str) -> tuple[int, int]:
        """Allocate the next global ``seq`` and the next step number of one phase."""
        with self._trace_lock:
            seq = self.next_seq()
            step = self._phase_steps.get(phase, 0) + 1
            self._phase_steps[phase] = step
            return seq, step

    def broadcast(self, message: dict[str, object], *, seq: int | None = None) -> dict[str, object]:
        """Publish one SSE message with a strictly increasing ``seq``."""
        with self._trace_lock:
            if seq is None:
                seq = self.next_seq()
            else:
                self._seq = max(self._seq, seq)
            message["seq"] = seq
            self.messages.append(message)
            queues = tuple(self.subscribers)

        def deliver() -> None:
            for queue in queues:
                queue.put_nowait(message)

        self._deliver(deliver)
        return message

    def broadcast_ephemeral(self, message: dict[str, object]) -> None:
        """Publish one message to live subscribers only; it is never replayed."""
        with self._trace_lock:
            queues = tuple(self.subscribers)

        def deliver() -> None:
            for queue in queues:
                queue.put_nowait(message)

        self._deliver(deliver)

    def _deliver(self, deliver: Callable[[], None]) -> None:
        """Run ``deliver`` on the loop that owns the subscriber queues.

        A2A-T SDK calls run in worker threads (``asyncio.to_thread``), so their trace and activity
        sinks are invoked off the loop. Feeding an ``asyncio.Queue`` from another thread is not
        supported, and the frame would stay invisible until the next loop turn. On a worker thread
        the delivery is marshalled with ``call_soon_threadsafe``; on the loop it runs inline, which
        keeps the replay order of same-thread broadcasts. With no loop yet there is no subscriber
        waiting either, so the frame has nowhere to go.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None:
            self._loop = loop
            deliver()
            return
        target = self._loop
        if target is not None and not target.is_closed():
            target.call_soon_threadsafe(deliver)
            return
        # No loop was ever bound (a synchronous caller or a test): deliver inline.
        deliver()

    def record_activity(self, detail: Mapping[str, object]) -> dict[str, object] | None:
        """Publish one wait-state update without touching the trace timeline or replay buffer.

        A producer emits an ``activity`` envelope when a step starts waiting (a slow model call,
        the first EMS push) and another when the wait ends. ``running`` keeps the state visible to
        late subscribers; any other status clears it. Either way the frame reaches live
        subscribers so the page can start or stop its elapsed counter.
        """
        activity_id = detail.get("activityId")
        if not isinstance(activity_id, str) or not activity_id:
            return None
        status = detail.get("status")
        status_text = status if isinstance(status, str) and status else "running"
        started = detail.get("startedAt")
        activity: dict[str, object] = {
            "activityId": activity_id,
            "kind": _activity_text(detail.get("activityKind")),
            "labelKey": _activity_text(detail.get("labelKey")),
            "stage": _activity_text(detail.get("stage")),
            "status": status_text,
            "startedAt": started if isinstance(started, str) and started else _now_iso(),
            "updatedAt": _now_iso(),
            "detail": {
                key: value
                for key, value in detail.items()
                if key not in {"activityId", "activityKind", "labelKey", "stage", "status", "startedAt"}
            },
        }
        if status_text == "running":
            self.activity = activity
        elif self.activity is not None and self.activity.get("activityId") == activity_id:
            self.activity = None
        self.broadcast_ephemeral({"type": "activity", "runId": self.run_id, "activity": activity})
        return activity

    def emit_run_started(
        self,
        *,
        description: str,
        user_request: str,
        language: str,
        model_mode: str,
        model_label: str,
        expected_sequence: list[dict[str, object]],
    ) -> dict[str, object]:
        """Broadcast the first frame of the run (replayed to every late subscriber)."""
        seq, step = self.allocate(PHASE_DISPATCH)
        detail: dict[str, object] = {
            "scenario": self.scenario,
            "traceId": self.trace_id,
            "workflowRootSpanId": self.workflow_root_span_id or None,
            "chainId": self.chain_id,
            "parentRunId": self.parent_run_id or None,
            "description": description,
            "userRequest": user_request,
            "language": language,
            "mode": self.mode,
            "protocol": self.protocol,
            "transport": self.transport,
            "discovery": self.discovery,
            "intentMode": self.intent_mode,
            "runMode": self.run_mode,
            "targetTaskId": self.target_task_id,
            "targetContextId": self.target_context_id,
            "targetServerTaskId": self.target_server_task_id,
            "targetServerContextId": self.target_server_context_id,
            "modelMode": model_mode,
            "modelLabel": model_label,
            "expectedSequence": expected_sequence,
        }
        span = self._recorder.emit(
            seq=seq,
            phase_step=step,
            kind="run_started",
            phase=PHASE_DISPATCH,
            title="Run started",
            actor="system",
            side="client",
            direction="internal",
            detail=detail,
        )
        self._store_span(span, seq=seq, record=True, broadcast_frame=False)
        message: dict[str, object] = {
            "type": "run_started",
            "runId": self.run_id,
            # The vendor-facing trace id this run injects downstream. It is also the Langfuse
            # trace id when the exporter is enabled, so the page can show it from the start.
            "traceId": self.trace_id,
            "workflowRootSpanId": self.workflow_root_span_id or None,
            "chainId": self.chain_id,
            "parentRunId": self.parent_run_id or None,
            "scenario": self.scenario,
            "description": description,
            "userRequest": user_request,
            "language": language,
            "mode": self.mode,
            "protocol": self.protocol,
            "transport": self.transport,
            "discovery": self.discovery,
            "intentMode": self.intent_mode,
            "runMode": self.run_mode,
            "targetTaskId": self.target_task_id,
            "targetContextId": self.target_context_id,
            "targetServerTaskId": self.target_server_task_id,
            "targetServerContextId": self.target_server_context_id,
            "modelMode": model_mode,
            "modelLabel": model_label,
            "expectedSequence": expected_sequence,
            "langfuse": self.langfuse,
            "phase": PHASE_DISPATCH,
            "phaseStep": step,
            "spanId": span.span_id,
            "startedAt": span.started_at,
        }
        return self.broadcast(message, seq=seq)

    def emit_trace(
        self,
        *,
        kind: str,
        phase: str,
        title: str,
        direction: str = "internal",
        actor: str = "system",
        side: str = "client",
        status: str = "ok",
        round_number: int | None = None,
        context_id: str | None = None,
        task_id: str | None = None,
        detail: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """Create, store and broadcast one local synthetic trace span."""
        with self._trace_lock:
            seq, step = self.allocate(phase)
            span = self._recorder.emit(
                seq=seq,
                phase_step=step,
                kind=kind,
                phase=phase,
                title=title,
                actor=actor,
                side=side,
                direction=direction,
                status=status,
                round=round_number,
                context_id=context_id,
                task_id=task_id,
                detail=detail,
            )
            return self._store_span(span, seq=seq, record=True)

    def record_trace(self, span: Mapping[str, object]) -> dict[str, object]:
        """Thread-safe entry point of :meth:`_record_trace`."""
        with self._trace_lock:
            return self._record_trace(span)

    def _record_trace(self, span: Mapping[str, object]) -> dict[str, object]:
        """Ingest one producer span (client flow or server HTTP transport) and broadcast it.

        A producer id that is empty or already taken by another span is remapped to a fresh UI id;
        the parent reference follows the same mapping so nested spans stay connected.

        A **re-sent** producer span (same original ``spanId``) is ignored: the first ingested copy
        wins and the stored span is returned unchanged, so a retried server batch never duplicates
        a timeline row. The server emitter retries whole batches, and ids are role-scoped
        (``llm_server_*`` / ``tool_server_*``), so ignoring repeats is safe and idempotent.
        """
        candidate = Span.from_dict(span)
        original_span_id = candidate.span_id
        if original_span_id:
            existing_span_id = self._producer_spans.get(original_span_id)
            if existing_span_id is not None:
                return self.spans.get(existing_span_id, {})
        if candidate.kind == "intent_processed" and isinstance(candidate.detail, Mapping):
            self._intent_span_emitted = True
            self.record_intent(candidate.detail)
        phase = candidate.phase
        seq, step = self.allocate(phase)
        span_id: str | None = candidate.span_id or None
        if span_id is None or span_id in self.spans:
            if span_id is not None:
                span_id = self._recorder.new_span_id()
                self._span_id_map[candidate.span_id] = span_id
            else:
                span_id = None
        elif candidate.span_id:
            self._span_id_map.setdefault(candidate.span_id, candidate.span_id)
        parent_span_id = candidate.parent_span_id
        if parent_span_id is not None:
            parent_span_id = self._span_id_map.get(parent_span_id, parent_span_id)
        built = self._recorder.emit(
            seq=seq,
            phase_step=step,
            span_id=span_id,
            parent_span_id=parent_span_id,
            kind=candidate.kind,
            phase=phase,
            title=candidate.title,
            actor=candidate.actor,
            side=candidate.side,
            direction=candidate.direction,
            status=candidate.status,
            round=candidate.round,
            context_id=candidate.context_id,
            task_id=candidate.task_id,
            stage=candidate.stage,
            purpose=candidate.purpose,
            model=candidate.model,
            tokens=candidate.tokens,
            error=candidate.error,
            detail=candidate.detail,
            started_at=candidate.started_at,
            ended_at=candidate.ended_at,
            duration_ms=candidate.duration_ms,
        )
        self._producer_spans[original_span_id or built.span_id] = built.span_id
        return self._store_span(built, seq=seq, record=True)

    def _store_span(
        self,
        span: Span,
        *,
        seq: int,
        record: bool,
        broadcast_frame: bool = True,
    ) -> dict[str, object]:
        """Store one span for lookup/trace export, optionally add a transcript row and broadcast."""
        payload = span.to_dict()
        self.traces.append(payload)
        self.spans[span.span_id] = payload
        if record and self.transcript is not None:
            self.transcript.record_trace(payload, seq=seq, phase_step=span.phase_step)
        if broadcast_frame:
            self.broadcast({"type": "trace", "event": payload}, seq=seq)
        # Export from the single storage funnel: local synthetic spans (events, decisions,
        # approvals, run_started) and ingested producer spans (LLM/tool/client flow) all pass
        # here, and a re-sent producer span is filtered before it reaches this method.
        if self.langfuse_exporter is not None:
            self.langfuse_exporter(payload)
        return payload

    def record_event(self, event: Mapping[str, object]) -> dict[str, object]:
        """Record one normalized A2A event, its span and its SSE frame."""
        if self.transcript is None:
            return {}
        detail = _pure_detail(event)
        phase = infer_event_phase(event)
        pure_detail = detail.get("pure") if isinstance(detail, Mapping) else None
        if isinstance(pure_detail, Mapping) and pure_detail.get("kind") in ("negotiation", "answer"):
            # A pure hop carries no A2A-T metadata, so the generic inference cannot see that this
            # status is a negotiation question (or the forwarded echo of the answer to one).
            phase = PHASE_NEGOTIATION
        seq, step = self.allocate(phase)
        self._note_downstream(detail)
        intent_payload = detail.get("intentProcessed") if isinstance(detail, Mapping) else None
        if isinstance(intent_payload, Mapping):
            self.record_intent(intent_payload)
        entry = self.transcript.record_event(
            event,
            phase=phase,
            phase_step=step,
            seq=seq,
            detail=detail,
        )
        round_number = entry.get("round")
        if not isinstance(round_number, int) and isinstance(pure_detail, Mapping):
            # A pure hop has no ``negotiationContext``; its round travels in the sample metadata.
            value = pure_detail.get("round")
            round_number = value if isinstance(value, int) and not isinstance(value, bool) else None
        context_value = entry.get("contextId")
        # A proposal keeps the kind its performative gives it: the phase export uses it as the
        # client-side negotiation-start carrier (acceptance-report AJ), and the "message" envelope would hide
        # it among every other inbound message.
        span_kind = "propose" if entry.get("kind") == "propose" else str(event.get("kind") or "event")
        if span_kind != "propose" and isinstance(pure_detail, Mapping) and pure_detail.get("kind") == "negotiation":
            # The same span kind the A2A-T propose gets: both protocols then export the same round.
            span_kind = "propose"
        # ``wireBody`` is the raw response the On-the-wire panel shows from the transcript entry;
        # keeping it in the span would duplicate the whole frame in every trace export.
        span_detail: dict[str, object] = {
            "event": {key: value for key, value in event.items() if key != "wireBody"}
        }
        if span_kind == "propose":
            span_detail.update(
                {
                    "negotiationType": entry.get("negotiationType")
                    or (pure_negotiation_kind(pure_detail) if isinstance(pure_detail, Mapping) else None),
                    "templateUri": entry.get("templateUri"),
                    "content": entry.get("content"),
                    "hop": detail.get("hop") if isinstance(detail, Mapping) else None,
                }
            )
        span = self._recorder.emit(
            seq=seq,
            phase_step=step,
            kind=span_kind,
            phase=phase,
            title=str(entry.get("summary") or event.get("kind") or "event"),
            actor="server",
            side="server",
            direction="server->client",
            round=round_number if isinstance(round_number, int) else None,
            context_id=context_value if isinstance(context_value, str) else None,
            task_id=str(event.get("task_id") or "") or None,
            detail=span_detail,
        )
        entry["spanId"] = span.span_id
        self._store_span(span, seq=seq, record=False, broadcast_frame=False)
        self.broadcast({"type": "event", "event": entry}, seq=seq)
        if isinstance(intent_payload, Mapping):
            self._promote_intent_span(intent_payload)
        state = _string_value(event.get("state"))
        # The A2A state is the submission signal; the payload the downstream appends to its
        # localized copy is data. Read it from *any* status frame: a real EMS accepts a Create as
        # SUBMITTED but reports an accepted Modify as WORKING (A2A-T) or INPUT_REQUIRED (pure),
        # and ``parse_server_intent`` already refuses text without the Task-payload key.
        server_intent: dict[str, object] | None = None
        if _string_value(event.get("kind")) == "status":
            server_intent = parse_server_intent(event.get("text"))
            if server_intent is not None:
                self.server_intent = server_intent
        self._maybe_emit_task_created(event, server_intent)
        task_id = _string_value(event.get("task_id"))
        if task_id is not None:
            self.remote_task_id = task_id
        context_id = _string_value(event.get("context_id"))
        if context_id is not None:
            self.remote_context_id = context_id
        if state is not None and not self._is_stale_status(event):
            self.latest_task_state = state
            timestamp = _string_value(event.get("timestamp"))
            if timestamp is not None:
                self.latest_status_timestamp = timestamp
        text = _string_value(event.get("text"))
        if text is not None and is_acceptance_copy(text):
            self.acceptance_copy = text
        return entry

    def _is_stale_status(self, event: Mapping[str, object]) -> bool:
        """Return whether one status frame predates the state already applied.

        A follow-up binds the same Task and the transport replays frames buffered before the new
        run subscribed. Those older frames arrive after the new request's own statuses and would
        otherwise overwrite them (a baseline ``WORKING`` frame overwriting the negotiation's
        ``INPUT_REQUIRED``). Frames without a timestamp keep the historical arrival-order behavior.
        """
        if _string_value(event.get("kind")) != "status":
            return False
        incoming = _string_value(event.get("timestamp"))
        applied = self.latest_status_timestamp
        if incoming is None or applied is None:
            return False
        if incoming >= applied:
            return False
        state = _string_value(event.get("state"))
        if state is not None and state != self.latest_task_state:
            # A state that differs from the applied one is exactly what a stale filter must not
            # hide silently: record both clocks so a field run can tell a vendor replay from the
            # answer to the request just sent.
            _LOGGER.info(
                "ignoring stale status for run %s: state=%s timestamp=%s < applied %s",
                self.run_id,
                state,
                incoming,
                applied,
            )
        return True

    def _promote_intent_span(self, intent: Mapping[str, object]) -> None:
        """Give the pure-A2A business intent its own span.

        The downstream server attaches the structured intent to a WORKING status row, and the reduced
        Langfuse export drops status rows. Promoting it keeps one stable ``Intent processed``
        observation for both protocols (A2A-T already emits it in the client runtime).
        """
        if self._intent_span_emitted:
            return
        payload = dict(intent)
        self.emit_trace(
            kind="intent_processed",
            phase=PHASE_TASK_PROMPT,
            title="Intent processed",
            actor="server",
            side="server",
            detail={
                "mode": "pure",
                "source": payload.get("source") or "pure",
                "rawRequest": payload.get("rawRequest"),
                "normalizedText": payload.get("normalizedText"),
                "intent": payload,
                "missingFields": payload.get("missingFields"),
                "conflicts": payload.get("conflicts"),
                "warnings": payload.get("warnings"),
            },
        )
        self._intent_span_emitted = True

    def _maybe_emit_task_created(
        self,
        event: Mapping[str, object],
        server_intent: Mapping[str, object] | None = None,
    ) -> None:
        """Record the first Task creation/modification success (acceptance-report ``AN``).

        ``TASK_STATE_SUBMITTED`` is the A2A-defined success signal and works for Create and
        Modify alike; the business text is locale-dependent. The structured payload the
        downstream appends to it, when present, is carried as ``params`` so the session trace
        shows what the downstream understood instead of only the state name.
        """
        if self._task_created_emitted:
            return
        if _string_value(event.get("kind")) != "status":
            return
        if _string_value(event.get("state")) != TASK_STATE_SUBMITTED:
            return
        operation = self.run_mode if self.run_mode == RUN_MODE_MODIFY else RUN_MODE_CREATE
        # This row is derived locally from a real status; the peer never sent a "Task created"
        # message, so the span must not claim ``actor=server``.
        self.emit_trace(
            kind="task_created",
            phase=PHASE_EXECUTION,
            title="Task modified" if operation == RUN_MODE_MODIFY else "Task created",
            actor="client",
            side="client",
            direction="internal",
            context_id=_string_value(event.get("context_id")) or self.remote_context_id,
            # A bare SUBMITTED status may omit taskId; the identity learned from the Task event
            # is still the authoritative one and makes the transcript row actionable.
            task_id=_string_value(event.get("task_id")) or self.remote_task_id,
            detail={
                "operation": operation,
                "state": TASK_STATE_SUBMITTED,
                "source": "a2a-status",
                **({"params": dict(server_intent)} if server_intent is not None else {}),
            },
        )
        self._task_created_emitted = True

    def record_polled_task_state(
        self,
        *,
        task_id: str,
        context_id: str | None,
        state: str,
    ) -> None:
        """Record one local poll observation of the remote Task without publishing it.

        Polling is a backup channel: the vendor's push is authoritative and a poll can return a
        state that was already superseded. The observation therefore never reaches the session
        trace, the task snapshots or the run's broadcast state; it only refreshes the Task
        identity (a bare status event may omit ``taskId``) and the debug log.
        """
        self.remote_task_id = task_id
        if context_id:
            self.remote_context_id = context_id
        _LOGGER.debug(
            "run %s poll observed %s for task %s (not published)", self.run_id, state, task_id
        )

    def record_intent(self, detail: Mapping[str, object]) -> None:
        """Capture the business intent carried by one ``intent_processed`` trace row."""
        raw = _string_value(detail.get("rawRequest"))
        if raw is not None:
            self.raw_request = raw
        normalized = _string_value(detail.get("normalizedText"))
        if normalized is not None:
            self.normalized_request = normalized
        intent = detail.get("intent")
        if isinstance(intent, Mapping):
            self.processed_intent = {str(key): value for key, value in intent.items()}

    def record_proposal(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> None:
        """Persist one inbound proposal in the negotiation audit."""
        if self.store is None:
            return
        self.persist(
            self.store.record_negotiation_event(
                NegotiationEventRecord.new(
                    run_id=self.run_id,
                    seq=self.next_negotiation_seq(),
                    direction=NEGOTIATION_DIRECTION_INBOUND,
                    actor="server",
                    negotiation_id=propose.negotiation_id,
                    kind=propose.kind,
                    round=session.round,
                    performative=session.performative.value,
                    content={
                        "content": propose.content,
                        "templateUri": propose.template_uri,
                    },
                    protocol=self.protocol,
                )
            )
        )

    def record_decision(
        self,
        decision: NegotiationDecision,
        propose: NegotiationProposeView | None,
        *,
        session: NegotiationContext | None = None,
        decided_by: str | None = None,
    ) -> dict[str, object]:
        """Record one provider/human decision live and broadcast it with its span.

        ``decided_by`` separates an operator's answer (``human``) from an automatic provider's
        (``agent``). Deriving it from the run mode alone marks every decision in a manual/confirm
        run as human, which would hide a future machine-produced decision.
        """
        if self.transcript is None:
            return {}
        origin = (
            decided_by
            if decided_by in ("human", "agent")
            else ("human" if self.mode in (MODE_MANUAL, MODE_CONFIRM) else "agent")
        )
        phase = infer_decision_phase(decision.action)
        seq, step = self.allocate(phase)
        filled_params = _display_params(decision.filled_params)
        counter_params = _display_params(decision.counter_params)
        recorded = decision
        if filled_params != decision.filled_params or counter_params != decision.counter_params:
            # Only the evidence copy changes: the flow renders the wire text from `decision`.
            recorded = decision.model_copy(
                update={"filled_params": filled_params, "counter_params": counter_params}
            )
        entry = self.transcript.record_decision(
            recorded,
            propose=propose,
            phase=phase,
            phase_step=step,
            seq=seq,
        )
        if self.pending_answer_source:
            entry["answerSource"] = self.pending_answer_source
        # Acceptance-report `AQ`: use the engineer's answer time as the span start (the span is written after
        # the manual structurer and the grounding pass). Automatic decisions keep the default.
        answered = self._decision_answered_at
        self._decision_answered_at = None
        started_at = answered[0] if answered is not None else None
        duration_ms = round((time.perf_counter() - answered[1]) * 1000, 3) if answered is not None else None
        span = self._recorder.emit(
            seq=seq,
            phase_step=step,
            kind=decision.action,
            phase=phase,
            title=f"Decision · {decision.action}",
            actor="human" if origin == "human" else "client",
            side="client",
            direction="internal",
            status="ok",
            round=session.round if session is not None else (propose.round if propose is not None else None),
            context_id=propose.context_id if propose is not None else None,
            started_at=started_at,
            duration_ms=duration_ms,
            detail={
                "action": decision.action,
                "rationale": decision.rationale,
                "filledParams": filled_params,
                "counterProposal": decision.counter_proposal,
                "counterParams": counter_params,
                "confirmedIntent": decision.confirmed_intent,
                "feasibilitySummary": decision.feasibility_summary,
                "confirmedBy": "engineer" if origin == "human" and self.mode == MODE_CONFIRM else None,
                "decidedBy": origin,
                "answerSource": self.pending_answer_source,
            },
        )
        self.pending_answer_source = None
        entry["decidedBy"] = origin
        entry["spanId"] = span.span_id
        self._store_span(span, seq=seq, record=False, broadcast_frame=False)
        self.broadcast({"type": "event", "event": entry}, seq=seq)
        self._persist_decision(decision, propose, session, origin=origin)
        return entry

    def _persist_decision(
        self,
        decision: NegotiationDecision,
        propose: NegotiationProposeView | None,
        session: NegotiationContext | None,
        *,
        origin: str = "agent",
    ) -> None:
        """Persist one outbound decision in the negotiation audit."""
        if self.store is None:
            return
        self.persist(
            self.store.record_negotiation_event(
                NegotiationEventRecord.new(
                    run_id=self.run_id,
                    seq=self.next_negotiation_seq(),
                    direction=NEGOTIATION_DIRECTION_OUTBOUND,
                    actor="human" if origin == "human" else "client",
                    negotiation_id=(
                        propose.negotiation_id if propose is not None else (session.id if session is not None else None)
                    ),
                    kind=propose.kind if propose is not None else None,
                    round=(session.round if session is not None else (propose.round if propose is not None else None)),
                    performative=_performative_for_decision(decision.action),
                    content={
                        "action": decision.action,
                        "filledParams": _display_params(decision.filled_params),
                        "counterProposal": decision.counter_proposal,
                        "counterParams": _display_params(decision.counter_params),
                        "confirmedIntent": decision.confirmed_intent,
                        "feasibilitySummary": decision.feasibility_summary,
                        "decidedBy": origin,
                    },
                    decision_action=decision.action,
                    rationale=decision.rationale,
                    protocol=self.protocol,
                )
            )
        )

    def emit_finished(self) -> dict[str, object]:
        """Broadcast the terminal frame and record its ``done`` trace row."""
        seq, step = self.allocate(PHASE_DONE)
        span = self._recorder.emit(
            seq=seq,
            phase_step=step,
            kind="finished",
            phase=PHASE_DONE,
            title="Run finished",
            actor="system",
            side="client",
            direction="internal",
            status="error" if self.status == STATUS_FAILED else "ok",
            context_id=self.result.context_id if self.result is not None else None,
            task_id=self.result.task_id if self.result is not None else None,
            error=self.error,
            detail={
                "finalState": self.result.final_state if self.result is not None else None,
                "report": self.result.report if self.result is not None else None,
            },
        )
        self._store_span(span, seq=seq, record=True, broadcast_frame=False)
        message = self._finished_message()
        message.update(
            {
                "phase": PHASE_DONE,
                "phaseStep": step,
                "spanId": span.span_id,
                # The finished row starts when the terminal frame is built, which is what lets the
                # Done phase render a duration instead of a null one.
                "startedAt": span.started_at,
            }
        )
        self.finished_at = time.monotonic()
        return self.broadcast(message, seq=seq)

    def subscribe(self) -> tuple[list[dict[str, object]], asyncio.Queue[dict[str, object]]]:
        """Return the replay snapshot and the live queue of one new subscriber atomically."""
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            pass  # A synchronous caller has no loop; the first on-loop broadcast binds one.
        snapshot = list(self.messages)
        if self.activity is not None:
            # Wait-state frames are not in the replay buffer; hand the current one to the late
            # subscriber so a page opened mid-wait still shows what the run is waiting for.
            snapshot.append({"type": "activity", "runId": self.run_id, "activity": self.activity})
        queue: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        self.subscribers.add(queue)
        return snapshot, queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, object]]) -> None:
        """Remove one SSE subscriber queue."""
        self.subscribers.discard(queue)

    def finished(self) -> bool:
        """Whether the run reached a terminal status."""
        return self.status != STATUS_RUNNING

    def _finished_message(self) -> dict[str, object]:
        """Build the terminal SSE message of this run."""
        return {
            "type": "finished",
            "runId": self.run_id,
            "conversationId": self.conversation_id,
            "traceId": self.trace_id,
            "workflowRootSpanId": self.workflow_root_span_id or None,
            "chainId": self.chain_id,
            "parentRunId": self.parent_run_id or None,
            "status": self.status,
            "finalState": self.result.final_state if self.result is not None else None,
            "report": self.result.report if self.result is not None else None,
            "error": self.error,
            "traceJson": f"/api/runs/{self.run_id}/trace.json",
            "langfuse": self.langfuse,
        }

    def _note_downstream(self, detail: Mapping[str, object] | None) -> None:
        """Remember the downstream Task identity the server reports for this run.

        A run may forward one request to another A2A server. That far-side
        Task/context is a different hop from the one this run owns, so it is recorded next to
        ``result.task_id``/``context_id`` instead of replacing them.
        """
        if not isinstance(detail, Mapping):
            return
        pure = detail.get("pure")
        if not isinstance(pure, Mapping):
            return
        task_id = _string_value(pure.get("downstreamTaskId"))
        context_id = _string_value(pure.get("downstreamContextId"))
        hop = _string_value(pure.get("downstreamHop"))
        if task_id:
            self.downstream_task_id = task_id
        if context_id:
            self.downstream_context_id = context_id
        if hop:
            self.downstream_hop = hop

    def snapshot(self) -> dict[str, object]:
        """Return the JSON status/result/transcript document of this run."""
        transcript = self.transcript.to_dict() if self.transcript is not None else None
        return {
            "runId": self.run_id,
            "conversationId": self.conversation_id,
            "traceId": self.trace_id,
            "workflowRootSpanId": self.workflow_root_span_id or None,
            "chainId": self.chain_id,
            "parentRunId": self.parent_run_id or None,
            "externalConversationId": self.external_conversation_id,
            "userId": self.user_id,
            "idempotencyKey": self.idempotency_key,
            "scenario": self.scenario,
            "mode": self.mode,
            "protocol": self.protocol,
            "transport": self.transport,
            "discovery": self.discovery,
            "intentMode": self.intent_mode,
            "runMode": self.run_mode,
            "targetTaskId": self.target_task_id,
            "targetContextId": self.target_context_id,
            "targetServerTaskId": self.target_server_task_id,
            "targetServerContextId": self.target_server_context_id,
            "rawRequest": self.raw_request,
            "normalizedRequest": self.normalized_request,
            "intent": self.processed_intent,
            "serverIntent": self.server_intent,
            "status": self.status,
            "detached": self.detached,
            "pendingDecision": self.pending_decision,
            "pendingIntent": self.pending_intent,
            # A recovered long-running run carries a synthetic incomplete seed result; only a
            # finished run exposes a final state to the page and the API.
            "finalState": (
                self.result.final_state if self.result is not None and self.status != STATUS_RUNNING else None
            ),
            "contextId": self.result.context_id if self.result is not None else None,
            "taskId": self.result.task_id if self.result is not None else None,
            "downstreamTaskId": self.downstream_task_id,
            "downstreamContextId": self.downstream_context_id,
            "downstreamHop": self.downstream_hop,
            "report": self.result.report if self.result is not None else None,
            "error": self.error,
            "transcriptError": self.transcript_error,
            "seq": self._seq,
            "traceCount": len(self.traces),
            "langfuse": self.langfuse,
            "source": dict(self.source),
            "transcript": transcript,
        }


def _activity_text(value: object) -> str:
    """Return one narrow string field of an activity payload, empty when absent."""
    return value if isinstance(value, str) else ""


def _now_iso() -> str:
    """Return the current UTC time in ISO 8601 form."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _pure_detail(event: Mapping[str, object]) -> dict[str, object] | None:
    """Return the pure-mode hop detail of one event, or ``None`` for A2A-T events."""
    metadata = event.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    pure = metadata.get("pure")
    hop = metadata.get("hop")
    tool_name = metadata.get("toolName")
    if not isinstance(pure, Mapping) and not isinstance(hop, str) and not isinstance(tool_name, str):
        return None
    detail: dict[str, object] = {}
    if isinstance(hop, str) and hop:
        detail["hop"] = hop
    if isinstance(pure, Mapping):
        detail["pure"] = dict(pure)
    if isinstance(tool_name, str) and tool_name:
        detail["toolName"] = tool_name
    intent = metadata.get("intentProcessed")
    if isinstance(intent, Mapping):
        detail["intentProcessed"] = {str(key): value for key, value in intent.items()}
    return detail or None


def _string_value(value: object) -> str | None:
    """Return a non-empty string value, ``None`` otherwise."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _display_params(params: Mapping[str, object] | None) -> dict[str, object] | None:
    """Return the recorded copy of one params map with back-to-back target segments separated.

    The decision itself is not touched: the wire text is rendered from it unchanged, and only the
    evidence copy is repaired (yellow-zone run 4cda9eab recorded ``{...}{day2,...}`` as one value).
    """
    if not params:
        return None
    return {
        key: (
            join_adjacent_segments(value)
            if key == "guaranteedThroughputTarget" and isinstance(value, str)
            else value
        )
        for key, value in params.items()
    }


def _performative_for_decision(action: str) -> str:
    """Map one decision action to its Negotiation-T performative name."""
    return {
        "accept": "ACCEPT",
        "counter": "PROPOSE",
        "reject": "REJECT",
        "abort": "ABORT",
    }.get(action, action.upper())
