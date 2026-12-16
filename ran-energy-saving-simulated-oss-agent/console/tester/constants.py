"""Constants shared by the tester batch service and its helper modules."""

from __future__ import annotations

from typing import Final

from data_model.run_constants import (
    FINAL_STATE_DECISION_UNGROUNDED,
    FINAL_STATE_INPUT_INVALID,
    FINAL_STATE_INTENT_NOT_CONFIRMED,
    TASK_STATE_SUBMITTED,
)

#: Delay after a run finishes before its Langfuse columns are fetched (OTel ingestion lag). The
#: background prefetch and an export taken right after the batch both wait this window; it is
#: longer than ``TRACE_SETTLE_SECONDS``, so the first fetch is normally already settled.
TRACE_PREFETCH_DELAY_SECONDS: Final[float] = 20.0
#: A fetch taken earlier than this after the run finished may miss late spans: it is cached but
#: marked unsettled, so the next export refetches it.
TRACE_SETTLE_SECONDS: Final[float] = 15.0
#: Concurrent background Langfuse prefetches of one tester process.
TRACE_PREFETCH_WORKERS: Final[int] = 2

#: Every stage the console can run, in execution order.
ALL_STAGES: Final[tuple[str, ...]] = (
    "intent",
    "task_t",
    "validate",
    "send",
    "negotiate",
    "accepted",
    "working",
    "final",
)

#: Stages an ad-hoc request can stop at: the runtime chain the tester observes. The SDK stages
#: (intent/task_t/validate) belong to a corpus case's own expectations, so they are not offered
#: for a scratch request, which has no case document to judge.
RUNTIME_STAGES: Final[tuple[str, ...]] = ("send", "negotiate", "accepted", "working", "final")

#: Stage status used by ``working`` when the Task never left ``SUBMITTED``: yellow, not red.
STAGE_WAITING: Final[str] = "waiting"
#: Stage status for a deviation the client did not cause: the case is not contradicted, but the
#: observation is not the recorded one either, so a human must confirm it.
STAGE_WARNING: Final[str] = "warning"
#: Stage status used when the case expects no send, so the stage cannot be judged.
STAGE_SKIPPED: Final[str] = "skipped"

#: Batch / item states.
BATCH_DRAFT: Final[str] = "draft"
BATCH_RUNNING: Final[str] = "running"
BATCH_FINISHED: Final[str] = "finished"
BATCH_CANCELLED: Final[str] = "cancelled"

CASE_PENDING: Final[str] = "pending"
CASE_RUNNING: Final[str] = "running"
CASE_PASSED: Final[str] = "passed"
CASE_FAILED: Final[str] = "failed"
CASE_CANCELLED: Final[str] = "cancelled"
CASE_ERROR: Final[str] = "error"
#: At least one stage is ``waiting`` but none failed: the request is not proven either way.
CASE_PARTIAL: Final[str] = "partial"

#: How many items one batch runs at the same time unless the operator asks for more. One keeps
#: the historical sequential behaviour, including its single ``current_index``.
DEFAULT_CONCURRENCY: Final[int] = 1

#: Hard ceiling of a batch's concurrency. The process does not model an environment's real
#: capacity; the operator raises the value when they hold an exclusive environment and lowers it
#: again when the EMS reports a task-quota or conflict error.
MAX_CONCURRENCY: Final[int] = 32

#: How many times the whole batch repeats unless the operator asks for more. One runs the batch
#: exactly once, which is the historical behaviour.
DEFAULT_ROUNDS: Final[int] = 1

#: Hard ceiling of a batch's rounds. Each round is an independent pass (new runs, new Tasks), so
#: the value is a deliberate operator choice, not an environment property.
MAX_ROUNDS: Final[int] = 8


#: Persisted batch schema; v1-v4 batches are still readable and load with the live defaults.
SCHEMA: Final[str] = "tester-report/v5"
SCHEMA_V1: Final[str] = "tester-report/v1"
SCHEMA_V2: Final[str] = "tester-report/v2"
SCHEMA_V3: Final[str] = "tester-report/v3"
SCHEMA_V4: Final[str] = "tester-report/v4"
_SCHEMAS: Final[frozenset[str]] = frozenset({SCHEMA, SCHEMA_V4, SCHEMA_V3, SCHEMA_V2, SCHEMA_V1})

#: Task states that end the item in red.
_FAILED_TASK_STATES: Final[frozenset[str]] = frozenset(
    {"TASK_STATE_FAILED", "TASK_STATE_REJECTED", "TASK_STATE_CANCELED"}
)
#: The A2A state a pure Task reports once the downstream server accepted the Create. It is also the
#: only non-terminal state a pure Modify can continue: ``COMPLETED`` rejects the continuation and
#: ``INPUT_REQUIRED`` would route the Modify text as an answer to the pending question.
TASK_STATE_WORKING: Final[str] = "TASK_STATE_WORKING"
#: Task states that prove the Task moved past SUBMITTED.
_WORKING_TASK_STATES: Final[frozenset[str]] = frozenset(
    {TASK_STATE_WORKING, "TASK_STATE_COMPLETED"}
)
#: Task states that prove the downstream accepted the Create/Modify request. A2A-T reports
#: :data:`TASK_STATE_SUBMITTED` (the machine-readable success signal); pure A2A starts its outer
#: Task at ``TASK_STATE_WORKING``. ``INPUT_REQUIRED`` is not acceptance: the negotiation is still
#: in progress, so the item keeps observing.
_ACCEPTED_TASK_STATES: Final[frozenset[str]] = frozenset(
    {TASK_STATE_SUBMITTED}
) | _WORKING_TASK_STATES

#: Client outcomes that prove the request ended before any Task was sent.
_PRE_SEND_TERMINAL_STATES: Final[frozenset[str]] = frozenset(
    {
        FINAL_STATE_INPUT_INVALID,
        FINAL_STATE_DECISION_UNGROUNDED,
        FINAL_STATE_INTENT_NOT_CONFIRMED,
    }
)

#: Prefix of the reason the client flow records when the vendor answered with an ``INPUT_REQUIRED``
#: that carried no question. ``ossagent.a2a.a2at_client.flow.pure_client_flow`` owns the full sentence; the marker is
#: kept narrow so no client-side reason can match it by accident. It stays Chinese on purpose:
#: detection works on the raw protocol error, which is evidence and is never translated (D10).
_VENDOR_DEFECT_MARKER: Final[str] = "EMS 侧 bug"

#: Scenario used to seed a Modify target task; it is a complete request that creates a task.
BASELINE_SCENARIO: Final[str] = "night"

#: Region placeholder of the baseline request; ``_baseline_request`` replaces it with the region
#: the configured EMS actually serves.
BASELINE_REGION: Final[str] = "A2ATestRegion"

#: One-day rate plan of the shared fallback baseline: the Task-T the testers use as the manual
#: baseline (``00:00-07:00 2Mbps``, ``07:00-18:00 10Mbps``, ``18:00-24:00 20Mbps``). It is a
#: complete Create the vendor accepts without a pre-task negotiation, so baselines reuse it instead
#: of inventing a per-site plan. The plan is written in prose rather than an explicit
#: ``{HH:MM-HH:MM,NMbps}`` list. Every Modify case ships its own
#: ``baseline.request`` (see console/tester/corpus/AGENTS.md); this plan is the fallback.
BASELINE_SCHEDULE: Final[str] = (
    "guarantee 2Mbps from 00:00 to 07:00, 10Mbps from 07:00 to 18:00 "
    "and 20Mbps from 18:00 to 24:00"
)

#: Fallback baseline request used when a Modify case declares no ``baseline.request``.
BASELINE_REQUEST: Final[str] = (
    f"Create an energy saving task for {BASELINE_REGION}: {BASELINE_SCHEDULE}."
)

#: Polling interval of the batch runner.
_POLL_SECONDS: Final[float] = 0.2

#: Default observation window of the ``working`` stage when the batch does not override it.
DEFAULT_WORKING_TIMEOUT_SECONDS: Final[float] = 60.0

#: Grace after a stop-after stage before the run is cancelled.
_CANCEL_GRACE_SECONDS: Final[float] = 1.0


__all__ = [
    "ALL_STAGES",
    "BASELINE_REGION",
    "BASELINE_REQUEST",
    "BASELINE_SCENARIO",
    "BASELINE_SCHEDULE",
    "BATCH_CANCELLED",
    "BATCH_DRAFT",
    "BATCH_FINISHED",
    "BATCH_RUNNING",
    "CASE_CANCELLED",
    "CASE_ERROR",
    "CASE_FAILED",
    "CASE_PARTIAL",
    "CASE_PASSED",
    "CASE_PENDING",
    "CASE_RUNNING",
    "DEFAULT_CONCURRENCY",
    "DEFAULT_ROUNDS",
    "DEFAULT_WORKING_TIMEOUT_SECONDS",
    "MAX_CONCURRENCY",
    "MAX_ROUNDS",
    "RUNTIME_STAGES",
    "SCHEMA",
    "SCHEMA_V1",
    "SCHEMA_V2",
    "SCHEMA_V3",
    "SCHEMA_V4",
    "STAGE_SKIPPED",
    "STAGE_WAITING",
    "STAGE_WARNING",
    "TASK_STATE_WORKING",
    "TRACE_PREFETCH_DELAY_SECONDS",
    "TRACE_PREFETCH_WORKERS",
    "TRACE_SETTLE_SECONDS",
    "_ACCEPTED_TASK_STATES",
    "_CANCEL_GRACE_SECONDS",
    "_FAILED_TASK_STATES",
    "_POLL_SECONDS",
    "_PRE_SEND_TERMINAL_STATES",
    "_SCHEMAS",
    "_VENDOR_DEFECT_MARKER",
    "_WORKING_TASK_STATES",
]
