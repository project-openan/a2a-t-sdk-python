"""Tests of the pure A2A client flow and its INPUT_REQUIRED continuation."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from a2a.client.client import ClientCallContext
from a2a.types import SendMessageRequest
from ossagent.a2a.a2at_client.protocol.pure_view import KIND_UNTAGGED, pure_proposal_view
from ossagent.a2a.a2at_client.flow.pure_client_flow import (
    is_empty_vendor_question,
    run_pure_client_flow,
)
from ossagent.run.state import RunState
from ossagent.run.transcript import NegotiationTranscript
from data_model.run_constants import (
    FINAL_STATE_INCOMPLETE,
    FINAL_STATE_NEGOTIATION_ENDED,
    FINAL_STATE_TASK_COMPLETED,
)


class _FakeTransport:
    """Return pre-built event batches and record every request."""

    def __init__(self, batches: list[list[dict[str, object]]]) -> None:
        self._batches = list(batches)
        self.requests: list[tuple[SendMessageRequest, ClientCallContext]] = []

    async def send(
        self,
        request: SendMessageRequest,
        call_context: ClientCallContext,
    ) -> list[dict[str, object]]:
        self.requests.append((request, call_context))
        if not self._batches:
            return []
        return self._batches.pop(0)


def _input_required(*, round_number: int = 1) -> dict[str, object]:
    return {
        "kind": "status",
        "task_id": "task-1",
        "context_id": "ctx-1",
        "state": "TASK_STATE_INPUT_REQUIRED",
        "text": "Please provide the target.",
        "metadata": {
            "pure": {
                "kind": "negotiation",
                "phase": "information",
                "round": round_number,
                "maxRounds": 3,
            }
        },
    }


def _completed() -> dict[str, object]:
    return {
        "kind": "status",
        "task_id": "task-1",
        "context_id": "ctx-1",
        "state": "TASK_STATE_COMPLETED",
        "text": "RAN energy-saving task completed.",
    }


async def test_a_first_message_can_continue_an_existing_task() -> None:
    """A pure Modify is a standard A2A continuation: the first message carries the peer's ids."""
    transport = _FakeTransport([[_completed()]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Modify the rate to 10 Mbps.",
        task_id="outer-1",
        context_id="outer-ctx",
    )

    assert result.final_state == FINAL_STATE_TASK_COMPLETED
    first_request, _ = transport.requests[0]
    assert first_request.message.task_id == "outer-1"
    assert first_request.message.context_id == "outer-ctx"
    assert first_request.message.parts[0].text == "Modify the rate to 10 Mbps."


async def test_a_plain_question_without_ids_is_answered_on_the_run_target() -> None:
    """The vendor's standalone question may carry no ids; the answer keeps the Task identity."""
    question = {"kind": "message", "text": "What rate?", "metadata": {}}
    transport = _FakeTransport([[question], [_completed()]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Modify the rate.",
        task_id="vendor-task",
        context_id="vendor-ctx",
        plain_questions=True,
        message_ends_flow=False,
        answer=lambda event: "2Mbps",
    )

    assert result.final_state == FINAL_STATE_TASK_COMPLETED
    answer_request, _ = transport.requests[1]
    assert answer_request.message.task_id == "vendor-task"
    assert answer_request.message.context_id == "vendor-ctx"


async def test_a_plain_message_does_not_end_a_direct_hop_flow() -> None:
    """A direct vendor hop keeps working after answering; only a Task state ends the flow."""
    question = {"kind": "message", "text": "What rate?", "metadata": {}}
    working = {
        "kind": "status",
        "task_id": "vendor-task",
        "context_id": "vendor-ctx",
        "state": "TASK_STATE_WORKING",
    }
    transport = _FakeTransport([[question], [working]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Modify the rate.",
        task_id="vendor-task",
        context_id="vendor-ctx",
        plain_questions=True,
        message_ends_flow=False,
        answer=lambda event: "2Mbps",
    )

    assert result.final_state == FINAL_STATE_INCOMPLETE


async def test_a_plain_message_still_ends_the_proxy_flow() -> None:
    """The relayed plain answer keeps its historical negotiation-end meaning."""
    transport = _FakeTransport([[{"kind": "message", "text": "Done.", "metadata": {}}]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a task.",
    )

    assert result.final_state == FINAL_STATE_NEGOTIATION_ENDED


async def test_the_flow_continues_the_same_task_after_input_required() -> None:
    transport = _FakeTransport([[_input_required()], [_completed()]])
    spans: list[dict[str, object]] = []

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "Use {00:00~06:00,10Mbps}.",
        trace_sink=spans.append,
    )

    assert result.final_state == FINAL_STATE_TASK_COMPLETED
    assert len(transport.requests) == 2
    first_request, first_context = transport.requests[0]
    assert first_request.message.parts[0].text == "Create a RAN energy saving task."
    assert first_context.service_parameters == {"A2A-Extensions": ""}

    follow_up, follow_context = transport.requests[1]
    assert follow_up.message.task_id == "task-1"
    assert follow_up.message.context_id == "ctx-1"
    assert follow_up.message.parts[0].text == "Use {00:00~06:00,10Mbps}."
    assert follow_context.service_parameters == {"A2A-Extensions": ""}
    assert len(spans) == 2
    assert all(span["detail"]["protocol"] == "pure" for span in spans)


async def test_the_messages_carry_no_sample_or_extension_metadata() -> None:
    """The run correlation travels on headers, so a standard A2A message stays clean."""
    transport = _FakeTransport([[_input_required()], [_completed()]])

    await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "Use {00:00~06:00,10Mbps}.",
    )

    first_request, _ = transport.requests[0]
    follow_up, _ = transport.requests[1]
    assert set(first_request.message.metadata) == set()
    assert set(follow_up.message.metadata) == set()


async def test_the_default_answer_uses_the_server_proposal() -> None:
    proposal = "{00:00~17:30,10Mbps}, {17:30~23:00,20Mbps}, {23:00~24:00,10Mbps}"
    event = _input_required()
    event["metadata"] = {"pure": {"kind": "negotiation", "phase": "target", "proposal": proposal}}
    transport = _FakeTransport([[event], [_completed()]])

    await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
    )

    assert transport.requests[1][0].message.parts[0].text == proposal


async def test_no_answer_stops_the_flow() -> None:
    transport = _FakeTransport([[_input_required()]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "",
    )

    assert len(transport.requests) == 1
    assert result.final_state != FINAL_STATE_TASK_COMPLETED


async def test_a_structured_receipt_is_not_answered() -> None:
    """A completed Modify arrives as INPUT_REQUIRED with its payload and no negotiation metadata."""
    receipt = {
        "kind": "status",
        "task_id": "task-1",
        "context_id": "ctx-1",
        "state": "TASK_STATE_INPUT_REQUIRED",
        "text": (
            'Task modification succeeded{"Operation type":"Modify",'
            '"Energy saving region":"A2ATestRegion"}'
        ),
    }
    transport = _FakeTransport([[receipt]])
    answers: list[str] = []

    def answer(event: dict[str, object]) -> str:
        del event
        answers.append("should not be used")
        return "should not be used"

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Modify the rate.",
        answer=answer,
    )

    assert answers == []
    assert len(transport.requests) == 1
    assert result.final_state == FINAL_STATE_INCOMPLETE
    assert result.error is None


async def test_a_receipt_prefix_is_not_answered_without_a_payload() -> None:
    receipt = {
        "kind": "status",
        "task_id": "task-1",
        "context_id": "ctx-1",
        "state": "TASK_STATE_INPUT_REQUIRED",
        "text": "Task modification succeeded.",
    }
    transport = _FakeTransport([[receipt]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Modify the rate.",
        answer=lambda event: "should not be used",
    )

    assert len(transport.requests) == 1
    assert result.final_state == FINAL_STATE_INCOMPLETE


def _empty_input_required() -> dict[str, object]:
    """The vendor's bare answer: the right state, no question, and no new timestamp."""
    return {
        "kind": "status",
        "task_id": "task-1",
        "context_id": "ctx-1",
        "state": "TASK_STATE_INPUT_REQUIRED",
        "timestamp": "2026-11-24T08:00:46.197279801Z",
    }


async def test_a_question_the_vendor_left_empty_is_an_ems_bug_not_an_answer() -> None:
    """Answering a bare INPUT_REQUIRED invents a question; the vendor answers it with 409."""
    transport = _FakeTransport([[_empty_input_required()]])
    answers: list[str] = []
    spans: list[dict[str, object]] = []

    def answer(event: dict[str, object]) -> str:
        del event
        answers.append("invented")
        return "invented"

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=answer,
        trace_sink=spans.append,
    )

    assert answers == []
    assert len(transport.requests) == 1
    assert result.final_state == FINAL_STATE_INCOMPLETE
    assert result.error is not None
    assert result.error.startswith("EMS 侧 bug")
    assert "第 1 轮" in result.error
    note = next(span for span in spans if span.get("kind") == "ems_bug_empty_question")
    assert note["detail"]["vendorDefect"] is True


def test_an_empty_question_is_recognised_by_the_public_helper() -> None:
    assert is_empty_vendor_question(_empty_input_required()) is True


def test_a_question_with_text_is_not_an_empty_vendor_question() -> None:
    assert is_empty_vendor_question(_input_required()) is False


def test_a_receipt_without_a_question_is_not_an_empty_vendor_question() -> None:
    """A receipt carries no question either, but it ends the flow by design."""
    receipt = _empty_input_required()
    receipt["text"] = (
        'Task modification succeeded{"Operation type":"Modify",'
        '"Energy saving region":"A2ATestRegion"}'
    )

    assert is_empty_vendor_question(receipt) is False


async def test_an_exhausted_round_budget_records_why_it_stopped() -> None:
    """A vendor that keeps asking must not leave the run silent about the unanswered question."""
    transport = _FakeTransport(
        [
            [_input_required(round_number=1)],
            [_input_required(round_number=2)],
            [_input_required(round_number=3)],
            [_input_required(round_number=4)],
        ]
    )
    spans: list[dict[str, object]] = []
    answers = iter(["10Mbps", "5Mbps", "2Mbps"])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        # Each round concedes a further step: a repeated answer stops the loop earlier now.
        answer=lambda event: next(answers),
        max_rounds=3,
        trace_sink=spans.append,
    )

    assert len(transport.requests) == 4
    assert result.error is not None
    assert "3" in result.error and "轮" in result.error
    note = next(span for span in spans if span.get("kind") == "round_budget_exhausted")
    assert note["detail"]["maxRounds"] == 3
    assert note["detail"]["unanswered"] is True


async def test_a_converged_negotiation_leaves_no_budget_note() -> None:
    transport = _FakeTransport([[_input_required()], [_completed()]])
    spans: list[dict[str, object]] = []

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "Use {00:00~06:00,10Mbps}.",
        trace_sink=spans.append,
    )

    assert result.error is None
    assert all(span.get("kind") != "round_budget_exhausted" for span in spans)


async def test_an_exhausted_answer_script_records_why_it_stopped() -> None:
    """The run keeps the receipt and says which round nobody could answer."""
    transport = _FakeTransport(
        [[_input_required(round_number=1)], [_input_required(round_number=2)]]
    )
    remaining = ["Use {00:00~06:00,10Mbps}."]

    def answer(event: dict[str, object]) -> str:
        del event
        return remaining.pop(0) if remaining else ""

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=answer,
    )

    assert len(transport.requests) == 2
    assert result.final_state == FINAL_STATE_INCOMPLETE
    assert result.error is not None
    assert "第 2 轮" in result.error


async def test_input_required_without_sample_metadata_is_still_detected() -> None:
    """A real EMS returns a standard A2A status without the sample's ``pure`` metadata."""
    event = _input_required()
    event["metadata"] = {}
    transport = _FakeTransport([[event], [_completed()]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "Use {00:00~06:00,10Mbps}.",
    )

    assert result.final_state == FINAL_STATE_TASK_COMPLETED
    assert len(transport.requests) == 2
    assert transport.requests[1][0].message.task_id == "task-1"


async def test_an_async_answer_callback_is_awaited() -> None:
    transport = _FakeTransport([[_input_required()], [_completed()]])

    async def answer(event: dict[str, object]) -> str:
        del event
        return "Use {00:00~06:00,10Mbps}."

    await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=answer,
    )

    assert transport.requests[1][0].message.parts[0].text == "Use {00:00~06:00,10Mbps}."


async def test_followup_can_carry_only_the_context_id() -> None:
    transport = _FakeTransport([[_input_required()], [_completed()]])

    await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "Use {00:00~06:00,10Mbps}.",
        followup="context",
    )

    follow_up = transport.requests[1][0]
    assert follow_up.message.task_id == ""
    assert follow_up.message.context_id == "ctx-1"


async def test_followup_can_carry_only_the_task_id() -> None:
    transport = _FakeTransport([[_input_required()], [_completed()]])

    await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "Use {00:00~06:00,10Mbps}.",
        followup="task",
    )

    follow_up = transport.requests[1][0]
    assert follow_up.message.task_id == "task-1"
    assert follow_up.message.context_id == ""


def _plain_question() -> dict[str, object]:
    """The vendor EMS answers a pure request with a plain text question, not a Task."""
    return {
        "kind": "message",
        "message_id": "question-1",
        "context_id": "ctx-1",
        "text": (
            "## Information Negotiation\nPlease supplement the relevant content.\n\n"
            "## Required Information Items\n1. Energy saving region: not recognized."
        ),
    }


async def test_a_plain_text_question_is_answered_when_enabled() -> None:
    transport = _FakeTransport([[_plain_question()], [_completed()]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "Region A",
        plain_questions=True,
    )

    assert result.final_state == FINAL_STATE_TASK_COMPLETED
    assert len(transport.requests) == 2
    follow_up, _ = transport.requests[1]
    assert follow_up.message.parts[0].text == "Region A"
    # The question carried no task id, so the answer continues the context only.
    assert follow_up.message.task_id == ""
    assert follow_up.message.context_id == "ctx-1"


async def test_a_plain_text_question_is_terminal_when_not_enabled() -> None:
    transport = _FakeTransport([[_plain_question()]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "Region A",
    )

    assert result.final_state == FINAL_STATE_NEGOTIATION_ENDED
    assert len(transport.requests) == 1


async def test_an_approval_input_required_is_not_answered() -> None:
    event = _input_required()
    event["metadata"] = {"pure": {"kind": "approval", "phase": "approval", "round": 1}}
    transport = _FakeTransport([[event]])

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "should not be sent",
    )

    assert len(transport.requests) == 1
    assert result.final_state != FINAL_STATE_TASK_COMPLETED


def test_the_proposal_view_is_untagged_and_keeps_the_forwarded_kind_as_provenance() -> None:
    event = {
        "kind": "status",
        "context_id": "ctx-1",
        "text": "Which target rate?",
        "metadata": {
            "pure": {
                "hop": "oss",
                "kind": "negotiation",
                "phase": "question",
                "negotiationKind": "target",
                "round": 2,
                "maxRounds": 3,
            }
        },
    }

    propose, session = pure_proposal_view(event)

    assert propose.kind == KIND_UNTAGGED
    assert (propose.parameters or {}).get("forwardedKind") == "target"
    assert (propose.parameters or {}).get("pureConcession") is None
    assert session.round == 2
    assert session.max_rounds == 3


def test_an_unlabelled_question_uses_the_answered_count_as_its_round() -> None:
    event = {
        "kind": "status",
        "context_id": "ctx-1",
        "text": "Which region?",
        "metadata": {"pure": {"kind": "negotiation", "phase": "question"}},
    }

    propose, session = pure_proposal_view(event, fallback_round=2)

    assert propose.kind == KIND_UNTAGGED
    assert session.round == 2


def test_the_case_30_question_is_untagged_and_marks_the_concession_fact() -> None:
    event = {
        "kind": "message",
        "context_id": "ctx-1",
        "text": (
            "The requested power outage scenario (08:00-10:00 and 15:00-18:00) conflicts with "
            "the feasibility constraints. Please confirm the rate you want to use for the power "
            "outage period."
        ),
    }

    propose, _ = pure_proposal_view(event)

    assert propose.kind == KIND_UNTAGGED
    assert (propose.parameters or {}).get("pureConcession") is True


def test_a_target_correction_carries_no_concession_fact() -> None:
    event = {
        "kind": "message",
        "context_id": "ctx-1",
        "text": (
            "Overlapping time periods in the rate guarantee target prevent determining a unique "
            "target for the overlap."
        ),
    }

    propose, _ = pure_proposal_view(event)

    assert propose.kind == KIND_UNTAGGED
    assert propose.parameters is None


def test_a_target_correction_that_asks_to_confirm_carries_no_concession_fact() -> None:
    event = {
        "kind": "message",
        "context_id": "ctx-1",
        "text": (
            "Overlapping time periods in the rate guarantee target prevent determining a unique "
            "target for the overlap. Please confirm."
        ),
    }

    propose, _ = pure_proposal_view(event)

    assert propose.kind == KIND_UNTAGGED
    assert propose.parameters is None


def test_an_entity_question_carries_no_concession_fact() -> None:
    event = {
        "text": "The requested area is not served. Please choose the area.",
        "metadata": {"pure": {"kind": "negotiation", "phase": "region"}},
    }

    propose, _ = pure_proposal_view(event)

    assert propose.kind == KIND_UNTAGGED
    assert propose.parameters == {"forwardedPhase": "region"}


def test_an_information_question_without_metadata_is_untagged() -> None:
    event = {"kind": "message", "context_id": "ctx-1", "text": "Which region?"}

    propose, _ = pure_proposal_view(event)

    assert propose.kind == KIND_UNTAGGED
    assert propose.parameters is None


def _run_state(tmp_path: Path) -> RunState:
    """One in-memory run that applies the same dedupe the Web UI and tester do."""
    run = RunState(run_id="run-pure", scenario="information", mode="auto", transport="sse")
    run.transcript = NegotiationTranscript(
        scenario="information",
        language="en-US",
        model_mode="live",
        mode="auto",
        transport="sse",
        runs_dir=tmp_path,
    )
    return run


async def test_each_sent_pure_message_keeps_its_own_trace_row(tmp_path: Path) -> None:
    """Three sends must survive the dedupe by span id: the Exchanges tab reads these rows."""
    spans: list[dict[str, object]] = []
    transport = _FakeTransport(
        [[_input_required(round_number=1)], [_input_required(round_number=2)], [_completed()]]
    )

    answers = iter(["The area is Region A.", "Keep the area as Region A."])

    await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Save energy in Region A from 00:00 to 07:00 at 2 Mbps.",
        # The two answer rounds must differ; an identical repeat now stops before sending.
        answer=lambda event: next(answers),
        trace_sink=spans.append,
    )

    sent = [span for span in spans if span["kind"] == "message_sent"]
    assert len(sent) == 3
    assert len({span["spanId"] for span in sent}) == 3

    run = _run_state(tmp_path)
    for span in spans:
        run.record_trace(span)
    kept = [span for span in run.traces if span["kind"] == "message_sent"]
    assert len(kept) == 3


async def test_a_repeated_question_stops_before_resending_the_same_answer() -> None:
    """A vendor repeating itself must not cost another identical message (run 4673925a)."""
    transport = _FakeTransport(
        [[_input_required(round_number=1)], [_input_required(round_number=2)], [_completed()]]
    )
    spans: list[dict[str, object]] = []

    result = await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Create a RAN energy saving task.",
        answer=lambda event: "Lower the rate to 5Mbps.",
        trace_sink=spans.append,
    )

    assert len(transport.requests) == 2  # the request plus one answer, not the repeated one
    assert result.error is not None and "重复" in result.error
    note = next(span for span in spans if span.get("kind") == "answer_repeated")
    assert note["detail"]["question"] == "Please provide the target."
    assert note["detail"]["answer"] == "Lower the rate to 5Mbps."


async def test_an_unanswered_question_records_what_was_asked_and_why() -> None:
    class _SilentAnswer:
        last_skip_reason = "the model returned accept and no grounded value is left"

        def __call__(self, event: dict[str, object]) -> str:
            del event
            return ""

    spans: list[dict[str, object]] = []
    transport = _FakeTransport([[_input_required(round_number=1)]])

    await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Save energy.",
        answer=_SilentAnswer(),
        trace_sink=spans.append,
    )

    note = next(span for span in spans if span["kind"] == "answer_unavailable")
    detail = note["detail"]
    assert isinstance(detail, dict)
    assert detail["question"] == "Please provide the target."
    assert detail["skipReason"] == "the model returned accept and no grounded value is left"
    assert "第 1 轮" in str(detail["reason"])


async def test_a_non_empty_answer_records_its_grounding_annotations() -> None:
    """Annotations are trace evidence; they must not change or suppress the sent reply."""

    class _AnnotatedAnswer:
        last_guard_notes = ["ungrounded region='InventedRegion': no source"]

        def __call__(self, event: dict[str, object]) -> str:
            del event
            return "The region is InventedRegion."

    spans: list[dict[str, object]] = []
    transport = _FakeTransport([[_input_required(round_number=1)], [_completed()]])

    await run_pure_client_flow(
        transport=transport,  # type: ignore[arg-type]
        user_request="Save energy.",
        answer=_AnnotatedAnswer(),
        trace_sink=spans.append,
    )

    note = next(span for span in spans if span["kind"] == "decision_annotated")
    detail = note["detail"]
    assert isinstance(detail, dict)
    assert detail["notes"] == ["ungrounded region='InventedRegion': no source"]
    assert detail["answer"] == "The region is InventedRegion."
    assert transport.requests[-1][0].message.parts[0].text == "The region is InventedRegion."


async def test_an_unanswered_question_is_also_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The flow note is full-level trace evidence only; the instance log must state it too."""
    transport = _FakeTransport([[_input_required(round_number=1)]])

    with caplog.at_level(logging.WARNING, logger="ran_energy_saving.pure_client_flow"):
        await run_pure_client_flow(
            transport=transport,  # type: ignore[arg-type]
            user_request="Save energy.",
            answer=lambda event: "",
            trace_sink=lambda span: None,
        )

    assert "answer_unavailable" in caplog.text
    assert "round=1" in caplog.text


def test_the_case_28_echo_question_keeps_the_concession_fact() -> None:
    """The EMS restates the current targets; that must not hide the plan-less concession."""
    event = {
        "kind": "message",
        "context_id": "ctx-1",
        "text": (
            "Not feasible, please confirm.\n"
            "The task is to modify the guaranteed bandwidth for LTE_RF_1039 and "
            "NRDT_Peru_102_63_21_15 in A2ATestRegion during a power outage scenario (08:00–18:00).\n"
            "Current targets:\n"
            "- 10 Mbps from 08:00 to 11:00\n"
            "- 5 Mbps from 11:00 to 18:00\n"
            "Please confirm whether you still want to proceed with these targets, or provide "
            "adjusted rates/time ranges that are feasible."
        ),
    }

    propose, _ = pure_proposal_view(event)

    assert propose.kind == KIND_UNTAGGED
    assert (propose.parameters or {}).get("pureConcession") is True


def test_the_case_28_proposed_rates_echo_keeps_the_concession_fact() -> None:
    """The EMS lists the client's own rates under Current setup; it is still a concession ask."""
    event = {
        "kind": "message",
        "context_id": "ctx-1",
        "text": (
            "Not feasible, please confirm. The requested values need a small adjustment before "
            "this task can continue.\n\n"
            "Task: Modify energy-saving settings for LTE_RF_1039 and NRDT_Peru_102_63_21_15 in "
            "A2ATestRegion during a power outage from 08:00 to 18:00.\n\n"
            "Current setup:\n"
            "- Sites: LTE_RF_1039, NRDT_Peru_102_63_21_15\n"
            "- Scenario: Power outage (08:00–18:00)\n"
            "- Proposed rates:\n"
            "  - 10 Mbps from 08:00–12:00\n"
            "  - 5 Mbps from 12:00–18:00\n\n"
            "Please provide the corrected rate and time range in the format:\n"
            "- Rate: <rate in Mbps>\n"
            "- Time range: <HH:MM–HH:MM>\n\n"
            "I will merge your values, re-validate, and submit the task once it passes."
        ),
    }

    propose, _ = pure_proposal_view(event)

    assert propose.kind == KIND_UNTAGGED
    assert (propose.parameters or {}).get("pureConcession") is True
