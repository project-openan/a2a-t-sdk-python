"""Unit tests of the tester batch service: stage model, state and rerun identity."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from a2a_t.core.errors.catalog import ErrorCatalog
from a2a_t.core.errors.exceptions import PromptGenerationError, SlotValidationError
from console.tester.langfuse_export.config import Config
from ossagent.a2a.a2at_client.flow.client_flow import ClientFlowResult
from ossagent.run import RunState
from data_model.models import NegotiationDecision, NegotiationProposeView
from data_model.run_constants import (
    FINAL_STATE_INCOMPLETE,
    FINAL_STATE_INPUT_INVALID,
    FINAL_STATE_TASK_COMPLETED,
    FINAL_STATE_TASK_FAILED,
    LANGUAGE_EN,
    LANGUAGE_ZH,
    MODE_AUTO,
    PROTOCOL_PURE,
    RUN_MODE_MODIFY,
    TASK_STATE_SUBMITTED,
)
from console.tester.corpus.catalog import PROTOCOL_A2A, PROTOCOL_A2A_T, CaseCatalog
from console.tester.corpus.followup import followup_input, is_blocked_case
from console.tester.corpus.runner import (
    STAGE_ERROR,
    STAGE_FAILED,
    STAGE_PASSED,
    STAGE_RECORDED,
    load_cases,
)
from console.tester import constants, service, verdicts
from console.tester.constants import (
    ALL_STAGES,
    CASE_CANCELLED,
    CASE_ERROR,
    CASE_FAILED,
    CASE_PARTIAL,
    CASE_PASSED,
    CASE_PENDING,
    CASE_RUNNING,
    DEFAULT_CONCURRENCY,
    DEFAULT_ROUNDS,
    MAX_CONCURRENCY,
    MAX_ROUNDS,
    STAGE_SKIPPED,
    STAGE_WAITING,
    STAGE_WARNING,
    TASK_STATE_WORKING,
    TRACE_SETTLE_SECONDS,
)
from console.tester.messages import TesterMessages
from console.tester.models import CaseItem, StageResult, _Batch
from console.tester.service import EvalBatchManager
from console.tester.snapshots import _pairs
from console.tester.verdicts import _apply_assertion

MODE_SCRIPTED = "scripted"

CASES: dict[int, dict[str, Any]] = {case["id"]: case for case in load_cases()}

PROTOCOL_DEFAULTS: dict[str, dict[str, str]] = {
    PROTOCOL_A2A_T: {"transport": "sse", "discovery": "direct"},
    PROTOCOL_A2A: {"transport": "sse", "discovery": "direct"},
}
DIRECT_PURE_DEFAULTS: dict[str, dict[str, str]] = {
    PROTOCOL_A2A_T: {"transport": "webhook", "discovery": "ems"},
    PROTOCOL_PURE: {"transport": "webhook", "discovery": "ems"},
}


class _PromptClient:
    """SDK double returning the expected Task-T and intent of each case."""

    def __init__(self) -> None:
        self._by_text = {case["user_input"]: case for case in CASES.values()}
        for case in CASES.values():
            text = followup_input(case)
            if text is not None:
                self._by_text[text] = case
        self._last_id: int | None = None
        self._last_text = ""
        #: Extra operator texts whose runtime validation must report ``blocked``.
        self.blocked_texts: set[str] = set()
        #: Texts the client must accept even when their case expects an interception.
        self.unblocked_texts: set[str] = set()

    def generate_task_prompt_from_text(self, text: str, template_uri: str) -> object:
        case = self._by_text[text]
        self._last_id = int(case["id"])
        self._last_text = text
        blocked_case = case["expect"]["protocols"]["a2a-t"]["validate"] == "blocked"
        original_input = text == str(case.get("user_input"))
        if text not in self.unblocked_texts and (
            text in self.blocked_texts or (blocked_case and original_input)
        ):
            # The only local interception left is the slot extraction.
            raise PromptGenerationError(
                ErrorCatalog.SLOT_NOT_PROVIDED,
                {"slot_label": "Area"},
                message="blocked by test",
                failed_parameters=[
                    SlotValidationError(
                        slot_name="task_object",
                        code="slot.not_provided",
                        message="blocked by test",
                        facts={"slot_label": "Area"},
                    )
                ],
            )
        return SimpleNamespace(
            prompt_text=str(case["expect"]["protocols"]["a2a-t"]["task_t"]),
            template_uri=template_uri,
        )


class _FakeRuns:
    """RunManager double recording every ``start`` call.

    ``gate`` scripts the pre-send gate the real run executes: ``block_then_pass`` (the default
    when the tester passes a correction) emits the blocked attempt, the correction and the
    passing retry; ``pass`` emits a single passing verdict (the interception missed); and
    ``block_then_block`` blocks both attempts. ``None`` emits no gate evidence at all.
    """

    def __init__(
        self,
        builder: Callable[[RunState], None],
        *,
        gate: str | None = None,
    ) -> None:
        self._builder = builder
        self._gate = gate
        self.calls: list[dict[str, object]] = []
        self.cancelled: list[str] = []
        self.released: list[tuple[str, str]] = []
        self.runs: dict[str, RunState] = {}

    async def start(
        self,
        scenario: str,
        mode: str,
        transport: str,
        discovery: str = "direct",
        user_request: str | None = None,
        **kwargs: object,
    ) -> RunState:
        self.calls.append(
            {
                "scenario": scenario,
                "mode": mode,
                "transport": transport,
                "discovery": discovery,
                "userRequest": user_request,
                **kwargs,
            }
        )
        run = RunState(
            run_id=f"run-{len(self.calls)}",
            scenario=scenario,
            mode=mode,
            transport=transport,
            discovery=discovery,
        )
        run.raw_request = user_request
        run.correction_request = kwargs.get("correction")  # type: ignore[assignment]
        self.runs[run.run_id] = run
        self._builder(run)
        gate = self._gate or ("block_then_pass" if run.correction_request else None)
        if gate is not None:
            run.traces.extend(_gate_traces(run, gate))
        return run

    def get(self, run_id: str) -> RunState | None:
        return self.runs.get(run_id)

    def live_runs(self) -> list[RunState]:
        return [run for run in self.runs.values() if not run.finished()]

    async def cancel(self, run_id: str) -> bool:
        self.cancelled.append(run_id)
        return True

    async def release(self, run_id: str, *, reason: str) -> bool:
        self.released.append((run_id, reason))
        run = self.runs.get(run_id)
        if run is not None and not run.finished():
            # The real manager finishes a released run instead of reporting an operator cancel.
            run.status = "finished"
        return True


def _finish(run: RunState) -> None:
    """Make one fake run look like a completed Task."""
    run.status = "finished"
    run.result = ClientFlowResult(
        final_state=FINAL_STATE_TASK_COMPLETED,
        context_id="ctx-1",
        task_id="task-1",
    )
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_COMPLETED"
    run.traces.append({"kind": "message_sent"})


def _hang(run: RunState) -> None:
    """Leave one fake run running forever; the tester must not mark it passed on cancel."""
    run.status = "running"


def _working(run: RunState) -> None:
    """Leave one fake run accepted and working, as a long energy-saving Task stays."""
    run.status = "running"
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_WORKING"
    run.traces.append({"kind": "message_sent"})


def _blocked_run(run: RunState) -> None:
    """Make one fake run end at its own pre-send gate without sending anything."""
    run.status = "finished"
    run.result = ClientFlowResult(
        final_state=FINAL_STATE_INPUT_INVALID,
        error="Task-T 校验未通过。",
    )


def _gate_traces(run: RunState, mode: str) -> list[dict[str, object]]:
    """Return the pre-send gate evidence of one fake run.

    This mirrors what ``run_client_flow`` records: the first render and its blocked validation,
    the correction hand-off, and the retry's render and verdict. The real flow owns the behavior;
    the tester only reads this evidence.
    """
    request = str(run.raw_request or "")
    correction = str(run.correction_request or "")
    blocked: dict[str, object] = {
        "kind": "task_validation",
        "phase": "task_validation",
        "detail": {
            "verdict": "blocked",
            "blocking": True,
            "errors": [{"slotName": "region", "code": "content.param_missing"}],
            "reason": "content.param_missing",
        },
    }
    passed: dict[str, object] = {
        "kind": "task_validation",
        "phase": "task_validation",
        "detail": {"verdict": "pass", "blocking": False, "errors": []},
    }

    def rendered(text: str, attempt: int) -> dict[str, object]:
        # No promptText: this harness models the gate hand-off (who requested what), while the
        # Task-T render comparison is the real flow's job and needs a real SDK render.
        return {
            "kind": "task_prompt_rendered",
            "phase": "task_prompt",
            "detail": {"userRequest": text, "attempt": attempt},
        }

    if mode == "pass":
        return [rendered(request, 1), passed]
    traces: list[dict[str, object]] = [rendered(request, 1), blocked]
    if correction:
        traces.append(
            {
                "kind": "correction_applied",
                "phase": "task_prompt",
                "detail": {
                    "attempt": 1,
                    "originalRequest": request,
                    "correctedRequest": correction,
                    "verdict": "blocked",
                    "reason": "content.param_missing",
                    "errors": [{"slotName": "region", "code": "content.param_missing"}],
                },
            }
        )
        traces.append(rendered(correction, 2))
        traces.append(passed if mode == "block_then_pass" else blocked)
    return traces


def _langfuse_config() -> Config:
    """Return a dummy Langfuse config: the prefetch only passes it through."""
    return Config(host="http://langfuse", public_key="pk", secret_key="sk", host_source="env")


def _manager(
    tmp_path: Path,
    runs: _FakeRuns,
    *,
    model_mode: str = "offline",
    protocol_defaults: dict[str, dict[str, str]] | None = None,
    model_label: str = "",
    pure_hop: str = "",
    language: str = LANGUAGE_ZH,
) -> EvalBatchManager:
    return EvalBatchManager(
        runs=runs,  # type: ignore[arg-type]
        catalog=CaseCatalog(),
        protocol_defaults=protocol_defaults or PROTOCOL_DEFAULTS,
        server_url=None,
        server_auth_token=None,
        runs_dir=tmp_path,
        # The historical assertions in this module are Chinese; keep the default fixture on the
        # language whose messages they describe. English messages have their own catalog tests.
        language=language,
        model_mode=model_mode,
        model_label=model_label,
        prompt_client=_PromptClient(),
        pure_hop=pure_hop,
    )


def _accepted_negotiation(run: RunState) -> None:
    """Finish one run that observed an information proposal and accepted it."""
    _finish(run)
    run.proposals.append(
        NegotiationProposeView(
            negotiation_id="nego-1",
            kind="information",
            round=1,
            max_rounds=1,
            content="Region: A2ATestRegion.",
        )
    )
    assert run.result is not None
    run.result.decisions.append(
        NegotiationDecision(action="accept", rationale="Accept the proposed region.")
    )
    #: The protocol really dispatched an ACCEPT: the quality judge's structure check reads it.
    #: ``summary`` is the Task-T action label the real flow emits, not the negotiation reply.
    run.traces.append(
        {
            "kind": "message_sent",
            "phase": "negotiation",
            "round": 1,
            "detail": {
                "performative": "ACCEPT",
                "summary": "create ran energy saving task",
                "templateUri": "urn:a2a:negotiation:v1",
            },
        }
    )
    #: The substantive reply lives on the decision trace, exactly as ``record_decision`` writes it.
    run.traces.append(
        {
            "kind": "accept",
            "phase": "negotiation",
            "round": 1,
            "detail": {
                "action": "accept",
                "rationale": "Accept the proposed region.",
                "confirmedIntent": "A2ATestRegion",
            },
        }
    )


def _rejected_negotiation(run: RunState) -> None:
    """Finish one run that observed an information proposal and rejected it."""
    _finish(run)
    run.proposals.append(
        NegotiationProposeView(
            negotiation_id="nego-1",
            kind="information",
            round=1,
            max_rounds=1,
            content="Region: A2ATestRegion.",
        )
    )
    assert run.result is not None
    run.result.decisions.append(
        NegotiationDecision(action="reject", rationale="Reject the proposed region.")
    )
    run.traces.append(
        {
            "kind": "message_sent",
            "phase": "negotiation",
            "round": 1,
            "detail": {
                "performative": "REJECT",
                "summary": "reject",
                "templateUri": "urn:a2a:negotiation:v1",
            },
        }
    )
    run.traces.append(
        {
            "kind": "reject",
            "phase": "negotiation",
            "round": 1,
            "detail": {
                "action": "reject",
                "rationale": "Reject the proposed region.",
            },
        }
    )


async def _wait_status(
    manager: EvalBatchManager, batch_id: str, expected: str, timeout: float = 10.0
) -> dict[str, object]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        snapshot = manager.get(batch_id)
        assert snapshot is not None
        if snapshot["status"] == expected:
            return snapshot
        await asyncio.sleep(0.02)
    raise AssertionError(f"batch {batch_id} did not reach {expected}")


def test_all_stages_include_accepted_and_working() -> None:
    assert ALL_STAGES == (
        "intent",
        "task_t",
        "validate",
        "send",
        "negotiate",
        "accepted",
        "working",
        "final",
    )


async def test_accepted_passes_when_a_task_exists(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_accepted(
        run, item, CASES[1], True, timeout_seconds=1.0
    )

    assert result.status == STAGE_PASSED
    assert result.actual == {
        "taskId": "task-1",
        "contextId": "ctx-1",
        "state": TASK_STATE_SUBMITTED,
    }


async def test_accepted_passes_when_the_task_moved_past_submitted(tmp_path: Path) -> None:
    """WORKING is the other proof of acceptance for A2A-T."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_WORKING"
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_accepted(
        run, item, CASES[1], True, timeout_seconds=1.0
    )

    assert result.status == STAGE_PASSED


async def test_accepted_waits_for_a_success_state_not_identity_alone(tmp_path: Path) -> None:
    """An INPUT_REQUIRED Task carries identity but the negotiation is not finished."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_INPUT_REQUIRED"
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_accepted(
        run, item, CASES[1], True, timeout_seconds=0.2
    )

    assert result.status == STAGE_WAITING


def test_client_interception_compares_the_block_with_the_original_expectation() -> None:
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)
    item.refs = {"validateExpected": "blocked"}
    item.interception = {
        "stages": {
            "validate": {
                "stage": "validate",
                "status": "passed",
                "actual": "blocked",
                "detail": {"verdict": "blocked"},
            }
        }
    }

    assert item.client_interception() == {"observed": "blocked", "compare": "hit"}

    item.interception = None
    item.stages["validate"] = StageResult(
        "validate", STAGE_PASSED, actual="pass", detail={"verdict": "pass"}
    )
    assert item.client_interception() == {"observed": "passed", "compare": "miss"}

    item.refs = {"validateExpected": "pass"}
    item.stages["validate"] = StageResult(
        "validate", STAGE_FAILED, actual="blocked", detail={"verdict": "blocked"}
    )
    assert item.client_interception() == {"observed": "blocked", "compare": "false_block"}

    pure = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A)
    assert pure.client_interception() == {
        "observed": "not_applicable",
        "compare": "not_applicable",
    }


async def test_pure_accepted_is_judged_by_the_outer_task_state(tmp_path: Path) -> None:
    """Pure A2A acceptance is the outer Task's first successful state, not a recording."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_WORKING"
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A)

    result = await manager._judge_accepted(
        run, item, CASES[1], True, timeout_seconds=0.2
    )

    assert result.status == STAGE_PASSED


async def test_vendor_accepted_waits_for_the_success_copy(tmp_path: Path) -> None:
    """A bare SUBMITTED only acknowledges the Task; the vendor may still cancel it."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(
        run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="webhook", discovery="ems"
    )
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_accepted(
        run, item, CASES[1], True, timeout_seconds=0.2
    )

    assert result.status == STAGE_WAITING
    assert "TASK_STATE_SUBMITTED" in result.message


async def test_vendor_accepted_passes_on_the_structured_task_payload(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(
        run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="webhook", discovery="ems"
    )
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED
    run.server_intent = {"Operation type": "Create"}
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_accepted(
        run, item, CASES[1], True, timeout_seconds=0.2
    )

    assert result.status == STAGE_PASSED


async def test_vendor_accepted_passes_on_the_success_copy(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(
        run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="webhook", discovery="ems"
    )
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED
    run.acceptance_copy = "Task creation succeeded"
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_accepted(
        run, item, CASES[1], True, timeout_seconds=0.2
    )

    assert result.status == STAGE_PASSED


async def test_vendor_accepted_fails_when_the_task_is_cancelled_after_the_ack(
    tmp_path: Path,
) -> None:
    """The acceptance must not be reported green before the vendor's later refusal arrives."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(
        run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="webhook", discovery="ems"
    )
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    async def cancel_after_ack() -> None:
        await asyncio.sleep(0.05)
        run.latest_task_state = "TASK_STATE_CANCELED"

    publisher = asyncio.create_task(cancel_after_ack())
    try:
        result = await manager._judge_accepted(
            run, item, CASES[1], True, timeout_seconds=1.0
        )
    finally:
        await publisher

    assert result.status == STAGE_FAILED
    assert "TASK_STATE_CANCELED" in result.message


def test_a_vendor_baseline_needs_the_acceptance_evidence() -> None:
    """Continuing an acknowledged-but-unaccepted Task makes the Modify fail unexplained."""
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="webhook")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED

    assert not verdicts._baseline_continuable(
        run, PROTOCOL_A2A_T, "ems", TASK_STATE_SUBMITTED
    )

    run.server_intent = {"Operation type": "Create"}
    assert verdicts._baseline_continuable(run, PROTOCOL_A2A_T, "ems", TASK_STATE_SUBMITTED)


async def test_negotiation_without_expected_rounds_ends_on_the_first_response(
    tmp_path: Path,
) -> None:
    """A no-negotiation case must not wait for the long-task run to finish."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.status = "running"
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED

    started = time.monotonic()
    await manager._wait_for_negotiation(run, 0, timeout_seconds=5.0)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0


async def test_negotiation_without_expected_rounds_ends_on_an_unexpected_proposal(
    tmp_path: Path,
) -> None:
    """An unexpected proposal is the first response too: record it instead of stalling."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.status = "running"
    run.proposals.append(SimpleNamespace())  # type: ignore[arg-type]

    started = time.monotonic()
    await manager._wait_for_negotiation(run, 0, timeout_seconds=5.0)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0


async def test_negotiation_wait_ends_when_the_vendor_accepts_without_asking(
    tmp_path: Path,
) -> None:
    """A create the vendor accepted directly can never be followed by a proposal.

    The vendor answered ``SUBMITTED`` instead of asking the expected question. Waiting for a
    round that the vendor cannot send any more only burns the transport's silence budget (120 s
    on the live EMS); the acceptance is the end of the dialogue, whatever the round count says.
    """
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="webhook")
    run.status = "running"
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED

    started = time.monotonic()
    accepted_early = await manager._wait_for_negotiation(run, 1, timeout_seconds=5.0)
    elapsed = time.monotonic() - started

    assert accepted_early is True
    assert elapsed < 1.0


async def test_negotiation_wait_ignores_the_inherited_working_state_of_a_modify(
    tmp_path: Path,
) -> None:
    """A Modify starts on an already-WORKING Task, so that state cannot end its dialogue.

    The target Task is WORKING before the Modify is sent and keeps pushing during the run. The
    tester used to treat the first such push as acceptance and record zero rounds for a dialogue
    that then asked three questions; the wait must not end until this run saw its own proposal.
    """
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.status = "running"
    run.run_mode = RUN_MODE_MODIFY
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_WORKING

    async def append_proposal() -> None:
        await asyncio.sleep(0.05)
        run.proposals.append(SimpleNamespace())  # type: ignore[arg-type]

    appender = asyncio.create_task(append_proposal())
    try:
        accepted_early = await manager._wait_for_negotiation(run, 1, timeout_seconds=2.0)
    finally:
        await appender

    assert accepted_early is False
    assert len(run.proposals) == 1


async def test_negotiation_wait_ends_a_modify_after_it_asked_a_question(
    tmp_path: Path,
) -> None:
    """Acceptance still ends a Modify's wait once this run has seen a question of its own."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.status = "running"
    run.run_mode = RUN_MODE_MODIFY
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_WORKING
    run.proposals.append(SimpleNamespace())  # type: ignore[arg-type]

    accepted_early = await manager._wait_for_negotiation(run, 2, timeout_seconds=0.2)

    assert accepted_early is True


async def test_negotiation_wait_keeps_waiting_for_a_pending_question(tmp_path: Path) -> None:
    """``INPUT_REQUIRED`` is not acceptance: the vendor still owes the client a dialogue."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="webhook")
    run.status = "running"
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_INPUT_REQUIRED"

    accepted_early = await manager._wait_for_negotiation(run, 1, timeout_seconds=0.2)

    assert accepted_early is False


def test_the_negotiation_stage_recounts_a_round_that_arrives_after_recording(
    tmp_path: Path,
) -> None:
    """A server that asks again after the recorded round must not pass as a one-round dialogue.

    The stage is recorded when the expected rounds are observed; the mock EMS once sent its second
    feasibility proposal after the client answered the first, so the early count was one while the
    persisted dialogue had two. The settled pass must read the real count and warn.
    """
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="webhook")
    run.proposals = cast(
        Any,
        [SimpleNamespace(kind="feasibility"), SimpleNamespace(kind="feasibility")],
    )
    item = CaseItem(case_id=26, name="case", protocol=PROTOCOL_A2A_T)
    item.stages["negotiate"] = StageResult(
        "negotiate",
        STAGE_PASSED,
        "",
        expected={"rounds": 1, "kinds": ["feasibility"]},
        actual={"rounds": 1, "kinds": ["feasibility"]},
        duration_ms=5,
    )

    manager._refine_negotiation_stage(item, run, None, TesterMessages(LANGUAGE_EN))

    stage = item.stages["negotiate"]
    assert stage.actual == {"rounds": 2, "kinds": ["feasibility", "feasibility"]}
    assert stage.status == STAGE_WARNING


async def test_accepted_fails_fast_when_the_run_ended_before_sending(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.status = "finished"
    run.result = ClientFlowResult(final_state=FINAL_STATE_INPUT_INVALID)
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_accepted(
        run, item, CASES[1], True, timeout_seconds=30.0
    )

    assert result.status == STAGE_FAILED
    assert FINAL_STATE_INPUT_INVALID in result.message


async def test_accepted_is_skipped_when_the_case_expects_no_send(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    item = CaseItem(case_id=20, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_accepted(
        run, item, CASES[20], False, timeout_seconds=1.0
    )

    assert result.status == STAGE_SKIPPED
    assert result.message == "用例期望不发送"


async def test_working_passes_on_working_or_completed(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_WORKING"
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_working(
        run, item, CASES[1], True, working_timeout_seconds=1.0
    )

    assert result.status == STAGE_PASSED


async def test_pure_working_is_judged_by_the_outer_task_state(tmp_path: Path) -> None:
    """A pure item is green only when the outer Task was accepted and is running."""
    manager = _manager(tmp_path, _FakeRuns(_hang))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_WORKING"
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A)

    result = await manager._judge_working(
        run, item, CASES[1], True, working_timeout_seconds=1.0
    )

    assert result.status == STAGE_PASSED


async def test_pure_working_waits_while_the_outer_task_is_input_required(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_hang))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_INPUT_REQUIRED"
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A)

    result = await manager._judge_working(
        run, item, CASES[1], True, working_timeout_seconds=1.0
    )

    assert result.status == STAGE_WAITING


async def test_working_fails_on_a_refused_completed_task(tmp_path: Path) -> None:
    """The vendor signals a refusal as COMPLETED; the run layer downgrades it to task_failed."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_COMPLETED"
    run.status = "finished"
    run.result = ClientFlowResult(
        final_state="task_failed", context_id="ctx-1", task_id="task-1"
    )
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_working(
        run, item, CASES[1], True, working_timeout_seconds=1.0
    )

    assert result.status == STAGE_FAILED
    assert "task_failed" in result.message


async def test_working_is_waiting_while_the_task_stays_submitted(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_hang))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_working(
        run, item, CASES[1], True, working_timeout_seconds=1.0
    )

    assert result.status == STAGE_WAITING
    assert "SUBMITTED" in result.message


async def test_working_is_waiting_while_input_required(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_hang))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_INPUT_REQUIRED"
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)

    result = await manager._judge_working(
        run, item, CASES[1], True, working_timeout_seconds=1.0
    )

    assert result.status == STAGE_WAITING
    assert "INPUT_REQUIRED" in result.message


def test_a_task_t_stage_serializes_its_section_rows() -> None:
    task_t = CASES[1]["expect"]["protocols"]["a2a-t"]["task_t"]
    result = StageResult("task_t", STAGE_PASSED, expected=task_t, actual=task_t)

    data = result.to_dict()

    sections = data["sections"]
    assert isinstance(sections, list)
    assert [row["path"] for row in sections][0] == "task_t.Operation Type"
    assert "sections" not in StageResult("intent", STAGE_PASSED).to_dict()


def test_a_disabled_assertion_is_recorded_but_keeps_the_evidence() -> None:
    case = {"assert": {"a2a-t": {"task_t": False}}}
    result = StageResult(
        "task_t",
        STAGE_FAILED,
        expected="expected",
        actual="actual",
        diffs=[{"path": "Task Object", "expected": "A", "actual": "B"}],
    )

    applied = _apply_assertion(case, PROTOCOL_A2A_T, "task_t", result)

    assert applied.status == STAGE_RECORDED
    assert applied.message == "用例关闭了该断言。"
    assert applied.expected == "expected"
    assert applied.diffs


async def test_an_a2a_item_has_no_sdk_stages(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A],
        stop_after="final",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = finished["items"][0]
    assert isinstance(item, Mapping)
    stages = item["stages"]
    assert isinstance(stages, Mapping)
    for stage in ("intent", "task_t", "validate"):
        assert stage not in stages
    assert stages["accepted"]["status"] == STAGE_PASSED
    assert stages["working"]["status"] == STAGE_PASSED


def test_a2a_with_an_sdk_only_stop_stage_is_rejected(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))

    with pytest.raises(ValueError, match="SDK 阶段"):
        manager.create(
            case_ids=[1],
            protocols=[PROTOCOL_A2A],
            stop_after="validate",
            timeout_seconds=2,
        )


async def test_the_case_runner_block_drives_the_run(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    manager._catalog.get(1)["runner"] = {
        "scenario": "runner-scenario",
        "language": "zh-CN",
        "timeout_seconds": 7,
    }
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    batch = manager._batches[str(created["batchId"])]

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    runs = manager._runs
    assert isinstance(runs, _FakeRuns)
    call = runs.calls[0]
    assert call["scenario"] == "runner-scenario"
    assert call["language"] == "zh-CN"
    case = manager._catalog.get(1)
    assert case is not None
    assert manager._resolved_timeout(batch, case) == 7


async def test_an_a2a_t_run_uses_the_auto_decision_mode(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish), model_mode="live")
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    runs = manager._runs
    assert isinstance(runs, _FakeRuns)
    assert runs.calls[0]["mode"] == MODE_AUTO
    assert "decisionMode" not in created


async def test_an_agent_negotiation_case_runs_in_auto_mode(tmp_path: Path) -> None:
    """The agent source must not force MODE_SCRIPTED and must not carry a decision script."""
    manager = _manager(tmp_path, _FakeRuns(_finish), model_mode="live")
    created = manager.create(
        case_ids=[51],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    runs = manager._runs
    assert isinstance(runs, _FakeRuns)
    assert runs.calls[0]["mode"] == MODE_AUTO


async def test_a_non_negotiation_agent_case_keeps_its_normal_mode(tmp_path: Path) -> None:
    """Only an expected A2A-T negotiation is diverted; an ordinary case keeps ``_mode_for``."""
    manager = _manager(tmp_path, _FakeRuns(_finish), model_mode="live")
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    runs = manager._runs
    assert isinstance(runs, _FakeRuns)
    assert runs.calls[0]["mode"] == MODE_AUTO


async def test_an_agent_pure_case_does_not_replay_the_recorded_reply(tmp_path: Path) -> None:
    """The agent source is protocol-neutral: the A2A reply is decided, not replayed."""
    manager = _manager(tmp_path, _FakeRuns(_accepted_negotiation), model_mode="live")
    created = manager.create(
        case_ids=[51],
        protocols=[PROTOCOL_A2A],
        stop_after="final",
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    runs = manager._runs
    assert isinstance(runs, _FakeRuns)
    assert runs.calls[0]["mode"] == MODE_AUTO
    assert runs.calls[0].get("pure_answers") is None
    source = runs.calls[0]["source"]
    assert isinstance(source, Mapping)
    assert source["negotiationExpected"] is True
    item = manager._batches[str(created["batchId"])].items[0]
    # The recorded A2A reply is not lost: it stays in the export as the client reply.
    assert item.refs["clientReplies"] == ["The region is A2ATestRegion."]


async def test_a_pure_item_reads_its_own_expectation_block(tmp_path: Path) -> None:
    """Case 1 negotiates on A2A only; a pure item must not read the A2A-T block."""
    manager = _manager(tmp_path, _FakeRuns(_accepted_negotiation), model_mode="live")
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A],
        stop_after="final",
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    runs = manager._runs
    assert isinstance(runs, _FakeRuns)
    source = runs.calls[0]["source"]
    assert isinstance(source, Mapping)
    assert source["negotiationExpected"] is True
    item = manager._batches[str(created["batchId"])].items[0]
    assert item.refs["negotiationExpected"] is True
    assert item.refs["expectedRounds"] == 1


async def test_an_agent_pure_item_gets_its_deterministic_client_quality(
    tmp_path: Path,
) -> None:
    """The quality appendix follows the decision even without a judge model."""
    manager = _manager(tmp_path, _FakeRuns(_accepted_negotiation), model_mode="live")
    created = manager.create(
        case_ids=[51],
        protocols=[PROTOCOL_A2A],
        stop_after="final",
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    item = manager._batches[str(created["batchId"])].items[0]
    assert isinstance(item.client_quality, Mapping)
    assert item.client_quality["quality"] == "unjudged"
    assert item.client_quality["needsHumanReview"] is True
    assert item.client_quality["method"] == "unjudged"
    # The action check is deterministic and reads the A2A expected reply.
    assert item.client_quality["rounds"][0]["action"] == "pass"


async def test_an_agent_negotiation_item_gets_its_client_quality(tmp_path: Path) -> None:
    """An agent-authored A2A-T negotiation item carries the deterministic appendix."""
    manager = _manager(tmp_path, _FakeRuns(_accepted_negotiation), model_mode="live")
    created = manager.create(
        case_ids=[51],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = manager._batches[str(created["batchId"])].items[0]
    assert isinstance(item.client_quality, Mapping)
    assert item.client_quality["quality"] == "unjudged"
    assert item.client_quality["rounds"][0]["action"] == "pass"
    # The JSON export is the batch snapshot, so the same field must be exposed there.
    assert finished["items"][0]["clientQuality"] == item.client_quality


async def test_a_deterministic_quality_failure_never_changes_the_item_status(
    tmp_path: Path,
) -> None:
    """A failing quality row is an appendix: the EMS acceptance verdict stays authoritative."""
    manager = _manager(tmp_path, _FakeRuns(_rejected_negotiation), model_mode="live")
    created = manager.create(
        case_ids=[51],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    item = manager._batches[str(created["batchId"])].items[0]
    assert item.status == CASE_PASSED
    assert isinstance(item.client_quality, Mapping)
    assert item.client_quality["quality"] == "fail"
    assert item.client_quality["rounds"][0]["action"] == "fail"



def test_the_snapshot_records_the_batch_plan(tmp_path: Path) -> None:
    """One batch must say who ran what, with which models, principles version and EMS."""
    manager = _manager(
        tmp_path,
        _FakeRuns(_finish),
        model_mode="live",
        model_label="negotiation-model",
    )
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="accepted",
        ems_version="EMS-1.2",
    )

    assert created["emsVersion"] == "EMS-1.2"
    plan = created["plan"]
    assert plan["protocols"] == [PROTOCOL_A2A_T]
    assert plan["negotiationModel"] == "negotiation-model"
    assert "judgeModel" not in plan
    assert plan["principlesVersion"] == created["principlesVersion"]
    assert plan["stopAfter"] == "accepted"
    assert plan["environment"]["transport"] == "sse"
    reloaded = _manager(
        tmp_path,
        _FakeRuns(_finish),
        model_mode="live",
        model_label="negotiation-model",
    ).get(str(created["batchId"]))
    assert reloaded is not None
    assert reloaded["emsVersion"] == "EMS-1.2"
    assert "judgeModel" not in reloaded["plan"]


def test_a_persisted_batch_without_a_stage_loads_as_accepted(tmp_path: Path) -> None:
    """A document written before the default changed must not wait for a final state either."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    history = tmp_path / "tester"
    history.mkdir(parents=True)
    document = {
        "schema": "tester-report/v4",
        "batchId": "no-stage-batch",
        "caseIds": [1],
        "protocols": [PROTOCOL_A2A_T],
        "items": [
            {
                "caseId": 1,
                "name": "no-stage",
                "protocol": PROTOCOL_A2A_T,
                "status": "passed",
            }
        ],
    }
    (history / "no-stage-batch.json").write_text(json.dumps(document), encoding="utf-8")

    snapshot = manager.get("no-stage-batch")

    assert snapshot is not None
    assert snapshot["stopAfter"] == "accepted"


def test_create_freezes_the_shared_principles(tmp_path: Path) -> None:
    """A batch records the principles version and body its agent will be told."""
    manager = _manager(tmp_path, _FakeRuns(_finish), model_mode="live")
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
    )

    assert created["principlesVersion"]
    assert created["principlesText"].strip()
    reloaded = _manager(tmp_path, _FakeRuns(_finish), model_mode="live").get(
        str(created["batchId"])
    )
    assert reloaded is not None
    assert reloaded["principlesVersion"] == created["principlesVersion"]
    assert reloaded["principlesText"] == created["principlesText"]


async def test_cancel_marks_the_item_cancelled_not_passed(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_hang))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=30,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await asyncio.sleep(0.05)

    assert await manager.cancel(batch_id)
    snapshot = await _wait_status(manager, batch_id, "cancelled")
    item = snapshot["items"][0]
    assert isinstance(item, Mapping)
    assert item["status"] == CASE_CANCELLED
    assert snapshot["summary"]["passed"] == 0


async def test_load_restores_the_persisted_stages(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )
    batch_id = str(created["batchId"])
    batch = manager._batches[batch_id]
    item = batch.items[0]
    item.status = CASE_PASSED
    item.stages["accepted"] = StageResult(
        "accepted",
        STAGE_PASSED,
        expected={"taskId": "非空"},
        actual={"taskId": "task-1"},
        diffs=[{"path": "taskId", "expected": "x", "actual": "y"}],
        duration_ms=12,
    )
    manager._persist(batch)

    reloaded = _manager(tmp_path, _FakeRuns(_finish)).get(batch_id)

    assert reloaded is not None
    reloaded_item = reloaded["items"][0]
    assert isinstance(reloaded_item, Mapping)
    stage = reloaded_item["stages"]["accepted"]
    assert stage["status"] == STAGE_PASSED
    assert stage["expected"] == {"taskId": "非空"}
    assert stage["actual"] == {"taskId": "task-1"}
    assert stage["diffs"] == [{"path": "taskId", "expected": "x", "actual": "y"}]
    assert stage["durationMs"] == 12


async def test_load_restores_a_scratch_client_conditions(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create_scratch(
        user_input="Create an energy saving task for A2ATestRegion.",
        protocol=PROTOCOL_A2A_T,
        client_conditions="The maximum guaranteed rate is 10Mbps.",
        stop_after="negotiate",
    )
    batch_id = str(created["batchId"])

    reloaded = _manager(tmp_path, _FakeRuns(_finish)).get(batch_id)

    assert reloaded is not None
    assert reloaded["stopAfter"] == "negotiate"
    item = reloaded["items"][0]
    assert isinstance(item, Mapping)
    assert item["clientConditions"] == "The maximum guaranteed rate is 10Mbps."


def test_a_read_without_a_tester_cookie_sees_every_batch(tmp_path: Path) -> None:
    """A missing cookie is a read-only caller, not a different owner (yellow-zone report H1)."""
    manager = _manager(tmp_path, _FakeRuns(lambda run: None))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        owner="browser-a",
    )
    batch_id = str(created["batchId"])

    assert manager.get(batch_id, owner="browser-a") is not None
    assert manager.get(batch_id, owner="") is not None
    listed = manager.list_batches(owner="")
    assert any(row["batchId"] == batch_id for row in listed)


async def test_a_mutation_without_a_tester_cookie_is_still_refused(tmp_path: Path) -> None:
    """Read-only access must not become a way to start somebody else's batch."""
    manager = _manager(tmp_path, _FakeRuns(lambda run: None))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        owner="browser-a",
    )
    batch_id = str(created["batchId"])

    with pytest.raises(KeyError):
        await manager.start(batch_id, owner="")


def test_create_copies_the_case_conditions_into_the_item(tmp_path: Path) -> None:
    """The item must show the conditions the run is actually told (yellow-zone report H2)."""
    manager = _manager(tmp_path, _FakeRuns(lambda run: None))
    manager._catalog.get(1)["client_conditions"] = (
        "When the request names several regions, the single region to use is A2ATestRegion."
    )

    created = manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="final")

    item = created["items"][0]
    assert isinstance(item, Mapping)
    assert item["clientConditions"] == (
        "When the request names several regions, the single region to use is A2ATestRegion."
    )


async def test_the_run_gets_the_conditions_the_item_shows(tmp_path: Path) -> None:
    """The batch snapshot is the contract: what the item shows is what the run is told (H)."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    manager._catalog.get(1)["client_conditions"] = "case-level condition"
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )
    batch = manager._batches[str(created["batchId"])]
    batch.items[0].client_conditions = "item-level condition"

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    assert manager._runs.calls[-1]["client_conditions"] == "item-level condition"


async def test_a_stale_item_without_conditions_does_not_send_the_case_conditions(
    tmp_path: Path,
) -> None:
    """A batch created before the item carried conditions must run without them, not diverge."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    manager._catalog.get(1)["client_conditions"] = "case-level condition"
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )
    batch = manager._batches[str(created["batchId"])]
    batch.items[0].client_conditions = ""

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    assert manager._runs.calls[-1]["client_conditions"] == ""


def test_the_status_snapshot_shows_every_browsers_running_batch(tmp_path: Path) -> None:
    """The one global view: two browsers, two IPs, both visible; the owner filter still applies."""
    manager = _manager(tmp_path, _FakeRuns(lambda run: None))
    first = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="accepted",
        owner="browser-a",
        owner_source={
            "kind": "tester",
            "remoteAddress": "10.0.0.1",
            "forwardedFor": "10.0.0.1, 10.0.0.9",
            "userAgent": "Mozilla/5.0 Chrome/131.0",
        },
    )
    second = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="accepted",
        owner="browser-b",
        owner_source={"kind": "tester", "remoteAddress": "10.0.0.2"},
    )
    for batch in manager._batches.values():
        batch.status = "running"

    status: dict[str, Any] = manager.status_snapshot()

    assert status["process"]["runningBatches"] == 2
    owners = {row["ownerId"]: row["ownerSource"] for row in status["batches"]}
    assert owners["browser-a"]["remoteAddress"] == "10.0.0.1"
    assert owners["browser-a"]["userAgent"].endswith("Chrome/131.0")
    assert owners["browser-b"]["remoteAddress"] == "10.0.0.2"
    assert status["batches"][0]["total"] == 1
    assert status["batches"][0]["done"] == 0
    # The rest of the console keeps hiding another browser's batch.
    assert manager.get(str(second["batchId"]), owner="browser-a") is None
    assert manager.get(str(first["batchId"]), owner="browser-a") is not None


def test_the_status_snapshot_counts_live_runs_and_the_tasks_they_hold(tmp_path: Path) -> None:
    runs = _FakeRuns(lambda run: None)
    manager = _manager(tmp_path, runs)
    live = RunState(
        run_id="r-live", scenario="night", mode="auto", transport="sse", protocol=PROTOCOL_A2A_T
    )
    live.source = {
        "kind": "presentation",
        "remoteAddress": "10.0.0.5",
        "receivedAt": "2026-11-26T00:00:00Z",
    }
    live.remote_task_id = "task-live"
    live.detached = True
    finished = RunState(
        run_id="r-done", scenario="night", mode="auto", transport="sse", protocol=PROTOCOL_A2A_T
    )
    finished.status = "finished"
    runs.runs = {"r-live": live, "r-done": finished}

    status: dict[str, Any] = manager.status_snapshot()

    assert status["process"]["liveRuns"] == 1
    assert status["process"]["runsHoldingTask"] == 1
    assert status["process"]["detachedRuns"] == 1
    row = status["runs"][0]
    assert row["runId"] == "r-live"
    assert row["sourceKind"] == "presentation"
    assert row["remoteAddress"] == "10.0.0.5"
    assert row["detached"] is True
    assert row["remoteTaskId"] == "task-live"
    assert row["startedAt"] == "2026-11-26T00:00:00Z"
    assert isinstance(row["elapsedSeconds"], int)


def test_a_batch_keeps_its_owner_origin_across_a_reload(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(lambda run: None))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="accepted",
        owner="browser-a",
        owner_source={"kind": "tester", "remoteAddress": "10.0.0.1"},
    )
    batch_id = str(created["batchId"])

    assert created["ownerSource"] == {"kind": "tester", "remoteAddress": "10.0.0.1"}
    reloaded = _manager(tmp_path, _FakeRuns(lambda run: None)).get(
        batch_id, owner="browser-a"
    )
    assert reloaded is not None
    assert reloaded["ownerSource"] == {"kind": "tester", "remoteAddress": "10.0.0.1"}


async def test_rerun_uses_a_new_run_identity(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    first = await _wait_status(manager, batch_id, "finished")
    first_run_id = first["items"][0]["runId"]

    await manager.rerun_item(batch_id, 0)
    second = await _wait_status(manager, batch_id, "finished")

    runs = manager._runs
    assert isinstance(runs, _FakeRuns)
    assert runs.calls[0]["idempotency_key"] == f"tester-{batch_id}-0"
    assert runs.calls[1]["idempotency_key"] == f"tester-{batch_id}-0-r1"
    assert runs.calls[1]["conversation_id"] == f"tester-{batch_id}-0-r1"
    item = second["items"][0]
    assert item["runId"] != first_run_id
    assert item["attempts"][0]["runId"] == first_run_id


async def test_rerun_is_rejected_while_running(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_hang))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=30,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await asyncio.sleep(0.02)

    with pytest.raises(ValueError, match="执行中"):
        await manager.rerun_item(batch_id, 0)

    task = manager._batches[batch_id].task
    await manager.cancel(batch_id)
    if task is not None:
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def test_a_rerun_can_be_queued_while_the_main_batch_still_runs(
    tmp_path: Path,
) -> None:
    """The failed row of one pass can be rerun before the whole batch finishes."""
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1, 2],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=10,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    first_run = await _wait_item_run(manager, batch_id, 0)
    runs.open_gate(first_run)
    await _wait_item_status(manager, batch_id, 0, CASE_PASSED)
    second_run = await _wait_item_run(manager, batch_id, 1)

    queued = await manager.rerun_item(batch_id, 0)

    assert queued["status"] == "running"
    # The single slot is held by item 1, so the rerun is visibly waiting, not silently claimed.
    assert queued["rerunQueue"] == [0]

    runs.open_gate(second_run)
    rerun_run = await _wait_item_run(manager, batch_id, 0, different_from=first_run)
    runs.open_gate(rerun_run)
    finished = await _wait_status(manager, batch_id, "finished")

    item = finished["items"][0]
    assert item["status"] == CASE_PASSED
    assert item["attempts"][0]["runId"] == first_run
    assert item["runId"] == rerun_run


async def test_two_reruns_can_be_queued_without_waiting_for_the_first(
    tmp_path: Path,
) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1, 2],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=10,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    first_releaser = asyncio.create_task(
        _release_all_until_finished(manager, runs, batch_id)
    )
    first = await _wait_status(manager, batch_id, "finished")
    await first_releaser
    first_run_ids = [item["runId"] for item in first["items"]]

    await manager.rerun_item(batch_id, 0)
    await _wait_item_status(manager, batch_id, 0, CASE_RUNNING)
    second = await manager.rerun_item(batch_id, 1)

    assert second["rerunQueue"] == [1]

    releaser = asyncio.create_task(_release_all_until_finished(manager, runs, batch_id))
    finished = await _wait_status(manager, batch_id, "finished")
    await releaser

    for index, run_id in enumerate(first_run_ids):
        assert finished["items"][index]["attempts"][0]["runId"] == run_id
    assert finished["items"][0]["runId"] != first_run_ids[0]
    assert finished["items"][1]["runId"] != first_run_ids[1]


async def test_a_queued_rerun_can_be_dropped_before_it_starts(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1, 2],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=10,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    first_run = await _wait_item_run(manager, batch_id, 0)
    runs.open_gate(first_run)
    await _wait_item_status(manager, batch_id, 0, CASE_PASSED)
    second_run = await _wait_item_run(manager, batch_id, 1)
    await manager.rerun_item(batch_id, 0)

    dropped = await manager.cancel_item(batch_id, 0)

    assert dropped["queued"] is True
    batch = manager._batches[batch_id]
    assert list(batch.rerun_queue) == []
    assert batch.items[0].run_id == first_run
    assert batch.items[0].status == CASE_PASSED

    runs.open_gate(second_run)
    finished = await _wait_status(manager, batch_id, "finished")
    assert finished["items"][0]["runId"] == first_run


async def test_retry_is_refused_while_a_rerun_queue_is_running(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1, 2],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=10,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    first_run = await _wait_item_run(manager, batch_id, 0)
    runs.open_gate(first_run)
    await _wait_item_status(manager, batch_id, 0, CASE_PASSED)
    second_run = await _wait_item_run(manager, batch_id, 1)
    await manager.rerun_item(batch_id, 0)

    with pytest.raises(ValueError, match="执行中"):
        await manager.retry(batch_id)

    runs.open_gate(second_run)
    releaser = asyncio.create_task(_release_all_until_finished(manager, runs, batch_id))
    await _wait_status(manager, batch_id, "finished")
    await releaser


async def test_a_queued_sdk_rerun_uses_the_client_pool_when_concurrent(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1, 2],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        concurrency=2,
    )
    batch_id = str(created["batchId"])
    for item in manager._batches[batch_id].items:
        item.status = CASE_FAILED
    seen: list[bool] = []
    original = manager._run_sdk_stages

    async def recording(*args: Any, **kwargs: Any) -> Any:
        seen.append(bool(kwargs.get("concurrent")))
        return await original(*args, **kwargs)

    manager._run_sdk_stages = recording  # type: ignore[method-assign]

    await manager.rerun_item(batch_id, 0)
    await manager.rerun_item(batch_id, 1)
    await _wait_status(manager, batch_id, "finished")

    assert seen == [True, True]


def test_partial_status_counts_waiting_stages(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )
    batch = manager._batches[str(created["batchId"])]
    batch.items[0].status = CASE_PARTIAL
    batch.items[0].stages["working"] = StageResult("working", STAGE_WAITING)

    snapshot = manager._snapshot(batch)

    assert snapshot["summary"]["partial"] == 1
    assert snapshot["summary"]["stageWaiting"] == 1


async def test_working_timeout_defaults_to_sixty_seconds(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )
    batch = manager._batches[str(created["batchId"])]

    assert manager._resolved_working_timeout(batch) == 60
    assert created["workingTimeoutSeconds"] is None


async def test_a_persisted_run_can_still_be_reported_as_error(tmp_path: Path) -> None:
    """A run whose stage errored keeps its error string after a reload."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )
    batch = manager._batches[str(created["batchId"])]
    batch.items[0].status = "error"
    batch.items[0].error = "boom"
    batch.items[0].stages["send"] = StageResult("send", STAGE_ERROR, "boom")
    manager._persist(batch)

    reloaded = _manager(tmp_path, _FakeRuns(_finish)).get(str(created["batchId"]))

    assert reloaded is not None
    item = reloaded["items"][0]
    assert item["status"] == "error"
    assert item["error"] == "boom"
    assert item["stages"]["send"]["status"] == STAGE_ERROR


async def test_a_negotiation_cases_task_t_is_recorded_not_asserted(tmp_path: Path) -> None:
    """The YAML Task-T is the post-negotiation value; the SDK runner only sees the request."""
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[32],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=5,
    )
    await manager.start(str(created["batchId"]))
    snapshot = await _wait_status(manager, str(created["batchId"]), "finished")

    stages = snapshot["items"][0]["stages"]
    assert stages["task_t"]["status"] == STAGE_RECORDED
    assert "协商后" in stages["task_t"]["message"]


def test_the_modify_baseline_is_a_one_day_region_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default fixture covers the day so a Modify's "keep the rest unchanged" has a rest."""
    from console.tester.verdicts import _baseline_request

    monkeypatch.setenv("A2AT_SAMPLE_EMS_REGION", "OtherRegion")

    request = _baseline_request()

    assert "Create an energy saving task for OtherRegion" in request
    assert "2Mbps from 00:00 to 07:00" in request
    assert "20Mbps from 18:00 to 24:00" in request


def test_a_case_can_override_the_paired_baseline() -> None:
    """A row whose prior task is not the shared fixture states its own paired Create."""
    from console.tester.verdicts import _baseline_request

    request = _baseline_request({"baseline": {"request": "Create the prior task."}})

    assert request == "Create the prior task."


def _seed_then_modify(seed_state: str) -> Callable[[RunState], None]:
    """Build a fake RunManager that reports the paired Create, then the Modify run."""
    calls = {"count": 0}

    def build(run: RunState) -> None:
        calls["count"] += 1
        index = calls["count"]
        run.remote_task_id = f"task-{index}"
        run.remote_context_id = f"ctx-{index}"
        if index == 1:
            run.latest_task_state = seed_state
            if seed_state == TASK_STATE_SUBMITTED:
                # The vendor ships its success copy with the accepting status: a bare SUBMITTED is
                # only an acknowledgement, and a refused Create is cancelled after it.
                run.acceptance_copy = "Task creation succeeded"
            # The proxy hop only proves the downstream accepted the Create through its binding.
            if seed_state in {TASK_STATE_SUBMITTED, "TASK_STATE_WORKING"}:
                run.downstream_task_id = "inner-1"
            run.status = (
                "finished" if seed_state in {"TASK_STATE_COMPLETED", "TASK_STATE_FAILED"} else "running"
            )
            return
        run.latest_task_state = "TASK_STATE_WORKING"
        run.status = "running"
        run.traces.append({"kind": "message_sent"})

    return build


async def test_an_a2a_t_modify_continues_the_task_it_just_created(tmp_path: Path) -> None:
    """The Modify must carry the baseline runner's Task id, not pick a Task on its own."""
    runs = _FakeRuns(_seed_then_modify(TASK_STATE_SUBMITTED))
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[13],
        protocols=[PROTOCOL_A2A_T],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    snapshot = await _wait_status(manager, str(created["batchId"]), "finished")

    item = snapshot["items"][0]
    assert isinstance(item, Mapping)
    baseline = item["baseline"]
    assert isinstance(baseline, Mapping)
    assert baseline["status"] == "accepted"
    assert baseline["taskId"] == "task-1"
    assert baseline["state"] == TASK_STATE_SUBMITTED
    assert runs.calls[0]["protocol"] == PROTOCOL_A2A_T
    assert runs.calls[1]["target_task_id"] == "task-1"
    assert runs.calls[1]["target_context_id"] == "ctx-1"
    assert runs.calls[1]["target_server_task_id"] is None


async def test_a_live_a2a_t_modify_baseline_uses_the_live_decision_provider(
    tmp_path: Path,
) -> None:
    """The baseline is a normal Create, but the server may still ask a question (INPUT_REQUIRED)
    before the Modify is ever sent; it must keep the live decision mode throughout.
    """
    runs = _FakeRuns(_seed_then_modify(TASK_STATE_SUBMITTED))
    manager = _manager(tmp_path, runs, model_mode="live")
    created = manager.create(
        case_ids=[13],
        protocols=[PROTOCOL_A2A_T],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    assert runs.calls[0]["mode"] == MODE_AUTO


async def test_a_negotiating_baseline_is_recorded_as_failed_with_its_run(tmp_path: Path) -> None:
    """A baseline that opens a negotiation is not continuable; the export must still name it."""

    def _negotiating(run: RunState) -> None:
        run.remote_task_id = "task-1"
        run.remote_context_id = "ctx-1"
        run.latest_task_state = "TASK_STATE_INPUT_REQUIRED"
        run.status = "finished"

    runs = _FakeRuns(_negotiating)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[13],
        protocols=[PROTOCOL_A2A_T],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    snapshot = await _wait_status(manager, str(created["batchId"]), "finished")

    item = snapshot["items"][0]
    baseline = item["baseline"]
    assert isinstance(baseline, Mapping)
    assert item["status"] == CASE_ERROR
    assert baseline["status"] == "failed"
    assert baseline["runId"] == "run-1"
    assert baseline["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert "协商" in str(baseline["error"])
    assert "协商" in str(item["error"])


async def test_a_pure_modify_continues_the_outer_task_it_just_created(tmp_path: Path) -> None:
    """Pure A2A continues the forwarding peer's outer Task, not a new message on a new Task."""
    runs = _FakeRuns(_seed_then_modify("TASK_STATE_WORKING"))
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[13],
        protocols=[PROTOCOL_A2A],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    snapshot = await _wait_status(manager, str(created["batchId"]), "finished")

    item = snapshot["items"][0]
    assert isinstance(item, Mapping)
    baseline = item["baseline"]
    assert isinstance(baseline, Mapping)
    assert baseline["protocol"] == "pure"
    assert baseline["status"] == "accepted"
    assert baseline["taskId"] == "task-1"
    assert runs.calls[0]["protocol"] == "pure"
    assert runs.calls[1]["protocol"] == "pure"
    assert runs.calls[1]["target_task_id"] is None
    assert runs.calls[1]["target_server_task_id"] == "task-1"
    assert runs.calls[1]["target_server_context_id"] == "ctx-1"


def _seed_then_fail_downstream(run: RunState) -> None:
    """A proxy baseline that published outer WORKING, then failed downstream (EMS HTTP 500)."""
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = "TASK_STATE_WORKING"
    run.status = "finished"
    run.error = (
        "EMS A2A request returned HTTP 500: Running task limit reached, please try again later."
    )
    run.result = ClientFlowResult(final_state=FINAL_STATE_TASK_FAILED)


async def test_a_proxy_baseline_that_failed_downstream_never_becomes_the_modify_target(
    tmp_path: Path,
) -> None:
    """The outer Task was WORKING, but the EMS Create failed; the Modify must not be launched."""
    runs = _FakeRuns(_seed_then_fail_downstream)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[13],
        protocols=[PROTOCOL_A2A],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    snapshot = await _wait_status(manager, str(created["batchId"]), "finished")

    item = snapshot["items"][0]
    assert isinstance(item, Mapping)
    assert item["status"] == CASE_ERROR
    assert "Running task limit" in str(item["error"])
    baseline = item["baseline"]
    assert isinstance(baseline, Mapping)
    assert baseline["status"] == "failed"
    assert "Running task limit" in str(baseline["error"])
    assert len(runs.calls) == 1


async def test_a_direct_pure_modify_continues_the_vendor_task(tmp_path: Path) -> None:
    """On the direct hop the baseline Task is the vendor's own, so the pair goes to target."""
    runs = _FakeRuns(_seed_then_modify(TASK_STATE_SUBMITTED))
    manager = _manager(tmp_path, runs, protocol_defaults=DIRECT_PURE_DEFAULTS)
    created = manager.create(
        case_ids=[13],
        protocols=[PROTOCOL_A2A],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    snapshot = await _wait_status(manager, str(created["batchId"]), "finished")

    item = snapshot["items"][0]
    assert isinstance(item, Mapping)
    baseline = item["baseline"]
    assert isinstance(baseline, Mapping)
    assert baseline["status"] == "accepted"
    assert baseline["taskId"] == "task-1"
    assert runs.calls[1]["discovery"] == "ems"
    assert runs.calls[1]["target_task_id"] == "task-1"
    assert runs.calls[1]["target_server_task_id"] is None


async def test_a_proxy_pure_modify_still_waits_for_the_outer_working_state(tmp_path: Path) -> None:
    """The proxy hop owns the outer Task, which is only continuable while WORKING."""
    runs = _FakeRuns(_seed_then_modify(TASK_STATE_SUBMITTED))
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[13],
        protocols=[PROTOCOL_A2A],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    snapshot = await _wait_status(manager, str(created["batchId"]), "finished")

    item = snapshot["items"][0]
    assert isinstance(item, Mapping)
    assert item["status"] == CASE_ERROR
    assert len(runs.calls) == 1


async def test_a_pure_modify_refuses_a_terminal_baseline_task(tmp_path: Path) -> None:
    """A2A rejects a message addressed to a terminal Task; the tester must say so, not modify."""
    runs = _FakeRuns(_seed_then_modify("TASK_STATE_COMPLETED"))
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[13],
        protocols=[PROTOCOL_A2A],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    snapshot = await _wait_status(manager, str(created["batchId"]), "finished")

    item = snapshot["items"][0]
    assert isinstance(item, Mapping)
    assert item["status"] == CASE_ERROR
    assert "WORKING" in str(item["error"])
    assert len(runs.calls) == 1
    stages = item["stages"]
    assert isinstance(stages, Mapping)
    assert stages["send"]["status"] == STAGE_ERROR


def test_an_item_whose_failure_was_recorded_is_partial(tmp_path: Path) -> None:
    """A recorded red stage must not turn into a green row just because no stage stayed red."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    item = CaseItem(
        case_id=32,
        name="x",
        protocol=PROTOCOL_A2A,
        status="running",
        error="RuntimeError: script exhausted",
        stages={"send": StageResult("send", STAGE_PASSED)},
    )

    assert manager._item_status(item) == CASE_PARTIAL


def test_a_vendor_defect_that_stops_the_run_is_an_error(tmp_path: Path) -> None:
    """The client cannot prove its work when the vendor breaks the exchange."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    item = CaseItem(
        case_id=88,
        name="x",
        protocol=PROTOCOL_A2A,
        status="running",
        error="EMS 侧 bug：第 1 轮返回 INPUT_REQUIRED 但状态体中没有任何问题文本；客户端未再作答。",
        stages={"send": StageResult("send", STAGE_PASSED)},
    )

    assert manager._item_status(item) == CASE_ERROR


def test_an_ordinary_unfinished_run_stays_partial(tmp_path: Path) -> None:
    """The client's own unfinished reason is unproven work, not a vendor defect."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    item = CaseItem(
        case_id=88,
        name="x",
        protocol=PROTOCOL_A2A,
        status="running",
        error="协商轮数已用尽（8 轮），厂商仍在要求确认；未再作答，下游回执与意图已保留。",
        stages={"send": StageResult("send", STAGE_PASSED)},
    )

    assert manager._item_status(item) == CASE_PARTIAL


async def test_a_warning_stage_makes_the_item_partial(tmp_path: Path) -> None:
    """A round-count or unpushed-terminal deviation needs a human, not a clean pass."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    item = CaseItem(
        case_id=32,
        name="x",
        protocol=PROTOCOL_A2A,
        status="running",
        stages={
            "send": StageResult("send", STAGE_PASSED),
            "negotiate": StageResult("negotiate", STAGE_WARNING, "协商轮次与用例预期不同。"),
        },
    )

    assert manager._item_status(item) == CASE_PARTIAL


def test_a_recorded_final_with_an_expected_state_is_partial(tmp_path: Path) -> None:
    """The corpus named a terminal state and the run never observed it."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    item = CaseItem(
        case_id=32,
        name="x",
        protocol=PROTOCOL_A2A_T,
        status="running",
        stages={
            "send": StageResult("send", STAGE_PASSED),
            "final": StageResult(
                "final", STAGE_RECORDED, "", expected="task_completed", actual="incomplete"
            ),
        },
    )

    assert manager._item_status(item) == CASE_PARTIAL


def test_a_recorded_final_without_an_expectation_stays_passed(tmp_path: Path) -> None:
    """Pure A2A has no terminal-state oracle; record-only must not become the partial label."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    item = CaseItem(
        case_id=32,
        name="x",
        protocol=PROTOCOL_A2A,
        status="running",
        stages={
            "send": StageResult("send", STAGE_PASSED),
            "final": StageResult("final", STAGE_RECORDED, "", expected=None, actual="incomplete"),
        },
    )

    assert manager._item_status(item) == CASE_PASSED


async def test_a_run_that_died_while_still_in_negotiation_is_an_accepted_error(
    tmp_path: Path,
) -> None:
    """A vendor 500 leaves the last state INPUT_REQUIRED; the run error must win over it."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(
        run_id="run-500",
        scenario="night",
        mode=MODE_AUTO,
        transport="sse",
    )
    run.status = "failed"
    run.error = "EmsProtocolError: HTTP 500"
    run.latest_task_state = "TASK_STATE_INPUT_REQUIRED"
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    item = CaseItem(case_id=28, name="case", protocol=PROTOCOL_A2A)

    result = await manager._judge_accepted(run, item, None, True, 0.1)

    assert result.status == STAGE_ERROR
    assert result.message == "EmsProtocolError: HTTP 500"


async def test_a_validate_only_batch_freezes_the_case_reference_and_intent(
    tmp_path: Path,
) -> None:
    """The arbitration sheet must carry the intent even when no run was started."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])

    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    item = manager._batches[batch_id].items[0]
    assert item.trace_id == ""
    assert item.answer is None
    assert item.refs["caseName"] == CASES[1]["name"]["zh"]
    assert str(item.refs["taskT"]).startswith("## Operation Type")
    assert item.refs["expectedIntent"] == CASES[1]["expect"]["intent"]
    assert item.intent is None  # the SDK intent extraction was removed; the stage is record-only
    snapshot = manager.get(batch_id)
    assert snapshot is not None
    assert snapshot["items"][0]["intent"] is None


async def test_a_full_run_records_the_trace_id_and_answer(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])

    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    item = manager._batches[batch_id].items[0]
    assert item.trace_id == "run-1"
    assert item.answer is not None
    assert item.answer["code"] == "SUCCESS"
    assert item.answer["taskId"] == "task-1"
    data = item.to_dict()
    assert data["traceId"] == "run-1"
    assert data["answer"] == item.answer


async def test_a_full_flow_item_gets_its_task_t_comparison(tmp_path: Path) -> None:
    task_t = CASES[1]["expect"]["protocols"]["a2a-t"]["task_t"]

    def builder(run: RunState) -> None:
        _finish(run)
        run.traces.append({"kind": "task_prompt_rendered", "detail": {"promptText": task_t}})

    manager = _manager(tmp_path, _FakeRuns(builder))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    stage = finished["items"][0]["stages"]["task_t"]
    assert stage["status"] == STAGE_PASSED
    assert stage["expected"] == task_t
    assert stage["actual"] == task_t
    assert [row["path"] for row in stage["sections"]][0] == "task_t.Operation Type"


async def test_a_full_flow_item_gets_its_validation_stage(tmp_path: Path) -> None:
    def builder(run: RunState) -> None:
        _finish(run)
        run.traces.append(
            {
                "kind": "task_validation",
                "phase": "task_validation",
                # The client flow spells a clean validation ``passed``; the case expects ``pass``.
                "detail": {
                    "verdict": "passed",
                    "errors": [],
                    "reason": "content.param_missing",
                },
            }
        )

    manager = _manager(tmp_path, _FakeRuns(builder))
    created = manager.create(
        case_ids=[51],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    stage = finished["items"][0]["stages"]["validate"]
    assert stage["status"] == STAGE_PASSED
    assert stage["expected"] == "pass"
    assert stage["actual"] == "pass"


async def test_a_full_flow_task_t_mismatch_warns_without_failing_the_case(
    tmp_path: Path,
) -> None:
    task_t = CASES[1]["expect"]["protocols"]["a2a-t"]["task_t"]
    changed = task_t.replace("720p video", "1080p video")

    def builder(run: RunState) -> None:
        _finish(run)
        run.traces.append({"kind": "task_prompt_rendered", "detail": {"promptText": changed}})

    manager = _manager(tmp_path, _FakeRuns(builder))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = finished["items"][0]
    stage = item["stages"]["task_t"]
    assert stage["status"] == STAGE_WARNING
    assert stage["diffs"]
    # Only the Task-T rendering differs; no server intent contradicted the case, so the row is
    # yellow (partial), never failed.
    assert item["status"] == CASE_PARTIAL


async def _run_item_with_server_intent(
    tmp_path: Path,
    payload: Mapping[str, object] | None,
    *,
    protocol: str = PROTOCOL_A2A_T,
    protocol_defaults: dict[str, dict[str, str]] | None = None,
) -> CaseItem:
    """Run case 1 to ``final`` against a fake run carrying one downstream payload."""

    def builder(run: RunState) -> None:
        _finish(run)
        run.server_intent = dict(payload) if payload is not None else None

    manager = _manager(
        tmp_path,
        _FakeRuns(builder),
        protocol_defaults=protocol_defaults,
    )
    created = manager.create(
        case_ids=[1],
        protocols=[protocol],
        stop_after="final",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")
    return manager._batches[batch_id].items[0]


async def test_the_intent_stage_records_a_downstream_mismatch_for_review(
    tmp_path: Path,
) -> None:
    """The SDK extraction matches the case, but the server understood something else."""
    expected = CASES[1]["expect"]["intent"]
    payload = dict(expected)
    payload["Operation type"] = "Modify"
    payload["Energy saving region"] = "OtherRegion"
    item = await _run_item_with_server_intent(tmp_path, payload)

    stage = item.stages["intent"]
    assert stage.status == STAGE_RECORDED
    assert stage.actual == payload
    assert any(diff["path"] == "intent.Energy saving region" for diff in stage.diffs)
    # A full flow no longer runs the SDK preflight, so there is no auxiliary SDK extraction.
    assert item.intent is None
    assert item.server_intent == payload
    assert item.intent_meta["source"] == "server"
    assert item.status == "partial"
    assert item.needs_review is True
    assert isinstance(item.intent_verdict, Mapping)
    assert item.intent_verdict["method"] == "unjudged"
    assert item.intent_verdict["status"] == "unjudged"


async def test_a_matching_downstream_payload_passes_the_intent_stage(tmp_path: Path) -> None:
    item = await _run_item_with_server_intent(tmp_path, CASES[1]["expect"]["intent"])

    stage = item.stages["intent"]
    assert stage.status == STAGE_PASSED
    assert stage.diffs == []
    assert item.server_intent == CASES[1]["expect"]["intent"]
    assert item.to_dict()["serverIntent"] == CASES[1]["expect"]["intent"]


async def test_an_unfinished_flow_reason_is_visible_in_the_item(tmp_path: Path) -> None:
    """The result column shows why a run stopped unfinished, without opening the drawer."""
    reason = (
        "第 2 轮追问没有可用答案（用例提供的答案已耗尽）；未再作答，下游回执与意图已保留。"
    )

    def builder(run: RunState) -> None:
        _finish(run)
        run.result = ClientFlowResult(final_state=FINAL_STATE_INCOMPLETE, error=reason)
        run.latest_task_state = "TASK_STATE_INPUT_REQUIRED"

    manager = _manager(tmp_path, _FakeRuns(builder))
    created = manager.create(
        case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="final"
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    item = manager._batches[batch_id].items[0]
    assert item.error == reason
    assert item.to_dict()["error"] == reason


async def test_a_run_exception_is_visible_on_the_item_and_not_hidden_as_waiting(
    tmp_path: Path,
) -> None:
    """The 28/a2a case: HTTP 500 after INPUT_REQUIRED must be an error with its reason."""
    error = "EmsProtocolError: HTTP 500"

    def builder(run: RunState) -> None:
        run.status = "failed"
        run.error = error
        run.result = None
        run.remote_task_id = "task-1"
        run.remote_context_id = "ctx-1"
        run.latest_task_state = "TASK_STATE_INPUT_REQUIRED"
        run.traces.append({"kind": "message_sent"})

    manager = _manager(tmp_path, _FakeRuns(builder))
    created = manager.create(
        case_ids=[1], protocols=[PROTOCOL_A2A], stop_after="accepted"
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    item = manager._batches[batch_id].items[0]
    assert item.stages["accepted"].status == STAGE_ERROR
    assert item.status == CASE_ERROR
    assert item.error == error


async def test_a_downstream_that_returns_no_payload_records_the_intent_stage(
    tmp_path: Path,
) -> None:
    """Our own RAN Agent answers SUBMITTED without a payload; that is not a red result."""
    item = await _run_item_with_server_intent(tmp_path, None)

    stage = item.stages["intent"]
    assert stage.status == STAGE_RECORDED
    assert item.server_intent is None
    assert item.status == "passed"


async def test_a_direct_pure_a2a_run_judges_the_vendor_intent(tmp_path: Path) -> None:
    item = await _run_item_with_server_intent(
        tmp_path,
        CASES[1]["expect"]["intent"],
        protocol=PROTOCOL_A2A,
        protocol_defaults=DIRECT_PURE_DEFAULTS,
    )

    stage = item.stages["intent"]
    assert stage.status == STAGE_PASSED
    assert stage.actual == CASES[1]["expect"]["intent"]
    assert stage.diffs == []


async def test_a_direct_pure_a2a_intent_mismatch_is_recorded_for_review(
    tmp_path: Path,
) -> None:
    expected = CASES[1]["expect"]["intent"]
    payload = dict(expected)
    payload["Energy saving region"] = "OtherRegion"
    item = await _run_item_with_server_intent(
        tmp_path,
        payload,
        protocol=PROTOCOL_A2A,
        protocol_defaults=DIRECT_PURE_DEFAULTS,
    )

    stage = item.stages["intent"]
    assert stage.status == STAGE_RECORDED
    assert any(diff["path"] == "intent.Energy saving region" for diff in stage.diffs)
    assert item.status == "partial"
    assert item.needs_review is True


async def test_a_proxy_pure_a2a_intent_is_recorded_not_judged(tmp_path: Path) -> None:
    payload = dict(CASES[1]["expect"]["intent"])
    payload["Energy saving region"] = "OtherRegion"
    item = await _run_item_with_server_intent(
        tmp_path,
        payload,
        protocol=PROTOCOL_A2A,
    )

    stage = item.stages["intent"]
    assert stage.status == STAGE_RECORDED
    assert stage.diffs


async def test_exact_and_normalized_intents_pass_with_the_structured_method(
    tmp_path: Path,
) -> None:
    """Notation is decided structurally; there is no model in this path."""
    expected = CASES[1]["expect"]["intent"]

    exact = await _run_item_with_server_intent(tmp_path / "exact", expected)
    assert exact.stages["intent"].status == STAGE_PASSED
    assert isinstance(exact.intent_verdict, Mapping)
    assert exact.intent_verdict["method"] == "structured"
    assert exact.intent_verdict["status"] == "pass"

    normalized_payload = dict(expected)
    normalized_payload["Energy saving region"] = " a2atestregion "
    normalized = await _run_item_with_server_intent(
        tmp_path / "normalized", normalized_payload
    )
    assert normalized.stages["intent"].status == STAGE_PASSED
    assert isinstance(normalized.intent_verdict, Mapping)
    assert normalized.intent_verdict["method"] == "structured"
    region_row = next(
        row
        for row in normalized.intent_comparison()
        if row["path"] == "intent.Energy saving region"
    )
    assert region_row["status"] == "changed"
    assert region_row["verdict"] == "same"


async def test_a_residual_intent_is_recorded_for_human_review(tmp_path: Path) -> None:
    """A genuine business difference is unjudged, never a fabricated mismatch."""
    expected = CASES[1]["expect"]["intent"]
    observed = dict(expected)
    observed["Energy saving region"] = "OtherRegion"

    item = await _run_item_with_server_intent(tmp_path, observed)

    assert item.stages["intent"].status == STAGE_RECORDED
    assert item.status == "partial"
    assert item.needs_review is True
    assert isinstance(item.intent_verdict, Mapping)
    assert item.intent_verdict["method"] == "unjudged"
    assert item.intent_verdict["status"] == "unjudged"



async def test_an_assertion_off_intent_stays_record_only(tmp_path: Path) -> None:
    """A disabled intent assertion stays record-only."""
    expected = CASES[1]["expect"]["intent"]
    observed = dict(expected)
    observed["Energy saving region"] = "OtherRegion"

    def builder(run: RunState) -> None:
        _finish(run)
        run.server_intent = observed

    manager = _manager(tmp_path, _FakeRuns(builder), model_mode="live")
    manager._catalog.get(1)["assert"]["intent"] = False
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    item = manager._batches[batch_id].items[0]
    assert item.stages["intent"].status == STAGE_RECORDED
    assert item.intent_verdict is None


async def test_the_intent_verdict_is_persisted_in_the_snapshot(tmp_path: Path) -> None:
    expected = CASES[1]["expect"]["intent"]
    observed = dict(expected)
    observed["Energy saving region"] = "OtherRegion"

    def builder(run: RunState) -> None:
        _finish(run)
        run.server_intent = dict(observed)

    manager = _manager(tmp_path, _FakeRuns(builder))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    finished = await _wait_status(manager, batch_id, "finished")

    item = manager._batches[batch_id].items[0]
    assert isinstance(item.intent_verdict, Mapping)
    assert item.to_dict()["intentVerdict"] == item.intent_verdict
    assert finished["items"][0]["intentVerdict"] == item.intent_verdict

    reloaded = _manager(tmp_path, _FakeRuns(_finish)).get(batch_id)
    assert reloaded is not None
    assert reloaded["items"][0]["intentVerdict"] == item.intent_verdict


async def test_the_serialized_intent_comparison_lists_every_nested_leaf(
    tmp_path: Path,
) -> None:
    item = await _run_item_with_server_intent(tmp_path, CASES[1]["expect"]["intent"])

    rows = item.to_dict()["intentCompare"]

    paths = {row["path"] for row in rows}
    assert (
        "intent.Guaranteed throughput target by zone[0].Guaranteed throughput target"
        in paths
    )
    assert "intent.Operation type" in paths
    assert all(row["status"] == "same" for row in rows)


async def test_the_item_snapshot_carries_the_langfuse_trace_url(tmp_path: Path) -> None:
    url = "https://langfuse.example/project/p1/traces/trace-1"

    def builder(run: RunState) -> None:
        _finish(run)
        run.langfuse = {"enabled": True, "traceId": "trace-1", "url": url}

    runs = _FakeRuns(builder)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    item = manager.get(batch_id)["items"][0]
    assert item["langfuseUrl"] == url
    assert item["traceBackend"] == "langfuse"
    assert manager._batches[batch_id].items[0].to_dict()["langfuseUrl"] == url


async def test_the_item_snapshot_carries_the_langsmith_trace_backend(tmp_path: Path) -> None:
    url = "https://smith.langchain.com/o/ws/projects/p/p1/trace/t1/run/r1"

    def builder(run: RunState) -> None:
        _finish(run)
        run.langfuse = {
            "enabled": True,
            "backend": "langsmith",
            "traceId": "trace-1",
            "url": url,
        }

    runs = _FakeRuns(builder)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    item = manager.get(batch_id)["items"][0]
    assert item["langfuseUrl"] == url
    assert item["traceBackend"] == "langsmith"
    assert manager._batches[batch_id].items[0].to_dict()["traceBackend"] == "langsmith"


async def test_the_langfuse_url_is_recovered_from_the_live_run_after_the_evidence(
    tmp_path: Path,
) -> None:
    """The background URL lookup may finish after the tester collected its evidence."""
    url = "https://langfuse.example/project/p1/traces/trace-late"

    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    runs.runs["run-1"].langfuse = {"enabled": True, "traceId": "trace-late", "url": url}

    assert manager.get(batch_id)["items"][0]["langfuseUrl"] == url


async def test_a_working_item_releases_its_remote_task_after_the_evidence(
    tmp_path: Path,
) -> None:
    """The Task is accepted and WORKING; the batch then releases it instead of holding quota."""
    runs = _FakeRuns(_working)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="working",
        timeout_seconds=1,
    )
    batch_id = str(created["batchId"])

    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    item = manager._batches[batch_id].items[0]
    assert item.stages["working"].status == STAGE_PASSED
    assert [run_id for run_id, _ in runs.released] == ["run-1"]
    assert runs.released[0][1] == "The tester ended observation at the 'working' stage."


async def test_keep_tasks_leaves_the_remote_task_running(tmp_path: Path) -> None:
    runs = _FakeRuns(_working)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="working",
        timeout_seconds=1,
        keep_tasks=True,
    )
    assert created["keepTasks"] is True

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    assert runs.released == []


async def test_releasing_an_item_covers_its_baseline_run(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)
    item.run_id = "run-1"
    item.baseline = {"runId": "run-baseline", "taskId": "task-0", "contextId": "ctx-0"}

    await manager._release_item_runs(item)

    assert [run_id for run_id, _ in runs.released] == ["run-1", "run-baseline"]


async def test_shutdown_releases_the_runs_of_finished_batches(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=1,
    )
    batch = manager._batches[str(created["batchId"])]
    batch.items[0].run_id = "run-1"
    batch.status = "finished"

    await manager.shutdown()

    assert [run_id for run_id, _ in runs.released] == ["run-1"]


async def test_a_rerun_clears_the_previous_arbitration_evidence(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_hang))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])
    item = manager._batches[batch_id].items[0]
    item.trace_id = "old-trace"
    item.intent = {"Operation type": "Create"}
    item.intent_meta = {"rawRequest": "old"}
    item.refs = {"caseName": "old"}
    item.answer = {"code": "OLD"}

    try:
        await manager.rerun_item(batch_id, 0)
        # A queued rerun keeps the previous row visible until it actually starts; the evidence
        # belongs to the attempt that produced it, so it must be gone once the new one runs.
        await _wait_item_status(manager, batch_id, 0, CASE_RUNNING)
        assert item.trace_id == ""
        assert item.intent is None
        assert item.intent_meta == {}
        # The new attempt re-reads the case metadata immediately (a full flow has no preflight
        # await any more); the previous attempt's values must be gone, not the field left empty.
        assert item.refs.get("caseName") != "old"
        assert item.answer is None
    finally:
        await manager.cancel(batch_id)


def test_an_old_v2_batch_loads_with_empty_export_fields(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    history = tmp_path / "tester"
    history.mkdir(parents=True)
    document = {
        "schema": "tester-report/v2",
        "batchId": "old-batch",
        "caseIds": [1],
        "protocols": [PROTOCOL_A2A_T],
        "stopAfter": "validate",
        "items": [
            {
                "caseId": 1,
                "name": "old",
                "protocol": PROTOCOL_A2A_T,
                "status": "passed",
            }
        ],
    }
    (history / "old-batch.json").write_text(json.dumps(document), encoding="utf-8")

    snapshot = manager.get("old-batch")

    assert snapshot is not None
    item = snapshot["items"][0]
    assert item["traceId"] == ""
    assert item["intent"] is None
    assert item["answer"] is None
    assert item["refs"] == {}


def test_batch_messages_follow_the_batch_not_the_process_language(tmp_path: Path) -> None:
    """D9: reopening a batch under another process language keeps its own messages."""
    manager = _manager(tmp_path, _FakeRuns(_finish), language=LANGUAGE_EN)
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=2,
    )
    batch = manager._batches[str(created["batchId"])]
    batch.language = LANGUAGE_ZH

    assert manager.language == LANGUAGE_EN
    assert manager._batch_messages(batch).language == LANGUAGE_ZH


def test_an_old_batch_without_a_language_loads_as_chinese(tmp_path: Path) -> None:
    """Every batch persisted before the bilingual tester was generated in Chinese."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    history = tmp_path / "tester"
    history.mkdir(parents=True)
    document = {
        "schema": "tester-report/v2",
        "batchId": "old-language-batch",
        "caseIds": [1],
        "protocols": [PROTOCOL_A2A_T],
        "stopAfter": "validate",
        "items": [],
    }
    (history / "old-language-batch.json").write_text(json.dumps(document), encoding="utf-8")

    snapshot = manager.get("old-language-batch")

    assert snapshot is not None
    assert snapshot["language"] == LANGUAGE_ZH


FOLLOWUP_INPUT = "Implement energy-saving in A2ATestRegion. Set the gain target to 30%."


def _inject_followup(manager: EvalBatchManager, case_id: int, text: str = FOLLOWUP_INPUT) -> None:
    """Give one catalog case a replacement request and teach the SDK double about it."""
    case = manager._catalog.get(case_id)
    assert case is not None
    case["blocked_followup"] = {"input": text}
    client = manager._prompt_client
    assert isinstance(client, _PromptClient)
    client._by_text[text] = case
    client.blocked_texts.add(str(case["user_input"]))


def _only_item(snapshot: Mapping[str, object]) -> Mapping[str, Any]:
    items = snapshot["items"]
    assert isinstance(items, list)
    item = items[0]
    assert isinstance(item, Mapping)
    return item


async def test_the_sdk_stages_build_their_client_from_the_ui_env_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The preflight and the run must read the same .env, or they resolve different models."""
    seen: list[Path | None] = []

    def fake_build_client(env_path: Path | None = None) -> Any:
        seen.append(env_path)
        return _PromptClient(), tmp_path / "sdk-env"

    monkeypatch.setattr(service, "build_client_with_env", fake_build_client)
    env_path = tmp_path / "ui.env"
    env_path.write_text("A2AT_SAMPLE_MODEL_MODE=live\n", encoding="utf-8")
    manager = EvalBatchManager(
        runs=_FakeRuns(_finish),  # type: ignore[arg-type]
        catalog=CaseCatalog(),
        protocol_defaults=PROTOCOL_DEFAULTS,
        server_url=None,
        server_auth_token=None,
        runs_dir=tmp_path,
        language="en-US",
        model_mode="live",
        env_path=env_path,
    )
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    assert seen == [env_path]


async def test_a_blocked_case_with_a_followup_records_the_interception(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    _inject_followup(manager, 22)
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    interception = item["interception"]
    assert isinstance(interception, Mapping)
    assert interception["input"] == str(CASES[22]["user_input"])
    assert interception["followupInput"] == FOLLOWUP_INPUT
    blocked = interception["stages"]
    assert isinstance(blocked, Mapping)
    assert blocked["validate"]["status"] == STAGE_PASSED
    assert blocked["validate"]["expected"] == "blocked"
    assert blocked["validate"]["actual"] == "blocked"
    assert blocked["intent"]["status"] == STAGE_RECORDED
    assert blocked["task_t"]["status"] == STAGE_RECORDED
    stages = item["stages"]
    assert isinstance(stages, Mapping)
    assert stages["validate"]["expected"] == "pass"
    assert stages["validate"]["status"] == STAGE_PASSED
    assert item["status"] == CASE_PASSED
    runs = manager._runs
    assert isinstance(runs, _FakeRuns)
    assert runs.calls == []


async def test_a_blocked_case_runs_the_original_and_corrects_inside_the_run(
    tmp_path: Path,
) -> None:
    """The gate is a run phase: the run starts with the operator request and dispatches the
    replacement only after its own block. The replacement never becomes the run's request."""
    runs = _FakeRuns(_finish, gate="block_then_pass")
    manager = _manager(tmp_path, runs)
    _inject_followup(manager, 22)
    original = str(CASES[22]["user_input"])
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    assert len(runs.calls) == 1
    assert runs.calls[0]["userRequest"] == original
    assert runs.calls[0]["correction"] == FOLLOWUP_INPUT
    item = _only_item(finished)
    interception = item["interception"]
    assert isinstance(interception, Mapping)
    assert interception["input"] == original
    assert interception["followupInput"] == FOLLOWUP_INPUT
    intercepted_stages = interception["stages"]
    assert isinstance(intercepted_stages, Mapping)
    assert intercepted_stages["validate"]["actual"] == "blocked"
    assert intercepted_stages["validate"]["status"] == STAGE_PASSED
    # The run's own validate stage judges the request it actually dispatched.
    stages = item["stages"]
    assert isinstance(stages, Mapping)
    assert stages["validate"]["expected"] == "pass"
    assert stages["validate"]["status"] == STAGE_PASSED
    assert stages["send"]["expected"] is True
    assert stages["send"]["status"] == STAGE_PASSED
    assert stages["final"]["expected"] == "task_completed"
    assert stages["final"]["status"] == STAGE_PASSED
    assert item["status"] == CASE_PASSED
    refs = item["refs"]
    assert isinstance(refs, Mapping)
    assert refs["userInput"] == original
    assert refs["dispatchedRequest"] == FOLLOWUP_INPUT
    assert refs["expectedFinalState"] == "task_completed"


async def test_a_blocked_modify_runs_the_original_then_corrects_to_the_followup(
    tmp_path: Path,
) -> None:
    """A blocked Modify seeds its baseline Create, then runs the original with a correction.

    The Modify run keeps the operator's original text and reaches the replacement through its own
    gate; the replacement never replaces the run's request.
    """
    runs = _FakeRuns(_seed_then_modify(TASK_STATE_SUBMITTED))
    manager = _manager(tmp_path, runs)
    case = manager._catalog.get(63)
    assert case is not None
    assert case.get("operation") == "Modify"
    original = str(case["user_input"])
    supplement = followup_input(case)
    assert supplement
    created = manager.create(
        case_ids=[63],
        protocols=[PROTOCOL_A2A_T],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    # Call 1 is the paired Create baseline; call 2 is the case's Modify run.
    assert len(runs.calls) == 2
    assert runs.calls[0]["userRequest"] != supplement
    assert runs.calls[1]["userRequest"] == original
    assert runs.calls[1]["correction"] == supplement
    assert runs.calls[1]["target_task_id"] == "task-1"
    assert runs.calls[1]["target_context_id"] == "ctx-1"


async def test_a_blocked_case_without_a_followup_keeps_the_original_flow(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    case = manager._catalog.get(22)
    assert case is not None
    case.pop("blocked_followup", None)
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    assert item["interception"] is None
    assert runs.calls[0]["userRequest"] == str(CASES[22]["user_input"])


async def test_a_followup_that_is_still_blocked_fails_the_item(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    _inject_followup(manager, 22)
    client = manager._prompt_client
    assert isinstance(client, _PromptClient)
    client.blocked_texts.add(FOLLOWUP_INPUT)
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    stages = item["stages"]
    assert isinstance(stages, Mapping)
    assert stages["validate"]["actual"] == "blocked"
    assert stages["validate"]["status"] == STAGE_FAILED
    assert item["status"] == "failed"
    # The expected interception and the rejected replacement must not read the same way.
    assert "blocked_followup.input" in stages["validate"]["message"]
    assert "仍被拦截" in stages["validate"]["message"]
    assert "blocked_followup.input" in item["error"]
    interception = item["interception"]
    assert isinstance(interception, Mapping)
    assert interception["followupBlocked"] is True


async def test_a_full_flow_followup_that_is_still_blocked_says_so(tmp_path: Path) -> None:
    """The run dispatches the replacement request; blocking it is not the expected interception."""
    manager = _manager(tmp_path, _FakeRuns(_blocked_run, gate="block_then_block"))
    _inject_followup(manager, 22)
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    stages = item["stages"]
    assert isinstance(stages, Mapping)
    assert stages["validate"]["status"] == STAGE_FAILED
    assert "补充请求" in stages["validate"]["message"]
    assert "blocked_followup.input" in item["error"]
    interception = item["interception"]
    assert isinstance(interception, Mapping)
    assert interception["followupBlocked"] is True


async def test_an_interception_that_did_not_fire_skips_the_followup(tmp_path: Path) -> None:
    """A gate that does not hold fails the case and never dispatches the replacement."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    _inject_followup(manager, 22)
    client = manager._prompt_client
    assert isinstance(client, _PromptClient)
    client.unblocked_texts.add(str(CASES[22]["user_input"]))
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    # The gate never fired, so the interception is recorded and the case passes.
    assert item["status"] == CASE_PASSED
    assert item["error"] is None
    interception = item["interception"]
    assert isinstance(interception, Mapping)
    assert interception["followupSkipped"] is True
    blocked = interception["stages"]
    assert isinstance(blocked, Mapping)
    assert blocked["validate"]["status"] == STAGE_RECORDED
    assert blocked["validate"]["actual"] == "pass"
    # The replacement's stage columns say it never ran.
    stages = item["stages"]
    assert isinstance(stages, Mapping)
    assert {status["status"] for status in stages.values()} == {STAGE_SKIPPED}
    assert all("原请求未被拦截" in str(status["message"]) for status in stages.values())
    # The frozen evidence names the request that actually ran.
    refs = item["refs"]
    assert isinstance(refs, Mapping)
    assert refs["userInput"] == str(CASES[22]["user_input"])


async def test_a_full_flow_case_whose_interception_did_not_fire_dispatches_the_original(
    tmp_path: Path,
) -> None:
    """The original request goes downstream; the replacement is not sent."""
    runs = _FakeRuns(_finish, gate="pass")
    manager = _manager(tmp_path, runs)
    _inject_followup(manager, 22)
    original = str(CASES[22]["user_input"])
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    # The original request went downstream and the case is recorded as passed.
    assert item["status"] == CASE_PASSED
    assert item["error"] is None
    assert len(runs.calls) == 1
    assert runs.calls[0]["userRequest"] == original
    assert runs.calls[0]["correction"] == FOLLOWUP_INPUT
    interception = item["interception"]
    assert isinstance(interception, Mapping)
    assert interception["followupSkipped"] is True
    assert interception["originalDispatched"] is True
    assert interception["stages"]["validate"]["status"] == STAGE_RECORDED
    assert "已改按原请求下发" in interception["stages"]["validate"]["message"]
    # The run's evidence describes the original request, so it is recorded, never judged against
    # the corpus expectations of the replacement.
    stages = item["stages"]
    assert isinstance(stages, Mapping)
    assert stages["send"]["status"] == STAGE_RECORDED
    assert stages["final"]["status"] == STAGE_RECORDED
    refs = item["refs"]
    assert isinstance(refs, Mapping)
    assert refs["userInput"] == original


async def test_a_rerun_after_a_process_restart_rebuilds_the_correction(tmp_path: Path) -> None:
    """A restarted tester loads the persisted batch and reruns the item from the catalog.

    The correction is an input of the run, not persisted run state, so the new process derives
    it again: the rerun starts with the original request and the same replacement.
    """
    first_runs = _FakeRuns(_finish, gate="block_then_pass")
    first = _manager(tmp_path, first_runs)
    case = first._catalog.get(22)
    assert case is not None
    original = str(case["user_input"])
    replacement = followup_input(case)
    assert replacement
    created = first.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )
    await first.start(str(created["batchId"]))
    await _wait_status(first, str(created["batchId"]), "finished")

    # A new process: fresh catalog, fresh run manager, the persisted batch document.
    second_runs = _FakeRuns(_finish, gate="block_then_pass")
    second = _manager(tmp_path, second_runs)
    batch_id = str(created["batchId"])
    assert second.get(batch_id) is not None

    await second.rerun_item(batch_id, 0)
    finished = await _wait_status(second, batch_id, "finished")

    assert len(second_runs.calls) == 1
    assert second_runs.calls[0]["userRequest"] == original
    assert second_runs.calls[0]["correction"] == replacement
    item = _only_item(finished)
    assert item["status"] == CASE_PASSED
    refs = item["refs"]
    assert isinstance(refs, Mapping)
    assert refs["userInput"] == original
    assert refs["dispatchedRequest"] == replacement
    attempts = item["attempts"]
    assert isinstance(attempts, list)
    assert len(attempts) == 1


async def test_a_full_flow_blocked_modify_that_did_not_fire_falls_back_to_the_original(
    tmp_path: Path,
) -> None:
    """A Modify still needs its paired baseline, then continues with the original request."""
    runs = _FakeRuns(_seed_then_modify(TASK_STATE_SUBMITTED), gate="pass")
    manager = _manager(tmp_path, runs)
    case = manager._catalog.get(63)
    assert case is not None
    original = str(case["user_input"])
    created = manager.create(
        case_ids=[63],
        protocols=[PROTOCOL_A2A_T],
        stop_after="send",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    assert item["status"] == CASE_PASSED
    assert item["error"] is None
    # Call 1 is the paired Create baseline; call 2 is the original request, not the replacement.
    assert len(runs.calls) == 2
    assert runs.calls[0]["userRequest"] != original
    assert runs.calls[1]["userRequest"] == original
    interception = item["interception"]
    assert isinstance(interception, Mapping)
    assert interception["followupSkipped"] is True
    assert interception["originalDispatched"] is True
    assert "已改按原请求下发" in interception["stages"]["validate"]["message"]


async def test_a_pure_a2a_item_ignores_a_followup(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    _inject_followup(manager, 22)
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A],
        stop_after="final",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    assert item["interception"] is None
    assert runs.calls[0]["userRequest"] == str(CASES[22]["user_input"])


async def test_an_unblocked_case_ignores_a_followup(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    _inject_followup(manager, 1)
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    assert item["interception"] is None
    assert runs.calls[0]["userRequest"] == str(CASES[1]["user_input"])


async def test_load_restores_the_interception_record(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    _inject_followup(manager, 22)
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=2,
    )
    batch_id = str(created["batchId"])

    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    reloaded = _manager(tmp_path, _FakeRuns(_finish)).get(batch_id)

    assert reloaded is not None
    item = _only_item(reloaded)
    interception = item["interception"]
    assert isinstance(interception, Mapping)
    assert interception["followupInput"] == FOLLOWUP_INPUT
    blocked = interception["stages"]
    assert isinstance(blocked, Mapping)
    assert blocked["validate"]["status"] == STAGE_PASSED


async def test_a_case_file_followup_is_used_without_test_injection(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    case = manager._catalog.get(22)
    assert case is not None
    supplement = followup_input(case)
    assert supplement is not None
    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=2,
    )

    await manager.start(str(created["batchId"]))
    finished = await _wait_status(manager, str(created["batchId"]), "finished")

    item = _only_item(finished)
    interception = item["interception"]
    assert isinstance(interception, Mapping)
    assert interception["followupInput"] == supplement
    blocked = interception["stages"]
    assert isinstance(blocked, Mapping)
    assert blocked["validate"]["status"] == STAGE_PASSED
    assert item["status"] == CASE_PASSED


def test_pairs_join_the_two_protocol_rows_of_one_case() -> None:
    """The acceptance report needs the per-case A2A-T vs A2A join, not two flat rows."""
    a2at = CaseItem(case_id=7, name="case-7", protocol=PROTOCOL_A2A_T)
    a2at.status = CASE_PASSED
    a2at.duration_ms = 1200
    a2at.tokens = {"total": 900}
    a2at.stages["negotiate"] = StageResult(
        "negotiate", STAGE_PASSED, actual={"rounds": 1, "kinds": []}
    )
    pure = CaseItem(case_id=7, name="case-7", protocol=PROTOCOL_A2A)
    pure.status = CASE_FAILED
    pure.duration_ms = 4200
    pure.tokens = {"total": 300}
    pure.stages["negotiate"] = StageResult(
        "negotiate", STAGE_FAILED, actual={"rounds": 3, "kinds": []}
    )

    pairs = _pairs([a2at, pure])

    assert len(pairs) == 1
    row = pairs[0]
    assert row["caseId"] == 7
    # Every delta is (A2A-T - A2A).
    assert row["roundsDelta"] == -2.0
    assert row["durationDeltaMs"] == -3000.0
    assert row["tokensDelta"] == 600.0
    assert row["sameStatus"] is False
    assert row["protocols"][PROTOCOL_A2A_T]["rounds"] == 1
    assert row["protocols"][PROTOCOL_A2A]["rounds"] == 3
    assert row["comparable"] is True


def test_pairs_flag_a_blocked_case_as_not_comparable() -> None:
    """The two rows of a blocked case send different request text, so the delta is not a delta."""
    a2at = CaseItem(case_id=12, name="case-12", protocol=PROTOCOL_A2A_T)
    a2at.interception = {"followupInput": "retry with the agreed values"}
    pure = CaseItem(case_id=12, name="case-12", protocol=PROTOCOL_A2A)

    row = _pairs([a2at, pure])[0]

    assert row["comparable"] is False
    assert row["protocols"][PROTOCOL_A2A_T]["blocked"] is True
    assert row["protocols"][PROTOCOL_A2A]["blocked"] is False


def test_pairs_skip_cases_that_ran_under_one_protocol() -> None:
    only = CaseItem(case_id=9, name="case-9", protocol=PROTOCOL_A2A_T)

    assert _pairs([only]) == []


def test_a_paired_batch_runs_blocked_cases_under_both_protocols(tmp_path: Path) -> None:
    """Every selected case runs; the console must not drop interception cases in paired mode."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    case = manager._catalog.get(22)
    assert case is not None and is_blocked_case(case)

    created = manager.create(
        case_ids=[1, 22],
        protocols=[PROTOCOL_A2A_T, PROTOCOL_A2A],
        stop_after="send",
        timeout_seconds=2,
    )

    assert created["excludedCaseIds"] == []
    rows = [(item["caseId"], item["protocol"]) for item in created["items"]]
    assert rows == [
        (1, PROTOCOL_A2A_T),
        (1, PROTOCOL_A2A),
        (22, PROTOCOL_A2A_T),
        (22, PROTOCOL_A2A),
    ]


def test_a_single_protocol_batch_keeps_blocked_cases(tmp_path: Path) -> None:
    """Blocked cases are the point of an A2A-T interception run."""
    manager = _manager(tmp_path, _FakeRuns(_finish))

    created = manager.create(
        case_ids=[22],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        timeout_seconds=2,
    )

    assert created["excludedCaseIds"] == []
    assert [item["caseId"] for item in created["items"]] == [22]


# ---------------------------------------------------------------------------
# Concurrent batches and per-item cancellation
# ---------------------------------------------------------------------------


class _GatedRuns(_FakeRuns):
    """RunManager double whose runs stay unfinished until the test releases them.

    The concurrency tests need items that overlap in time; the plain double finishes every run
    immediately, which would make an N-item batch look sequential.
    """

    def __init__(self) -> None:
        super().__init__(_hang)
        self.in_flight = 0
        self.max_in_flight = 0
        self.gates: dict[str, asyncio.Event] = {}

    async def start(self, *args: object, **kwargs: object) -> RunState:
        run = await super().start(*args, **kwargs)  # type: ignore[misc]
        gate = asyncio.Event()
        self.gates[run.run_id] = gate
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        asyncio.create_task(self._release_when_asked(run, gate))
        return run

    async def _release_when_asked(self, run: RunState, gate: asyncio.Event) -> None:
        await gate.wait()
        self.in_flight -= 1
        if run.status == "running":
            _finish(run)

    async def cancel(self, run_id: str) -> bool:
        self.cancelled.append(run_id)
        run = self.runs.get(run_id)
        if run is not None and not run.finished():
            # A real ``RunManager.cancel`` ends the run; the waiter must observe that.
            run.status = "cancelled"
        gate = self.gates.get(run_id)
        if gate is not None:
            gate.set()
        return True

    async def release(self, run_id: str, *, reason: str) -> bool:
        released = await super().release(run_id, reason=reason)
        gate = self.gates.get(run_id)
        if gate is not None:
            gate.set()
        return released

    def open_gate(self, run_id: str) -> None:
        self.gates[run_id].set()

    def open_all(self) -> None:
        for gate in self.gates.values():
            gate.set()


async def _wait_item_status(
    manager: EvalBatchManager,
    batch_id: str,
    index: int,
    expected: str,
    timeout: float = 10.0,
) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        snapshot = manager.get(batch_id)
        assert snapshot is not None
        if snapshot["items"][index]["status"] == expected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"item {index} of {batch_id} did not reach {expected}")


async def _wait_item_run(
    manager: EvalBatchManager,
    batch_id: str,
    index: int,
    *,
    different_from: str = "",
    timeout: float = 10.0,
) -> str:
    """Wait for an item's run id to appear (or change) and return it."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        snapshot = manager.get(batch_id)
        assert snapshot is not None
        run_id = str(snapshot["items"][index]["runId"] or "")
        if run_id and run_id != different_from:
            return run_id
        await asyncio.sleep(0.01)
    raise AssertionError(f"item {index} of {batch_id} did not start a run")


async def _wait_in_flight(runs: _GatedRuns, expected: int, timeout: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if runs.in_flight >= expected:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"only {runs.in_flight} runs were in flight, expected {expected}")


async def _release_all_until_finished(
    manager: EvalBatchManager,
    runs: _GatedRuns,
    batch_id: str,
    timeout: float = 10.0,
) -> None:
    """Open every run gate as it appears until the batch reaches ``finished``."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        runs.open_all()
        snapshot = manager.get(batch_id)
        if snapshot is None or snapshot["status"] == "finished":
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"batch {batch_id} did not finish")


def test_concurrency_defaults_to_one_and_rejects_out_of_range(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate")
    assert created["concurrency"] == DEFAULT_CONCURRENCY == 1

    maximum = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="validate",
        concurrency=MAX_CONCURRENCY,
    )
    assert maximum["concurrency"] == MAX_CONCURRENCY

    for value in (0, MAX_CONCURRENCY + 1, True, 2.0, "3"):
        with pytest.raises(ValueError):
            manager.create(
                case_ids=[1],
                protocols=[PROTOCOL_A2A_T],
                stop_after="validate",
                concurrency=value,  # type: ignore[arg-type]
            )


def test_a_persisted_batch_without_concurrency_loads_as_one(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate", concurrency=4
    )
    batch_id = str(created["batchId"])
    path = tmp_path / "tester" / f"{batch_id}.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document.pop("concurrency", None)
    path.write_text(json.dumps(document), encoding="utf-8")

    reloaded = _manager(tmp_path, _FakeRuns(_finish))
    snapshot = reloaded.get(batch_id)
    assert snapshot is not None
    assert snapshot["concurrency"] == 1


async def test_a_sequential_batch_still_runs_one_item_at_a_time(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = manager.create(case_ids=[1, 2], protocols=[PROTOCOL_A2A_T], stop_after="send")
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_in_flight(runs, 1)

    snapshot = manager.get(batch_id)
    assert snapshot is not None
    assert snapshot["concurrency"] == 1
    assert snapshot["activeIndices"] == [0]
    assert snapshot["currentIndex"] == 0
    assert len(runs.calls) == 1

    runs.open_gate(next(iter(runs.gates)))
    deadline = asyncio.get_running_loop().time() + 10.0
    while len(runs.calls) < 2 and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert len(runs.calls) == 2

    runs.open_all()
    finished = await _wait_status(manager, batch_id, "finished")
    assert runs.max_in_flight == 1
    assert finished["summary"]["passed"] == 2
    assert finished["activeIndices"] == []
    assert finished["currentIndex"] is None


async def test_a_concurrent_batch_runs_three_items_at_once(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1, 2, 3],
        protocols=[PROTOCOL_A2A_T],
        stop_after="send",
        concurrency=3,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_in_flight(runs, 3)

    snapshot = manager.get(batch_id)
    assert snapshot is not None
    assert snapshot["concurrency"] == 3
    assert sorted(snapshot["activeIndices"]) == [0, 1, 2]

    runs.open_all()
    finished = await _wait_status(manager, batch_id, "finished")
    assert runs.max_in_flight == 3
    assert finished["summary"]["passed"] == 3
    assert finished["activeIndices"] == []


async def test_cancelling_one_running_item_leaves_the_others_running(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1, 2],
        protocols=[PROTOCOL_A2A_T],
        stop_after="send",
        concurrency=2,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_in_flight(runs, 2)

    await manager.cancel_item(batch_id, 0)
    await _wait_item_status(manager, batch_id, 0, CASE_CANCELLED)

    snapshot = manager.get(batch_id)
    assert snapshot is not None
    assert snapshot["status"] == "running"
    assert snapshot["items"][0]["status"] == CASE_CANCELLED
    assert snapshot["items"][1]["status"] == CASE_RUNNING

    runs.open_all()
    finished = await _wait_status(manager, batch_id, "finished")
    assert finished["summary"]["cancelled"] == 1
    assert finished["summary"]["passed"] == 1


async def test_cancelling_a_queued_item_skips_it(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = manager.create(case_ids=[1, 2], protocols=[PROTOCOL_A2A_T], stop_after="send")
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_in_flight(runs, 1)

    await manager.cancel_item(batch_id, 1)
    snapshot = manager.get(batch_id)
    assert snapshot is not None
    assert snapshot["items"][1]["status"] == CASE_CANCELLED

    runs.open_all()
    finished = await _wait_status(manager, batch_id, "finished")
    assert len(runs.calls) == 1
    assert finished["summary"]["passed"] == 1
    assert finished["summary"]["cancelled"] == 1


async def test_cancelling_a_batch_cancels_every_active_item(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1, 2, 3],
        protocols=[PROTOCOL_A2A_T],
        stop_after="send",
        concurrency=3,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_in_flight(runs, 3)

    assert await manager.cancel(batch_id) is True
    cancelled = await _wait_status(manager, batch_id, "cancelled")
    assert sorted(runs.cancelled) == ["run-1", "run-2", "run-3"]
    assert {item["status"] for item in cancelled["items"]} == {CASE_CANCELLED}


async def test_a_cancel_during_the_sdk_stage_never_starts_a_run(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="send")
    batch = manager._batches[str(created["batchId"])]
    item = batch.items[0]
    item.cancel_requested = True

    await manager._run_item(batch, 0, item)

    assert runs.calls == []
    assert item.status == CASE_CANCELLED


async def test_a_cancel_arriving_while_the_run_starts_stops_the_run(tmp_path: Path) -> None:
    """The cancel can land inside ``RunManager.start``; the new run must still be stopped."""
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="send")
    batch = manager._batches[str(created["batchId"])]
    item = batch.items[0]

    original_start = runs.start

    async def start_and_cancel(*args: object, **kwargs: object) -> RunState:
        run = await original_start(*args, **kwargs)  # type: ignore[misc]
        item.cancel_requested = True
        return run

    runs.start = start_and_cancel  # type: ignore[method-assign]

    await manager._run_item(batch, 0, item)

    assert runs.cancelled == ["run-1"]
    assert item.status == CASE_CANCELLED


async def test_a_rerun_resets_the_cancel_flag_and_the_active_set(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate", concurrency=2
    )
    batch_id = str(created["batchId"])
    batch = manager._batches[batch_id]
    batch.items[0].status = CASE_CANCELLED
    batch.items[0].cancel_requested = True
    batch.active_indices = [0]

    await manager.rerun_item(batch_id, 0)
    finished = await _wait_status(manager, batch_id, "finished")

    assert finished["items"][0]["status"] == CASE_PASSED
    assert batch.items[0].cancel_requested is False
    assert batch.active_indices == []
    # A single-item rerun is sequential even when the batch is configured for more.
    assert batch.active_concurrency == 1


async def test_retry_keeps_the_batch_concurrency(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = manager.create(
        case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate", concurrency=4
    )
    batch_id = str(created["batchId"])
    manager._batches[batch_id].items[0].status = CASE_FAILED

    retried = await manager.retry(batch_id)

    assert retried["concurrency"] == 4


async def test_a_one_item_batch_ignores_the_concurrency_setting(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = manager.create(
        case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate", concurrency=4
    )
    batch = manager._batches[str(created["batchId"])]

    await manager.start(str(created["batchId"]))
    await _wait_status(manager, str(created["batchId"]), "finished")

    # One item has nothing to overlap with, so it keeps the historical (sequential) behaviour.
    assert batch.active_concurrency == 1


async def test_cancelling_a_modify_item_marks_its_baseline_cancelled(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    item = CaseItem(case_id=1, name="modify", protocol=PROTOCOL_A2A_T)
    item.run_id = "run-main"
    item.baseline = {"runId": "run-base", "status": "running"}

    await manager._cancel_item_runs(item)

    assert runs.cancelled == ["run-main", "run-base"]
    assert item.baseline["status"] == "cancelled"


async def test_a_cancelled_sdk_checkout_does_not_reuse_its_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling the item cannot stop the thread; its client must not go back to the pool."""
    manager = EvalBatchManager(
        runs=_FakeRuns(_finish),  # type: ignore[arg-type]
        catalog=CaseCatalog(),
        protocol_defaults=PROTOCOL_DEFAULTS,
        server_url=None,
        server_auth_token=None,
        runs_dir=tmp_path,
        language="en-US",
        model_mode="live",
        prompt_client=None,
    )
    built: list[Path] = []
    started = threading.Event()
    release = threading.Event()
    real_run_case = service.run_case

    def fake_build(
        env_path: Path | None = None, *, model_mode: str | None = None
    ) -> tuple[Any, Path]:
        del env_path, model_mode
        directory = tmp_path / f"env-{len(built) + 1}"
        directory.mkdir()
        built.append(directory)
        return _PromptClient(), directory

    def blocking_run_case(
        case: Mapping[str, Any],
        client: Any,
        *,
        stop_after: str = "validate",
        language: str = "zh-CN",
    ) -> Any:
        started.set()
        release.wait(timeout=10)
        return real_run_case(case, client, stop_after=stop_after, language=language)

    monkeypatch.setattr(service, "build_client_with_env", fake_build)
    monkeypatch.setattr(service, "run_case", blocking_run_case)

    task = asyncio.create_task(
        manager._run_case_with_client(CASES[1], "validate", None, concurrent=True)
    )
    deadline = asyncio.get_running_loop().time() + 10.0
    while not started.is_set() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert started.is_set()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The retired client is not idle in the pool, so the worker cannot be shared.
    assert manager._prompt_pool["live"].empty() is True

    release.set()
    deadline = asyncio.get_running_loop().time() + 10.0
    second = asyncio.create_task(
        manager._run_case_with_client(CASES[1], "validate", None, concurrent=True)
    )
    await asyncio.wait_for(second, timeout=10.0)

    assert len(built) == 2
    assert manager._prompt_pool["live"].qsize() == 1


async def test_the_concurrent_sdk_stage_pools_clients_per_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent SDK stages must not share one ``A2ATClient`` and must build serially."""
    manager = EvalBatchManager(
        runs=_FakeRuns(_finish),  # type: ignore[arg-type]
        catalog=CaseCatalog(),
        protocol_defaults=PROTOCOL_DEFAULTS,
        server_url=None,
        server_auth_token=None,
        runs_dir=tmp_path,
        language="en-US",
        model_mode="live",
        prompt_client=None,
    )
    built: list[Path] = []
    building = 0
    max_building = 0
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def fake_build(
        env_path: Path | None = None, *, model_mode: str | None = None
    ) -> tuple[Any, Path]:
        del env_path, model_mode
        nonlocal building, max_building
        with lock:
            building += 1
            max_building = max(max_building, building)
        directory = tmp_path / f"env-{len(built) + 1}"
        directory.mkdir()
        built.append(directory)
        with lock:
            building -= 1
        return _PromptClient(), directory

    real_run_case = service.run_case

    def blocking_run_case(
        case: Mapping[str, Any],
        client: Any,
        *,
        stop_after: str = "validate",
        language: str = "zh-CN",
    ) -> Any:
        barrier.wait(timeout=10)
        return real_run_case(case, client, stop_after=stop_after, language=language)

    monkeypatch.setattr(service, "build_client_with_env", fake_build)
    monkeypatch.setattr(service, "run_case", blocking_run_case)

    case = CASES[1]
    outcomes = await asyncio.gather(
        *(
            manager._run_case_with_client(case, "validate", None, concurrent=True)
            for _ in range(4)
        )
    )
    assert all(outcome.error is None for outcome in outcomes)
    assert len(built) == 4
    assert max_building == 1
    assert len(manager._prompt_env_dirs) == 4

    # The next four calls reuse the idle clients instead of building again.
    barrier.reset()
    await asyncio.gather(
        *(
            manager._run_case_with_client(case, "validate", None, concurrent=True)
            for _ in range(4)
        )
    )
    assert len(built) == 4

    manager._close_prompt_pool()
    assert manager._prompt_env_dirs == []
    assert not any(directory.exists() for directory in built)


def _wide(document: dict[str, object]) -> dict[str, Any]:
    """Return a batch document as an untyped mapping so nested assertions stay readable."""
    return cast(dict[str, Any], document)


def _required(document: dict[str, object] | None) -> dict[str, Any]:
    """Return one batch snapshot, failing the test when it is missing."""
    assert document is not None
    return _wide(document)


def test_rounds_default_to_one_and_reject_out_of_range(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = _wide(
        manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate")
    )
    assert created["rounds"] == DEFAULT_ROUNDS == 1
    assert [item["round"] for item in created["items"]] == [1]

    maximum = _wide(
        manager.create(
            case_ids=[1],
            protocols=[PROTOCOL_A2A_T],
            stop_after="validate",
            rounds=MAX_ROUNDS,
        )
    )
    assert maximum["rounds"] == MAX_ROUNDS == 8
    assert [item["round"] for item in maximum["items"]] == list(range(1, MAX_ROUNDS + 1))

    for value in (0, MAX_ROUNDS + 1, True, 2.0, "3"):
        with pytest.raises(ValueError):
            manager.create(
                case_ids=[1],
                protocols=[PROTOCOL_A2A_T],
                stop_after="validate",
                rounds=cast(Any, value),
            )


def test_a_multi_round_batch_cannot_keep_its_tasks(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))

    with pytest.raises(ValueError):
        manager.create(
            case_ids=[1],
            protocols=[PROTOCOL_A2A_T],
            stop_after="validate",
            rounds=2,
            keep_tasks=True,
        )

    single = _wide(
        manager.create(
            case_ids=[1],
            protocols=[PROTOCOL_A2A_T],
            stop_after="validate",
            keep_tasks=True,
        )
    )
    assert single["keepTasks"] is True


def test_rounds_expand_round_major_and_keep_the_single_pass_order(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    single = _wide(
        manager.create(case_ids=[1, 2], protocols=[PROTOCOL_A2A_T], stop_after="send")
    )
    assert [(item["caseId"], item["protocol"]) for item in single["items"]] == [
        (1, PROTOCOL_A2A_T),
        (2, PROTOCOL_A2A_T),
    ]

    multi = _wide(
        manager.create(
            case_ids=[1, 2], protocols=[PROTOCOL_A2A_T], stop_after="send", rounds=2
        )
    )
    assert [(item["round"], item["caseId"], item["protocol"]) for item in multi["items"]] == [
        (1, 1, PROTOCOL_A2A_T),
        (1, 2, PROTOCOL_A2A_T),
        (2, 1, PROTOCOL_A2A_T),
        (2, 2, PROTOCOL_A2A_T),
    ]


async def test_rounds_run_with_a_barrier_between_passes(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = _wide(
        manager.create(
            case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="send", rounds=2
        )
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_in_flight(runs, 1)

    snapshot = _required(manager.get(batch_id))
    assert snapshot["currentRound"] == 1
    assert snapshot["items"][0]["status"] == CASE_RUNNING
    assert snapshot["items"][1]["status"] == CASE_PENDING
    assert len(runs.calls) == 1

    runs.open_gate(next(iter(runs.gates)))
    deadline = asyncio.get_running_loop().time() + 10.0
    while len(runs.calls) < 2 and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert len(runs.calls) == 2

    snapshot = _required(manager.get(batch_id))
    assert snapshot["currentRound"] == 2
    assert snapshot["items"][0]["status"] == CASE_PASSED
    assert snapshot["items"][1]["status"] == CASE_RUNNING

    runs.open_all()
    finished = _wide(await _wait_status(manager, batch_id, "finished"))
    assert finished["summary"]["passed"] == 2
    assert [entry["round"] for entry in finished["roundSummaries"]] == [1, 2]
    assert all(
        entry["summary"]["passed"] == 1 and entry["summary"]["total"] == 1
        for entry in finished["roundSummaries"]
    )
    assert finished["crossRound"] == {"stable": 1, "total": 1}


async def test_cancelling_one_round_leaves_the_other_rounds_running(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = _wide(
        manager.create(
            case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="send", rounds=2
        )
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_in_flight(runs, 1)

    await manager.cancel_item(batch_id, 1)
    snapshot = _required(manager.get(batch_id))
    assert snapshot["items"][1]["status"] == CASE_CANCELLED

    runs.open_all()
    finished = _wide(await _wait_status(manager, batch_id, "finished"))
    assert len(runs.calls) == 1
    assert finished["summary"]["passed"] == 1
    assert finished["summary"]["cancelled"] == 1


async def test_a_rerun_touches_only_its_own_round_row(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = _wide(
        manager.create(
            case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="send", rounds=2
        )
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    finished = _wide(await _wait_status(manager, batch_id, "finished"))
    first_run = finished["items"][0]["runId"]
    second_run = finished["items"][1]["runId"]
    assert finished["items"][1]["round"] == 2

    await manager.rerun_item(batch_id, 1)
    rerun = _wide(await _wait_status(manager, batch_id, "finished"))
    assert rerun["items"][0]["runId"] == first_run
    assert rerun["items"][1]["runId"] != second_run
    assert rerun["items"][1]["round"] == 2


async def test_cancelling_a_multi_round_batch_cancels_every_round(tmp_path: Path) -> None:
    runs = _GatedRuns()
    manager = _manager(tmp_path, runs)
    created = _wide(
        manager.create(
            case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="send", rounds=3
        )
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_in_flight(runs, 1)

    await manager.cancel(batch_id)
    finished = _wide(await _wait_status(manager, batch_id, "cancelled"))
    assert len(runs.calls) == 1
    assert all(item["status"] == CASE_CANCELLED for item in finished["items"])


async def test_retry_keeps_the_round_count_and_retries_only_failed_cases(
    tmp_path: Path,
) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = _wide(
        manager.create(
            case_ids=[1, 2], protocols=[PROTOCOL_A2A_T], stop_after="validate", rounds=2
        )
    )
    batch_id = str(created["batchId"])
    batch = manager._batches[batch_id]
    batch.items[0].status = CASE_FAILED
    batch.items[3].status = CASE_ERROR

    retried = _wide(await manager.retry(batch_id))

    assert retried["rounds"] == 2
    assert retried["keepTasks"] is False
    assert [(item["round"], item["caseId"]) for item in retried["items"]] == [
        (1, 1),
        (1, 2),
        (2, 1),
        (2, 2),
    ]
    assert retried["caseIds"] == [1, 2]


def test_the_round_summaries_count_each_round_and_the_stable_cases(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = _wide(
        manager.create(
            case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate", rounds=2
        )
    )
    batch_id = str(created["batchId"])
    batch = manager._batches[batch_id]
    batch.items[0].status = CASE_PASSED
    batch.items[1].status = CASE_FAILED

    snapshot = _required(manager.get(batch_id))
    assert snapshot["roundSummaries"][0]["summary"]["passed"] == 1
    assert snapshot["roundSummaries"][1]["summary"]["failed"] == 1
    assert snapshot["crossRound"] == {"stable": 0, "total": 1}

    batch.items[1].status = CASE_PASSED
    snapshot = _required(manager.get(batch_id))
    assert snapshot["crossRound"] == {"stable": 1, "total": 1}


def test_a_single_round_batch_reports_no_cross_round_stability(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = _wide(
        manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate")
    )

    assert created["rounds"] == 1
    assert created["currentRound"] == 1
    assert created["roundSummaries"][0]["round"] == 1
    assert created["crossRound"] == {"stable": 0, "total": 0}


def test_a_persisted_multi_round_batch_round_trips(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = _wide(
        manager.create(
            case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate", rounds=2
        )
    )
    batch_id = str(created["batchId"])

    reloaded = _manager(tmp_path, _FakeRuns(_finish))
    snapshot = _required(reloaded.get(batch_id))
    assert snapshot["rounds"] == 2
    assert snapshot["currentRound"] == 1
    assert [item["round"] for item in snapshot["items"]] == [1, 2]
    assert [entry["round"] for entry in snapshot["roundSummaries"]] == [1, 2]


async def test_a_full_flow_item_does_not_run_the_sdk_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full-flow batch lets the run generate and validate the Task-T; no second SDK pass."""
    calls: list[str] = []

    def forbidden_run_case(*args: object, **kwargs: object) -> Any:
        calls.append("run_case")
        raise AssertionError("a full-flow item must not run the SDK preflight")

    monkeypatch.setattr(service, "run_case", forbidden_run_case)
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = _wide(
        manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="send")
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    snapshot = await _wait_status(manager, batch_id, "finished")

    assert calls == []
    assert runs.calls, "the full flow must still start the run"
    # The intent stage is judged from the downstream payload, not from a preflight extraction;
    # the SDK-only task_t/validate stages never exist for a full-flow item.
    items = cast(list[dict[str, Any]], snapshot["items"])
    assert set(items[0]["stages"]) == {"intent", "send"}


async def test_a_validate_only_item_still_runs_the_sdk_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An SDK-only batch starts no run, so the tester must run the three SDK stages itself."""
    calls: list[str] = []
    real_run_case = service.run_case

    def recording_run_case(
        case: Mapping[str, Any],
        client: Any,
        *,
        stop_after: str = "validate",
        language: str = "zh-CN",
    ) -> Any:
        calls.append(stop_after)
        return real_run_case(case, client, stop_after=stop_after, language=language)

    monkeypatch.setattr(service, "run_case", recording_run_case)
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = _wide(
        manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate")
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    snapshot = await _wait_status(manager, batch_id, "finished")

    assert calls == ["validate"]
    assert runs.calls == []
    items = cast(list[dict[str, Any]], snapshot["items"])
    assert {"intent", "task_t", "validate"} <= set(items[0]["stages"])


async def test_the_item_snapshot_exposes_the_langfuse_warning(tmp_path: Path) -> None:
    runs = _FakeRuns(_finish)
    manager = _manager(tmp_path, runs)
    created = _wide(
        manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="send")
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    run = next(iter(runs.runs.values()))
    run.langfuse = {
        "enabled": True,
        "warning": "Langfuse ingestion rejected (HTTP 403): suspended",
    }
    snapshot = _required(manager.get(batch_id))
    assert "HTTP 403" in snapshot["items"][0]["langfuseWarning"]


_NEGOTIATION_MESSAGE = """## Feasibility Negotiation
Reduce the guaranteed throughput target to 2Mbps for 08:00-18:00.
"""


def _message_case() -> dict[str, Any]:
    """Return a negotiation case whose expected server message is pinned."""
    case = copy.deepcopy(CASES[26])
    negotiation = case["expect"]["protocols"]["a2a-t"]["negotiation"]
    negotiation["expected"] = True
    negotiation["expected_rounds"] = 1
    negotiation["kinds"] = ["feasibility"]
    negotiation["messages"] = [[_NEGOTIATION_MESSAGE]]
    return case


def _negotiation_batch(item: CaseItem) -> _Batch:
    return _Batch(
        batch_id="batch",
        case_ids=[item.case_id],
        protocols=[PROTOCOL_A2A_T],
        stop_after="negotiate",
        timeout_seconds=1.0,
        items=[item],
    )


async def _run_negotiate(
    tmp_path: Path,
    *,
    content: str,
    case: Mapping[str, Any] | None = None,
) -> StageResult:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.status = "running"
    run.proposals.append(  # type: ignore[arg-type]
        SimpleNamespace(round=1, kind="feasibility", content=content)
    )
    item = CaseItem(case_id=26, name="case", protocol=PROTOCOL_A2A_T)
    await manager._wait_for_stage(
        run,
        item,
        _negotiation_batch(item),
        ("negotiate",),
        case=case if case is not None else _message_case(),
        timeout_seconds=1.0,
        working_timeout_seconds=1.0,
    )
    return item.stages["negotiate"]


async def test_negotiate_stage_judges_the_expected_server_message(tmp_path: Path) -> None:
    """The case's expected Negotiation-T is compared with the observed proposal content."""
    paraphrased = (
        "## Feasibility Negotiation\n"
        "Please reduce the guaranteed throughput target to 2Mbps between 08:00 and 18:00.\n"
    )

    result = await _run_negotiate(tmp_path, content=paraphrased)

    assert result.status == STAGE_PASSED
    assert result.actual["messages"] == [
        {"round": 1, "kind": "feasibility", "content": paraphrased}
    ]
    assert result.detail is not None
    assert result.detail["messageMatch"]["matched"] is True


async def test_negotiate_stage_fails_on_a_different_server_message(tmp_path: Path) -> None:
    """A message stating another rate fails and points at the diverging round."""
    result = await _run_negotiate(
        tmp_path,
        content="## Feasibility Negotiation\nReduce the target to 4Mbps.\n",
    )

    assert result.status == STAGE_FAILED
    assert [diff["path"] for diff in result.diffs] == ["negotiate.messages[1]"]
    assert "rate:2" in result.diffs[0]["reason"]


async def test_negotiate_stage_keeps_the_round_count_contract(tmp_path: Path) -> None:
    """Without a message expectation only the round count and the kinds are judged."""
    result = await _run_negotiate(tmp_path, content="anything", case=copy.deepcopy(CASES[26]))

    assert "messages" not in result.actual
    assert result.status == STAGE_PASSED


def _round_case(*, expected_rounds: int, kinds: list[str]) -> dict[str, Any]:
    """Return a negotiation case that judges the round count and kinds only."""
    case = copy.deepcopy(CASES[26])
    negotiation = case["expect"]["protocols"]["a2a-t"]["negotiation"]
    negotiation["expected"] = True
    negotiation["expected_rounds"] = expected_rounds
    negotiation["kinds"] = kinds
    return case


async def test_a_round_count_below_the_expectation_is_a_warning_not_a_failure(
    tmp_path: Path,
) -> None:
    """The recorded round count is history; a shorter dialogue that agrees is a deviation."""
    result = await _run_negotiate(
        tmp_path,
        content="anything",
        case=_round_case(expected_rounds=2, kinds=["feasibility"]),
    )

    assert result.status == STAGE_WARNING
    assert "轮次" in result.message


async def test_a_round_count_mismatch_with_a_missing_kind_still_fails(
    tmp_path: Path,
) -> None:
    """A wrong negotiation kind contradicts the case, whatever the round count says."""
    result = await _run_negotiate(
        tmp_path,
        content="anything",
        case=_round_case(expected_rounds=2, kinds=["information"]),
    )

    assert result.status == STAGE_FAILED


async def _run_pure_negotiate(
    tmp_path: Path, case: Mapping[str, Any] | None = None
) -> StageResult:
    """Judge the pure ``a2a`` negotiation block of one case after a direct acceptance."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = RunState(run_id="run", scenario="night", mode=MODE_AUTO, transport="webhook")
    run.status = "running"
    run.remote_task_id = "task-1"
    run.remote_context_id = "ctx-1"
    run.latest_task_state = TASK_STATE_SUBMITTED
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A)
    batch = _Batch(
        batch_id="batch",
        case_ids=[1],
        protocols=[PROTOCOL_A2A],
        stop_after="negotiate",
        timeout_seconds=1.0,
        items=[item],
    )

    await manager._wait_for_stage(
        run,
        item,
        batch,
        ("negotiate",),
        case=case if case is not None else CASES[1],
        timeout_seconds=1.0,
        working_timeout_seconds=1.0,
    )
    return item.stages["negotiate"]


async def test_an_acceptance_before_the_expected_dialogue_is_a_warning(tmp_path: Path) -> None:
    """The vendor accepted the create instead of asking: a deviation to review, not a stall."""
    result = await _run_pure_negotiate(tmp_path)

    assert result.status == STAGE_WARNING
    assert "受理" in result.message


async def test_an_acceptance_with_a_contradicting_kind_still_fails(tmp_path: Path) -> None:
    """Only the missing dialogue is excused; a kind the case rules out stays a failure."""
    case = copy.deepcopy(CASES[1])
    negotiation = case["expect"]["protocols"][PROTOCOL_A2A]["negotiation"]
    negotiation["kinds"] = ["information"]

    result = await _run_pure_negotiate(tmp_path, case=case)

    assert result.status == STAGE_FAILED


def _final_run(*, final_state: str, error: str | None = None) -> RunState:
    run = RunState(run_id="run", scenario="night", mode=MODE_AUTO, transport="sse")
    run.status = "finished"
    run.result = ClientFlowResult(final_state=final_state, error=error)
    run.acceptance_copy = {"Operation type": "Create"}
    run.latest_task_state = TASK_STATE_WORKING
    return run


async def _run_final(tmp_path: Path, run: RunState) -> StageResult:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    item = CaseItem(case_id=1, name="case", protocol=PROTOCOL_A2A_T)
    batch = _Batch(
        batch_id="batch",
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=1.0,
        items=[item],
    )
    await manager._wait_for_stage(
        run,
        item,
        batch,
        ("final",),
        case=CASES[1],
        timeout_seconds=1.0,
        working_timeout_seconds=1.0,
    )
    return item.stages["final"]


async def test_a_final_state_the_vendor_never_pushes_is_a_warning(tmp_path: Path) -> None:
    """An accepted, working Task without a terminal push is not the client's failure."""
    result = await _run_final(
        tmp_path, _final_run(final_state=FINAL_STATE_INCOMPLETE)
    )

    assert result.status == STAGE_WARNING
    assert "未推送终态" in result.message


async def test_a_final_state_the_vendor_reported_as_failed_still_fails(
    tmp_path: Path,
) -> None:
    """A real terminal failure is still red; only an unpushed state is downgraded."""
    result = await _run_final(
        tmp_path,
        _final_run(final_state=FINAL_STATE_TASK_FAILED, error="the task failed"),
    )

    assert result.status == STAGE_FAILED


def _blocked_validation_run(slot_code: str) -> RunState:
    run = RunState(run_id="run", scenario="night", mode=MODE_SCRIPTED, transport="sse")
    run.status = "finished"
    run.traces.append(
        {
            "kind": "task_validation",
            "detail": {
                "verdict": "blocked",
                "reason": slot_code,
                "errors": [
                    {
                        "slotName": "Gain target",
                        "code": slot_code,
                        "message": "the value is not allowed",
                        "facts": {"slot_label": "Gain target", "actual": "20% - 30%"},
                    }
                ],
            },
        }
    )
    return run


def test_validate_stage_judges_the_expected_slot_errors(tmp_path: Path) -> None:
    """The full-flow validation compares the observed slot errors with the case's expectation."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    case = copy.deepcopy(CASES[16])
    case["expect"]["protocols"]["a2a-t"]["slot_errors"] = {
        "mode": "any",
        "expect": [{"code": "slot.constraint_violated", "contains": ["gain"]}],
    }
    item = CaseItem(case_id=16, name="case", protocol=PROTOCOL_A2A_T)

    manager._judge_run_validation(
        item, _blocked_validation_run("slot.constraint_violated"), case
    )

    result = item.stages["validate"]
    assert result.status == STAGE_PASSED
    assert result.detail is not None
    assert result.detail["slotErrorMatch"]["matched"] is True


def test_validate_stage_fails_on_an_unexpected_slot_error(tmp_path: Path) -> None:
    """A block reported for another reason is a mismatch, not a pass on the verdict alone."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    case = copy.deepcopy(CASES[16])
    case["expect"]["protocols"]["a2a-t"]["slot_errors"] = {
        "mode": "cover",
        "expect": [{"code": "slot.constraint_violated"}],
    }
    item = CaseItem(case_id=16, name="case", protocol=PROTOCOL_A2A_T)

    manager._judge_run_validation(
        item, _blocked_validation_run("slot.rule_violation"), case
    )

    result = item.stages["validate"]
    assert result.status == STAGE_FAILED
    assert [diff["path"] for diff in result.diffs] == ["validate.slotErrors[0]"]


def test_validate_stage_records_slot_errors_without_an_expectation(tmp_path: Path) -> None:
    """A case without the block keeps judging the verdict only."""
    manager = _manager(tmp_path, _FakeRuns(_finish))
    item = CaseItem(case_id=16, name="case", protocol=PROTOCOL_A2A_T)

    manager._judge_run_validation(
        item, _blocked_validation_run("slot.rule_violation"), copy.deepcopy(CASES[16])
    )

    result = item.stages["validate"]
    assert result.status == STAGE_PASSED
    assert result.diffs == []
    assert result.detail is not None
    assert "expectedSlotErrors" not in result.detail


def test_an_old_v3_batch_loads_as_a_single_round(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = _wide(
        manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate")
    )
    batch_id = str(created["batchId"])
    path = tmp_path / "tester" / f"{batch_id}.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["schema"] = "tester-report/v3"
    for key in ("rounds", "currentRound", "roundSummaries", "crossRound"):
        document.pop(key, None)
    for item in document["items"]:
        item.pop("round", None)
    path.write_text(json.dumps(document), encoding="utf-8")

    reloaded = _manager(tmp_path, _FakeRuns(_finish))
    snapshot = _required(reloaded.get(batch_id))
    assert snapshot["rounds"] == 1
    assert snapshot["currentRound"] == 1
    assert [item["round"] for item in snapshot["items"]] == [1]


async def test_the_item_keeps_the_langfuse_trace_id_for_the_report(tmp_path: Path) -> None:
    trace_id = "0123456789abcdef0123456789abcdef"

    def builder(run: RunState) -> None:
        _finish(run)
        run.langfuse = {"enabled": True, "traceId": trace_id, "url": "https://lf/trace"}

    manager = _manager(tmp_path, _FakeRuns(builder))
    created = manager.create(
        case_ids=[1],
        protocols=[PROTOCOL_A2A_T],
        stop_after="final",
        timeout_seconds=None,
    )
    batch_id = str(created["batchId"])
    await manager.start(batch_id)
    await _wait_status(manager, batch_id, "finished")

    item = manager.get(batch_id)["items"][0]
    assert item["langfuseTraceId"] == trace_id
    # The first report column is the vendor-facing trace id, not the Langfuse one.
    assert item["traceId"] != trace_id

    persisted = json.loads((tmp_path / "tester" / f"{batch_id}.json").read_text(encoding="utf-8"))
    assert persisted["items"][0]["langfuseTraceId"] == trace_id

    reloaded = _manager(tmp_path, _FakeRuns(_finish))
    assert reloaded.get(batch_id)["items"][0]["langfuseTraceId"] == trace_id


def test_an_old_batch_without_a_langfuse_trace_id_loads_as_empty(tmp_path: Path) -> None:
    manager = _manager(tmp_path, _FakeRuns(_finish))
    created = _wide(
        manager.create(case_ids=[1], protocols=[PROTOCOL_A2A_T], stop_after="validate")
    )
    batch_id = str(created["batchId"])
    path = tmp_path / "tester" / f"{batch_id}.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    for item in document["items"]:
        item.pop("langfuseTraceId", None)
    path.write_text(json.dumps(document), encoding="utf-8")

    reloaded = _manager(tmp_path, _FakeRuns(_finish))
    item = reloaded.get(batch_id)["items"][0]
    assert item["langfuseTraceId"] == ""


async def test_a_finished_run_prefetches_its_langfuse_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str, Path, bool]] = []

    def fake_build(
        config: Any,
        *,
        run_id: str,
        trace_id: str,
        out_root: Path,
        settled: bool = True,
    ) -> tuple[list[object], str]:
        calls.append((run_id, trace_id, out_root, settled))
        return [], ""

    monkeypatch.setattr(service, "build_trace_columns", fake_build)
    monkeypatch.setattr(constants, "TRACE_PREFETCH_DELAY_SECONDS", 0.0)
    manager = _manager(tmp_path, _FakeRuns(_finish))
    manager._trace_config = _langfuse_config()
    trace_id = "0123456789abcdef0123456789abcdef"
    run = SimpleNamespace(
        run_id="run-1",
        finished_at=time.monotonic() - TRACE_SETTLE_SECONDS - 1,
        langfuse={"traceId": trace_id},
    )

    manager._schedule_trace_prefetch(run)  # type: ignore[arg-type]
    await asyncio.gather(*list(manager._trace_prefetch_tasks))

    assert calls == [
        ("run-1", trace_id, tmp_path / "run-1" / "langfuse-export", True)
    ]


async def test_a_run_fetched_too_early_is_cached_unsettled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []

    def fake_build(
        config: Any,
        *,
        run_id: str,
        trace_id: str,
        out_root: Path,
        settled: bool = True,
    ) -> tuple[list[object], str]:
        calls.append(settled)
        return [], ""

    monkeypatch.setattr(service, "build_trace_columns", fake_build)
    monkeypatch.setattr(constants, "TRACE_PREFETCH_DELAY_SECONDS", 0.0)
    manager = _manager(tmp_path, _FakeRuns(_finish))
    manager._trace_config = _langfuse_config()
    run = SimpleNamespace(
        run_id="run-1",
        finished_at=time.monotonic(),
        langfuse={"traceId": "0123456789abcdef0123456789abcdef"},
    )

    manager._schedule_trace_prefetch(run)  # type: ignore[arg-type]
    await asyncio.gather(*list(manager._trace_prefetch_tasks))

    assert calls == [False]


async def test_a_run_without_langfuse_credentials_is_not_prefetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(
        service, "build_trace_columns", lambda *args, **kwargs: calls.append(args)
    )
    manager = _manager(tmp_path, _FakeRuns(_finish))
    run = SimpleNamespace(
        run_id="run-1",
        finished_at=time.monotonic(),
        langfuse={"traceId": "0123456789abcdef0123456789abcdef"},
    )

    manager._schedule_trace_prefetch(run)  # type: ignore[arg-type]
    await asyncio.gather(*list(manager._trace_prefetch_tasks))

    assert calls == []
    assert manager._trace_prefetch_tasks == set()
