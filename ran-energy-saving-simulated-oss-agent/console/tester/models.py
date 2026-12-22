"""Data models of the tester batches and their persisted loaders."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field

from ossagent.run import RunState
from data_model.run_constants import FINAL_STATE_INCOMPLETE, LANGUAGE_ZH

from console.tester.corpus.catalog import PROTOCOL_A2A
from console.tester.corpus.compare import flatten_intent, flatten_task_t
from console.tester.corpus.runner import STAGE_ERROR
from console.tester.common import _now_iso
from console.tester.constants import (
    BATCH_DRAFT,
    CASE_PENDING,
    DEFAULT_CONCURRENCY,
    DEFAULT_ROUNDS,
    _VENDOR_DEFECT_MARKER,
    _WORKING_TASK_STATES,
)
from console.tester.export_view import intent_structure, verdict_reason
from console.tester.messages import TesterMessages
from console.tester.verdicts import _observed_gate_verdict

@dataclass
class StageResult:
    """Result of one stage of one item."""

    stage: str
    status: str
    message: str = ""
    expected: object = None
    actual: object = None
    diffs: list[dict[str, object]] = field(default_factory=list)
    duration_ms: int = 0
    #: Structured evidence of the stage (for a validation, the SDK code and per-slot errors).
    detail: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-friendly representation.

        A ``task_t`` stage also carries its two prompts split into ``## Heading`` sections, so the
        tester can show one comparison row per section instead of two whole prompts.
        """
        data: dict[str, object] = {
            "stage": self.stage,
            "status": self.status,
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
            "diffs": self.diffs,
            "durationMs": self.duration_ms,
        }
        if self.detail:
            data["detail"] = self.detail
        if (
            self.stage == "task_t"
            and isinstance(self.expected, str)
            and isinstance(self.actual, str)
        ):
            data["sections"] = [
                row.to_dict() for row in flatten_task_t(self.expected, self.actual)
            ]
        return data


@dataclass
class CaseItem:
    """One runnable ``(case, protocol)`` pair."""

    case_id: int
    name: str
    protocol: str
    #: One-based repetition of the batch this item belongs to (``1`` for a single-round batch).
    round_index: int = 1
    status: str = CASE_PENDING
    stages: dict[str, StageResult] = field(default_factory=dict)
    run_id: str | None = None
    duration_ms: int | None = None
    tokens: dict[str, object] = field(default_factory=dict)
    error: str | None = None
    baseline: dict[str, object] | None = None
    #: Ad-hoc only: the operator's request text.
    scratch: str | None = None
    #: Ad-hoc only: case-level decision conditions handed to the client agent.
    client_conditions: str = ""
    #: Previous executions of this item (a rerun appends before it resets the row).
    attempts: list[dict[str, object]] = field(default_factory=list)
    #: Vendor-facing trace id of the run (``run.trace_id``, 32 lowercase hex digits).
    trace_id: str = ""
    #: Clickable trace URL of the run, empty when observability is off or unresolved.
    langfuse_url: str = ""
    #: Trace export backend of the run (``langsmith`` or ``langfuse``); empty for an older row.
    trace_backend: str = ""
    #: Why the trace backend rejected the run's export (project suspended, bad key), empty when
    #: healthy.
    langfuse_warning: str = ""
    #: OTel trace id used to fetch this run's observations (``run.langfuse["traceId"]``),
    #: distinct from the vendor-facing :attr:`trace_id` in the first report column.
    langfuse_trace_id: str = ""
    #: Corpus 11-key structured intent extracted by the tester's SDK ``intent`` stage.
    intent: dict[str, object] | None = None
    #: Structured Task payload the downstream returned with ``TASK_STATE_SUBMITTED``: the
    #: downstream's own reading of the Task-T, and the oracle the arbitration sheet compares with.
    server_intent: dict[str, object] | None = None
    #: Raw/normalized operator request and how the intent was produced.
    intent_meta: dict[str, object] = field(default_factory=dict)
    #: Case metadata and expectations frozen when the item was collected.
    refs: dict[str, object] = field(default_factory=dict)
    #: Reference-workbook answer object.
    answer: dict[str, object] | None = None
    #: The operator's original request this item's run executes. A blocked case's replacement is a
    #: correction inside the same run, so it never replaces this text.
    run_request: str = ""
    #: The interception the case expects before its follow-up request (``blocked_followup``).
    interception: dict[str, object] | None = None
    #: Set by an operator cancelling this item alone. Transient: never persisted, and reset by a
    #: rerun. The item's outcome is the persisted ``status`` once it unwinds.
    cancel_requested: bool = False
    #: Decision-quality appendix of an agent-authored negotiation (either protocol; P2). It never
    #: changes ``status``: the EMS acceptance verdict stays authoritative.
    client_quality: dict[str, object] | None = None
    #: Final-intent verdict (P3): structured exact/normalized, or the model judge's reading of a
    #: residual. Annotation only — the ``intent`` stage status stays the dimension verdict.
    intent_verdict: dict[str, object] | None = None
    #: A residual intent that no judge could decide is not green: it needs human review and makes
    #: the item ``partial`` instead of ``passed``.
    needs_review: bool = False

    def intent_comparison(
        self, messages: TesterMessages | None = None
    ) -> list[dict[str, object]]:
        """Return the flattened expected-vs-server intent rows, empty when one side is absent."""
        expected = self.refs.get("expectedIntent")
        if not isinstance(expected, Mapping) or not isinstance(self.server_intent, Mapping):
            return []
        return [
            row.to_dict()
            for row in flatten_intent(expected, self.server_intent, messages=messages)
        ]

    def intent_structure(self, messages: TesterMessages | None = None) -> dict[str, object]:
        """Return the semantic/structural verdict of the expected-vs-server intent pair."""
        expected = self.refs.get("expectedIntent")
        return intent_structure(
            expected if isinstance(expected, Mapping) else None,
            self.server_intent,
            messages,
        )

    def client_interception(self) -> dict[str, object]:
        """Return whether the client gate blocked this item and whether the case expected it.

        ``observed`` is read from the run's ``task_validation`` evidence (or the SDK-only
        ``validate`` stage); ``expected`` is the *original* case's A2A-T validation verdict. A
        blocked original with a replacement request therefore counts as a hit, not as a block of
        the dispatched replacement.
        """
        if self.protocol == PROTOCOL_A2A:
            return {"observed": "not_applicable", "compare": "not_applicable"}
        observed = _observed_gate_verdict(self)
        expected = self.refs.get("validateExpected")
        if not observed:
            return {"observed": "not_executed", "compare": "not_executed"}
        blocked = observed == "blocked"
        if expected is None:
            compare = "undefined"
        elif expected == "blocked":
            compare = "hit" if blocked else "miss"
        else:
            compare = "false_block" if blocked else "hit"
        return {"observed": "blocked" if blocked else "passed", "compare": compare}

    def to_dict(self, messages: TesterMessages | None = None) -> dict[str, object]:
        """Return the JSON-friendly representation.

        ``messages`` is the batch's message set: the verdict reason is rendered in the language the
        batch was created in, not the process language (D9).
        """
        item: dict[str, object] = {
            "caseId": self.case_id,
            "name": self.name,
            "protocol": self.protocol,
            "round": self.round_index,
            "status": self.status,
            "stages": {stage: result.to_dict() for stage, result in self.stages.items()},
            "runId": self.run_id,
            "durationMs": self.duration_ms,
            "tokens": dict(self.tokens),
            "error": self.error,
            "baseline": self.baseline,
            "scratch": self.scratch,
            "clientConditions": self.client_conditions,
            "attempts": [dict(attempt) for attempt in self.attempts],
            "traceId": self.trace_id,
            "langfuseUrl": self.langfuse_url,
            "traceBackend": self.trace_backend,
            "langfuseWarning": self.langfuse_warning,
            "langfuseTraceId": self.langfuse_trace_id,
            "intent": self.intent,
            "serverIntent": self.server_intent,
            "intentCompare": self.intent_comparison(messages),
            "intentStructure": self.intent_structure(messages),
            "intentMeta": dict(self.intent_meta),
            "refs": dict(self.refs),
            "answer": self.answer,
            "interception": self.interception,
            "clientInterception": self.client_interception(),
            "clientQuality": self.client_quality,
            "intentVerdict": self.intent_verdict,
            "needsReview": self.needs_review,
        }
        item["verdictReason"] = verdict_reason(item, messages=messages)
        return item


@dataclass
class _Batch:
    """Mutable state of one tester batch."""

    batch_id: str
    case_ids: list[int]
    protocols: list[str]
    stop_after: str
    timeout_seconds: float | None
    items: list[CaseItem]
    #: Cases dropped because a paired batch cannot compare them (a blocked case sends a different
    #: request on each protocol side). They are reported instead of silently disappearing.
    excluded_case_ids: list[int] = field(default_factory=list)
    working_timeout_seconds: float | None = None
    #: Shared negotiation principles frozen when the batch is created (P1 fills these).
    principles_version: str = ""
    principles_text: str = ""
    #: Operator-entered EMS version label; report-only, never used for judging.
    ems_version: str = ""
    #: Keep every Task this batch created alive after its item ends. Off by default: a finished
    #: tester item releases its remote Task so a long acceptance run does not exhaust the EMS quota.
    keep_tasks: bool = False
    #: How many items may run at once (``1`` = the historical sequential loop).
    concurrency: int = DEFAULT_CONCURRENCY
    #: How many times the whole item set repeats (``1`` = the historical single pass).
    rounds: int = DEFAULT_ROUNDS
    #: The round currently executing, kept for the progress line (``1`` before/after a run).
    current_round: int = 1
    #: Concurrency the currently executing items actually use. A single-item rerun forces ``1``
    #: even on a batch configured for more, so the SDK stage keeps its exclusive client.
    active_concurrency: int = 1
    transport: str = "sse"
    discovery: str = "direct"
    #: Process language the batch was created in. Its messages and export stay in this language
    #: even when the batch is opened after the process restarted with another language (D9).
    language: str = LANGUAGE_ZH
    owner_id: str = ""
    #: HTTP origin of the browser that created the batch: anonymous cookie, source address and
    #: user agent. The status page shows it to answer "whose run is holding the quota".
    owner_source: dict[str, object] = field(default_factory=dict)
    status: str = BATCH_DRAFT
    created_at: str = field(default_factory=_now_iso)
    started_at: str | None = None
    finished_at: str | None = None
    current_index: int | None = None
    #: Items executing right now, in start order. Maintained by both execution paths so
    #: cancellation has one implementation and the UI can show every running row. The main pass
    #: and the rerun queue both contribute to it.
    active_indices: list[int] = field(default_factory=list)
    #: Item indices waiting to be re-executed. A rerun may be queued while the main pass still
    #: runs; it shares the batch's slot pool, so it starts at the next free slot.
    rerun_queue: deque[int] = field(default_factory=deque)
    #: Indices whose previous remote Task is being released before they join ``rerun_queue``;
    #: keeps a double click from queueing the same item twice.
    rerun_pending: set[int] = field(default_factory=set)
    #: True while the rerun drainer owns work.
    rerun_active: bool = False
    #: True while the main pass (the selected item list) is executing.
    main_active: bool = False
    #: Per-batch slot pool shared by the main pass and the rerun queue (size = concurrency).
    slots: asyncio.Semaphore | None = field(default=None, repr=False)
    cancel_requested: bool = False
    error: str | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    #: The rerun drainer task; separate from ``task`` so both lanes can coexist.
    rerun_task: asyncio.Task[None] | None = field(default=None, repr=False)


def _stops_on_a_vendor_defect(error: str | None) -> bool:
    """Return whether one run error says the vendor broke the exchange."""
    return isinstance(error, str) and error.lstrip().startswith(_VENDOR_DEFECT_MARKER)


def _final_state_unpushed(run: RunState, actual_final: object) -> bool:
    """Return whether the only deviation is a terminal state the vendor never pushed."""
    if actual_final != FINAL_STATE_INCOMPLETE:
        return False
    if run.acceptance_copy is None or run.latest_task_state not in _WORKING_TASK_STATES:
        return False
    final_error = run.result.error if run.result is not None else None
    return not final_error


def _load_stages(raw: object) -> dict[str, StageResult]:
    """Restore the persisted stage results of one item (v1 batches have none)."""
    if not isinstance(raw, Mapping):
        return {}
    stages: dict[str, StageResult] = {}
    for name, value in raw.items():
        if not isinstance(value, Mapping):
            continue
        raw_diffs = value.get("diffs")
        raw_detail = value.get("detail")
        stages[str(name)] = StageResult(
            stage=str(value.get("stage") or name),
            status=str(value.get("status") or STAGE_ERROR),
            message=str(value.get("message") or ""),
            expected=value.get("expected"),
            actual=value.get("actual"),
            diffs=[
                dict(diff) for diff in raw_diffs if isinstance(diff, Mapping)
            ]
            if isinstance(raw_diffs, list)
            else [],
            duration_ms=int(value.get("durationMs") or 0),
            detail=dict(raw_detail) if isinstance(raw_detail, Mapping) else None,
        )
    return stages


def _load_attempts(raw: object) -> list[dict[str, object]]:
    """Restore the previous attempts of one item."""
    if not isinstance(raw, list):
        return []
    return [dict(attempt) for attempt in raw if isinstance(attempt, Mapping)]


def _optional_mapping(raw: object) -> dict[str, object] | None:
    """Restore an optional JSON object persisted in a batch document."""
    return _mapping_or_empty(raw) if isinstance(raw, Mapping) else None


def _mapping_or_empty(raw: object) -> dict[str, object]:
    """Restore a JSON object, empty when the batch predates the field."""
    return {str(key): value for key, value in raw.items()} if isinstance(raw, Mapping) else {}


__all__ = [
    "CaseItem",
    "StageResult",
    "_Batch",
    "_final_state_unpushed",
    "_load_attempts",
    "_load_stages",
    "_mapping_or_empty",
    "_optional_mapping",
    "_stops_on_a_vendor_defect",
]
