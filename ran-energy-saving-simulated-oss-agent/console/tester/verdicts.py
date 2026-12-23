"""Verdict and evidence helpers of the tester case runner."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from ossagent.run import RunState
from infra.config import DISCOVERY_EMS
from data_model.run_constants import PROTOCOL_A2A_T as RUNTIME_A2A_T
from data_model.run_constants import PROTOCOL_A2A_T, TASK_STATE_SUBMITTED

from console.tester.corpus.followup import followup_allowed
from console.tester.corpus.runner import STAGE_RECORDED
from console.tester.constants import (
    BASELINE_REGION,
    BASELINE_REQUEST,
    CASE_CANCELLED,
    TASK_STATE_WORKING,
    _ACCEPTED_TASK_STATES,
    _WORKING_TASK_STATES,
)
from console.tester.messages import TesterMessages

if TYPE_CHECKING:
    from console.tester.models import CaseItem, StageResult

def _baseline_request(case: Mapping[str, Any] | None = None) -> str:
    """Return the Create request paired with one Modify case.

    Every Modify case ships a ``baseline.request``: the manual-acceptance Create Task-T for
    ``A2ATestRegion`` (three day segments, no outage), which the vendor accepts without opening a
    negotiation (see console/tester/corpus/AGENTS.md). This function returns it. A case without one falls
    back to the shared fixture below, which keeps the previous behaviour for hand-written rows.

    The demo's ``Region A`` placeholder is not a served region: the real EMS answers it with an
    information negotiation. A Modify baseline must therefore name the configured
    ``A2AT_SAMPLE_EMS_REGION``.
    """
    override = _case_baseline_request(case)
    if override is not None:
        return override
    region = os.environ.get("A2AT_SAMPLE_EMS_REGION", "").strip()
    if not region:
        try:
            from infra.config import load_config

            region = (load_config().ems_region or "").strip()
        except Exception:  # noqa: BLE001 - the baseline falls back to the test region
            region = ""
    region = region or BASELINE_REGION
    return BASELINE_REQUEST.replace(BASELINE_REGION, region)


def _case_baseline_request(case: Mapping[str, Any] | None) -> str | None:
    """Return a case's own ``baseline.request``, when it overrides the shared fixture."""
    if not isinstance(case, Mapping):
        return None
    block = case.get("baseline")
    if not isinstance(block, Mapping):
        return None
    request = block.get("request")
    return request.strip() if isinstance(request, str) and request.strip() else None


def _baseline_accepted_states(protocol: str, discovery: str = "") -> frozenset[str]:
    """Return the states a Modify can continue from, for one protocol and hop.

    ``COMPLETED`` is excluded on purpose even though it is an acceptance signal for a Create:
    the A2A layer rejects a message addressed to a terminal Task. A direct hop sees the vendor
    Task itself, so the vendor's ``SUBMITTED`` already means "accepted and continuable"; the
    local hop sees the OSS Agent's outer Task, which is ``WORKING`` from the first acknowledgement.
    """
    if protocol == RUNTIME_A2A_T or discovery == DISCOVERY_EMS:
        return frozenset({TASK_STATE_SUBMITTED, TASK_STATE_WORKING})
    return frozenset({TASK_STATE_WORKING})


def _negotiation_ended_by_acceptance(run: RunState) -> bool:
    """Return whether the Task already exists, so the vendor cannot ask another question.

    ``INPUT_REQUIRED`` is a question still in flight and keeps the wait alive; every accepted
    state means the create was answered, so any expected round can no longer arrive.
    """
    return run.latest_task_state in _ACCEPTED_TASK_STATES and bool(
        run.remote_task_id or run.remote_context_id
    )


def _requires_acceptance_evidence(run: RunState) -> bool:
    """Return whether a bare Task state cannot prove that the request was accepted.

    A direct vendor EMS reports :data:`TASK_STATE_SUBMITTED` without the success copy its contract
    requires and then cancels the Task when it refuses the request -- a vendor-side defect we
    tolerate by waiting for the copy. Our own RAN Agent answers the same state as its final
    acceptance and ships no copy, so only the vendor hop is held to it.
    """
    return run.discovery == DISCOVERY_EMS and run.protocol == RUNTIME_A2A_T


def _acceptance_evidence(run: RunState, state: str | None) -> str:
    """Return the evidence that proves the downstream accepted the request.

    ``state`` means the Task moved past the acknowledgement (``WORKING`` / ``COMPLETED``);
    ``intent`` is the structured Task payload the vendor ships with its success copy; ``copy`` is
    that copy without a payload. An empty string means nothing but the acknowledgement was seen.
    """
    if state in _WORKING_TASK_STATES:
        return "state"
    if state != TASK_STATE_SUBMITTED:
        return ""
    if run.server_intent is not None:
        return "intent"
    if run.acceptance_copy is not None:
        return "copy"
    return ""


def _baseline_continuable(
    run: RunState,
    protocol: str,
    discovery: str,
    state: str | None,
) -> bool:
    """Return whether one baseline run has a Task a Modify can really continue.

    On the local hop the outer Task reports ``WORKING`` as soon as the OSS Agent acknowledges
    it, before the downstream Create is sent. A downstream failure (the field's HTTP 500
    ``Running task limit reached``) then leaves a non-existent Task behind. The outer↔inner
    binding is the evidence that the downstream actually accepted the Create.

    The vendor hop has the same gap from the other side: when the vendor reports ``SUBMITTED``
    without the success copy its contract requires, the Create may still be cancelled. Continuing
    such a Task makes the Modify fail for a reason the item cannot explain, so the baseline waits
    for the same acceptance evidence as the ``accepted`` stage. That is robustness against a
    vendor defect, not a change of our own contract.

    A pure request on the direct hop addresses the A2A server directly; that server owns the
    Task, so there is no downstream binding to wait for. A proxy topology still surfaces its
    downstream failure through ``run.error``, which the caller checks separately.
    """
    if not run.remote_task_id or not run.remote_context_id:
        return False
    if state not in _baseline_accepted_states(protocol, discovery):
        return False
    if discovery == DISCOVERY_EMS and not _acceptance_evidence(run, state):
        return False
    return True


def _last_failed_status_text(run: RunState) -> str | None:
    """Return the latest non-empty status text of one baseline run.

    The status message carries the downstream reason ("Running task limit reached") that the
    outer Task state alone hides.
    """
    if run.result is None:
        return None
    for event in reversed(run.result.events):
        if event.get("kind") != "status":
            continue
        text = event.get("text")
        if isinstance(text, str) and text.strip():
            return text.strip()
    return None


def _baseline_failure_message(
    protocol: str,
    state: str | None,
    discovery: str = "",
    messages: TesterMessages | None = None,
) -> str:
    """Explain why the paired Create cannot be continued by a Modify."""
    if messages is None:
        messages = TesterMessages()
    state_text = state or messages.get("baseline_state_unknown")
    if protocol == RUNTIME_A2A_T or discovery == DISCOVERY_EMS:
        if state == "TASK_STATE_INPUT_REQUIRED":
            return messages.get("baseline_modify_input_required")
        if state == TASK_STATE_SUBMITTED and discovery == DISCOVERY_EMS:
            return messages.get("baseline_modify_unproven")
        return messages.get("baseline_modify_not_continuable", state=state_text)
    return messages.get("baseline_pure_not_working", state=state_text)


def _negotiation_expected(case: Mapping[str, Any], protocol: str) -> bool:
    """Return whether the case expects a negotiation round on one protocol."""
    expect = case.get("expect")
    protocols = expect.get("protocols") if isinstance(expect, Mapping) else None
    block = protocols.get(protocol) if isinstance(protocols, Mapping) else None
    negotiation = block.get("negotiation") if isinstance(block, Mapping) else None
    return bool(isinstance(negotiation, Mapping) and negotiation.get("expected"))


def _observed_proposal(proposal: object, index: int) -> dict[str, object]:
    """Render one inbound proposal as the observed side of the message comparison."""
    round_number = getattr(proposal, "round", None)
    return {
        "round": (
            round_number
            if isinstance(round_number, int) and round_number > 0
            else index + 1
        ),
        "kind": str(getattr(proposal, "kind", "") or ""),
        "content": str(getattr(proposal, "content", "") or ""),
    }


def _message_diffs(match: object) -> list[dict[str, object]]:
    """Render the failed rounds of one message match as stage diffs."""
    failed_rounds = getattr(match, "failed_rounds", None)
    if not callable(failed_rounds):
        return []
    return [
        {
            "path": f"negotiate.messages[{round_match.round}]",
            "expected": list(round_match.expected),
            "actual": round_match.actual,
            "reason": round_match.reason,
        }
        for round_match in failed_rounds()
    ]


def _case_runner(case: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Return the ``runner`` block of a case, empty when absent."""
    if not isinstance(case, Mapping):
        return {}
    runner = case.get("runner")
    return runner if isinstance(runner, Mapping) else {}


def _assertion_enabled(case: Mapping[str, Any], protocol: str, key: str) -> bool:
    """Return whether ``case.assert`` enables one assertion.

    ``protocol=""`` reads the top-level key (``intent``); otherwise the protocol block is used
    (``a2a-t.task_t`` / ``a2a.negotiation``). A missing flag means enabled.
    """
    block = case.get("assert")
    if not isinstance(block, Mapping):
        return True
    container: object = block.get(protocol) if protocol else block
    if not isinstance(container, Mapping):
        return True
    value = container.get(key)
    return True if value is None else bool(value)


def _stage_verdict(stage: StageResult | None) -> str:
    """Return the validation verdict of one stage, preferring its structured detail."""
    if stage is None:
        return ""
    detail = stage.detail if isinstance(stage.detail, Mapping) else {}
    verdict = detail.get("verdict")
    if isinstance(verdict, str) and verdict:
        return verdict
    actual = stage.actual
    return actual if isinstance(actual, str) else ""


def _validation_reason(stage: StageResult | None) -> str:
    """Return the failing code (else message) of one validation stage."""
    if stage is None:
        return ""
    detail = stage.detail if isinstance(stage.detail, Mapping) else {}
    code = detail.get("code")
    if isinstance(code, str) and code:
        return code
    return stage.message if isinstance(stage.message, str) else ""


def _apply_assertion(
    case: Mapping[str, Any],
    protocol: str,
    key: str,
    result: StageResult,
    messages: TesterMessages | None = None,
) -> StageResult:
    """Keep the observed values but record (never judge) a stage whose assertion is disabled."""
    if _assertion_enabled(case, protocol, key):
        return result
    if messages is None:
        messages = TesterMessages()
    result.status = STAGE_RECORDED
    result.message = messages.get("assertion_off")
    return result


def _mark_item_cancelled(item: CaseItem, messages: TesterMessages | None = None) -> None:
    """Record an operator's per-item cancel on the item itself.

    Shared by the queued-item skip of both execution paths and by ``_run_item``'s finally, so the
    cancel contract has one implementation.
    """
    if messages is None:
        messages = TesterMessages()
    item.status = CASE_CANCELLED
    item.error = messages.get("item_cancelled")


def _interception_held(item: CaseItem) -> bool:
    """Return whether one item's recorded interception lets the replacement request run.

    The gate reads the observed verdict, not the stage status: a block whose slot errors differ
    from the case still intercepted the request, so the replacement still runs. A missing record
    or a missing verdict keeps the historical two-segment behaviour rather than inventing a stop.
    """
    record = item.interception if isinstance(item.interception, Mapping) else {}
    stages = record.get("stages")
    validate = stages.get("validate") if isinstance(stages, Mapping) else None
    actual = validate.get("actual") if isinstance(validate, Mapping) else None
    return followup_allowed(actual if isinstance(actual, str) and actual else None)


def _interception_miss_detail(
    item: CaseItem, messages: TesterMessages | None = None
) -> str:
    """Return the one-line reason of an interception that did not hold, for the item's message."""
    if messages is None:
        messages = TesterMessages()
    record = item.interception if isinstance(item.interception, Mapping) else {}
    stages = record.get("stages")
    validate = stages.get("validate") if isinstance(stages, Mapping) else None
    actual = validate.get("actual") if isinstance(validate, Mapping) else None
    if isinstance(actual, str) and actual:
        return messages.get("interception_detail", actual=actual)
    return messages.get("no_validation_conclusion")


def _interception_statuses(record: Mapping[str, object]) -> list[str]:
    """Return the stage statuses of one interception record (empty when malformed)."""
    stages = record.get("stages")
    if not isinstance(stages, Mapping):
        return []
    return [
        str(stage.get("status"))
        for stage in stages.values()
        if isinstance(stage, Mapping) and stage.get("status")
    ]


def _langfuse_warning(run: RunState) -> str:
    """Return the Langfuse exporter warning of one run, empty when the export is healthy."""
    snapshot = run.langfuse if isinstance(run.langfuse, Mapping) else {}
    warning = snapshot.get("warning")
    return warning if isinstance(warning, str) else ""


def _langfuse_url(run: RunState) -> str:
    """Return the clickable trace URL of one run, empty when it is unresolved."""
    snapshot = run.langfuse if isinstance(run.langfuse, Mapping) else {}
    url = snapshot.get("url")
    return url if isinstance(url, str) else ""


def _trace_backend(run: RunState) -> str:
    """Return the trace export backend of one run, empty when there is no trace."""
    snapshot = run.langfuse if isinstance(run.langfuse, Mapping) else {}
    backend = snapshot.get("backend")
    if isinstance(backend, str) and backend.strip():
        return backend.strip()
    return "langfuse" if snapshot.get("enabled") else ""


def _langfuse_trace_id(run: RunState) -> str:
    """Return the OTel/Langfuse trace id of one run, empty when observability is off."""
    snapshot = run.langfuse if isinstance(run.langfuse, Mapping) else {}
    trace_id = snapshot.get("traceId")
    return trace_id if isinstance(trace_id, str) else ""


def _baseline_run_id(item: CaseItem) -> str | None:
    """Return the run that created a Modify item's baseline Task, when one was seeded."""
    baseline = item.baseline
    if not isinstance(baseline, Mapping):
        return None
    value = baseline.get("runId")
    return value if isinstance(value, str) and value else None


def _task_observation(run: RunState) -> dict[str, object]:
    """Return the Task identity/state the run last observed."""
    return {
        "taskId": run.remote_task_id,
        "contextId": run.remote_context_id,
        "state": run.latest_task_state,
    }


def _run_validation_detail(run: RunState) -> dict[str, object] | None:
    """Return the verdict and slot errors of the run's own pre-send validation.

    The run emits one ``task_validation`` span when it validates the Task-T it is about to send.
    An interception span replayed from the tester's preflight describes the blocked original, not
    what this run dispatched, so it is skipped.
    """
    for span in reversed(run.traces):
        if span.get("kind") != "task_validation":
            continue
        detail = span.get("detail")
        if not isinstance(detail, Mapping) or detail.get("source") == "interception":
            continue
        verdict = detail.get("verdict")
        if not isinstance(verdict, str) or not verdict:
            continue
        verdict = _normalize_validation_verdict(verdict)
        errors = detail.get("errors")
        slot_errors = [dict(error) for error in errors] if isinstance(errors, list) else []
        reason = detail.get("reason")
        code = reason if isinstance(reason, str) and reason else ""
        if not code and slot_errors:
            code = str(slot_errors[0].get("code") or "")
        return {
            "verdict": verdict,
            "negotiationKind": detail.get("negotiationKind"),
            "code": code,
            "slotErrors": slot_errors,
        }
    return None


def _first_validation_detail(run: RunState) -> dict[str, object] | None:
    """Return the run's first gate verdict, which is the blocked original of a blocked case."""
    for span in run.traces:
        if span.get("kind") != "task_validation":
            continue
        detail = span.get("detail")
        if not isinstance(detail, Mapping) or detail.get("source") == "interception":
            continue
        verdict = detail.get("verdict")
        if isinstance(verdict, str) and verdict:
            return dict(detail)
    return None


def _observed_gate_verdict(item: CaseItem) -> str:
    """Return the client gate verdict observed for one item, empty when none was recorded.

    The intercepted original comes first: for a case whose replacement request was dispatched,
    the item's own ``validate`` stage judges that replacement, not the request the case expects
    to be blocked.
    """
    records: list[Mapping[str, object]] = []
    interception = item.interception
    if isinstance(interception, Mapping):
        stages = interception.get("stages")
        validate = stages.get("validate") if isinstance(stages, Mapping) else None
        if isinstance(validate, Mapping):
            records.append(validate)
    stage = item.stages.get("validate")
    if stage is not None:
        records.append(stage.to_dict())
    for record in records:
        verdict = _gate_verdict(record)
        if verdict:
            return verdict
    return ""


def _gate_verdict(record: Mapping[str, object]) -> str:
    """Return the normalized verdict of one validate-stage record."""
    detail = record.get("detail")
    value: object = detail.get("verdict") if isinstance(detail, Mapping) else None
    if not isinstance(value, str) or not value:
        value = record.get("actual")
    return _normalize_validation_verdict(value) if isinstance(value, str) and value else ""


def _correction_detail(run: RunState) -> dict[str, object] | None:
    """Return the run's correction hand-off, ``None`` when the gate never blocked."""
    for span in reversed(run.traces):
        if span.get("kind") != "correction_applied":
            continue
        detail = span.get("detail")
        if isinstance(detail, Mapping):
            return dict(detail)
    return None


def _normalize_validation_verdict(value: str) -> str:
    """Map the run's TaskValidation verdict to the corpus vocabulary a case expects.

    The client flow reports ``passed`` for a clean validation and ``negotiable`` when the content
    is repairable by a negotiation (the request is still sent). The cases and the SDK runner call
    both ``pass``: the acceptance column asks whether the Task-T is intercepted, not how the SDK spelled
    the verdict.
    """
    if value in {"passed", "negotiable", "pass"}:
        return "pass"
    return value


def _case_validation_expectation(case: Mapping[str, Any]) -> object:
    """Return the case's expected validation verdict (``blocked`` / ``pass`` / ...)."""
    expect = case.get("expect")
    protocols = expect.get("protocols") if isinstance(expect, Mapping) else None
    block = protocols.get(PROTOCOL_A2A_T) if isinstance(protocols, Mapping) else None
    return block.get("validate") if isinstance(block, Mapping) else None


def _validation_matches(expected: object, actual: str) -> bool:
    """Return whether one observed verdict satisfies the case's expectation."""
    if expected == "pass_with_terminology":
        return actual in {"pass", "pass_with_terminology"}
    return expected == actual


def _rendered_task_t(run: RunState) -> str | None:
    """Return the Task-T prompt a run rendered, from its ``task_prompt_rendered`` span.

    The span's ``promptText`` is the wire payload the SDK produced, so a full-flow item can be
    compared with its case without running the Task-T generation a second time. The last span wins:
    a retried segment renders its own prompt after any earlier one.
    """
    for span in reversed(run.traces):
        if span.get("kind") != "task_prompt_rendered":
            continue
        detail = span.get("detail")
        if isinstance(detail, Mapping):
            text = detail.get("promptText")
            if isinstance(text, str) and text.strip():
                return text
    return None


__all__ = [
    "_acceptance_evidence",
    "_apply_assertion",
    "_assertion_enabled",
    "_baseline_accepted_states",
    "_baseline_continuable",
    "_baseline_failure_message",
    "_baseline_request",
    "_baseline_run_id",
    "_case_baseline_request",
    "_case_runner",
    "_case_validation_expectation",
    "_correction_detail",
    "_first_validation_detail",
    "_gate_verdict",
    "_interception_held",
    "_interception_miss_detail",
    "_interception_statuses",
    "_langfuse_trace_id",
    "_langfuse_url",
    "_langfuse_warning",
    "_trace_backend",
    "_last_failed_status_text",
    "_mark_item_cancelled",
    "_message_diffs",
    "_negotiation_ended_by_acceptance",
    "_negotiation_expected",
    "_normalize_validation_verdict",
    "_observed_gate_verdict",
    "_observed_proposal",
    "_rendered_task_t",
    "_requires_acceptance_evidence",
    "_run_validation_detail",
    "_stage_verdict",
    "_task_observation",
    "_validation_matches",
    "_validation_reason",
]
