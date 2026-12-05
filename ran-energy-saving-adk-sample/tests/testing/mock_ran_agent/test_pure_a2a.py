"""Tests of the extension-free pure A2A negotiation handler."""

from __future__ import annotations

from a2a.server.agent_execution.context import RequestContext
from a2a.server.context import ServerCallContext, UnauthenticatedUser
from a2a.types import Message, Role, SendMessageRequest, Task, TaskState
from a2a_t.core.metadata import TASK_T_EXTENSION_URI
from ossagent.business.scenario import (
    EXAMPLE_REQUESTS,
    KIND_TARGET,
    SCENARIO_INFORMATION,
    SCENARIO_NIGHT,
    SCENARIO_TARGET,
)
from ossagent.decision.pure.policy import (
    pure_answer_for,
    pure_base_target,
    pure_corrected_target,
    render_pure_answer,
)
from shared.models import NegotiationDecision
from shared.run_constants import LANGUAGE_EN
from testing.mock_ran_agent.pure_a2a import PureTaskHandler
from testing.mock_ran_agent.pure_policy import build_demo_pure_policy
from testing.mock_ran_agent.pure_target_policy import parse_target_segments
from testing.mock_ran_agent.server_executor import _report_metadata


def _context(
    text: str,
    *,
    task: Task | None = None,
    task_id: str | None = None,
    context_id: str | None = None,
) -> RequestContext:
    """Build one inbound pure A2A request context."""
    message = Message(
        message_id="pure-1",
        role=Role.ROLE_USER,
        context_id=context_id or "ctx-pure",
    )
    if task is not None:
        message.task_id = task.id
    message.parts.add(text=text)
    call_context = ServerCallContext(
        state={},
        user=UnauthenticatedUser(),
        requested_extensions=set(),
    )
    return RequestContext(
        call_context=call_context,
        request=SendMessageRequest(message=message),
        task_id=task_id or (task.id if task is not None else None),
        context_id=context_id or (task.context_id if task is not None else None),
        task=task,
    )


def _handler(served_region: str = "") -> PureTaskHandler:
    return PureTaskHandler(
        policy=build_demo_pure_policy(LANGUAGE_EN),
        language=LANGUAGE_EN,
        max_rounds=3,
        served_region=served_region,
    )


def _settled_task() -> Task:
    """Build the accepted Task one pure Modify continues."""
    task = Task(id="task-settled", context_id="ctx-pure")
    task.status.state = TaskState.TASK_STATE_WORKING
    return task


async def test_a_complete_request_is_handed_to_the_executor() -> None:
    handler = _handler()
    context = _context(EXAMPLE_REQUESTS[SCENARIO_NIGHT]["en-US"])

    outcome = await handler.handle(context)

    assert outcome.short_circuit is False
    assert outcome.task_request is context
    assert outcome.input_required_task is None


async def test_a_missing_target_opens_an_input_required_task() -> None:
    handler = _handler()

    outcome = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_INFORMATION]["en-US"]))

    task = outcome.input_required_task
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert task.status.message.parts[0].text.startswith(
        "The request does not define the time-segmented guaranteed throughput target"
    )
    pure = handler.state_for(task.id)
    assert pure is not None
    assert pure.kind == "information"
    assert pure.round == 1


async def test_an_information_answer_resumes_with_the_negotiated_target() -> None:
    handler = _handler()
    first = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_INFORMATION]["en-US"]))
    task = first.input_required_task
    assert task is not None

    outcome = await handler.handle(
        _context(
            pure_base_target(LANGUAGE_EN),
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.short_circuit is False
    assert outcome.resume_prompt is not None
    assert "Negotiated guaranteed throughput target" in outcome.resume_prompt
    assert pure_base_target(LANGUAGE_EN) in outcome.resume_prompt
    assert handler.state_for(task.id) is None


async def test_an_overlapping_target_opens_a_target_negotiation() -> None:
    handler = _handler()

    outcome = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_TARGET]["en-US"]))

    task = outcome.input_required_task
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    pure = handler.state_for(task.id)
    assert pure is not None
    assert pure.kind == "target"
    assert pure.proposed_target == pure_corrected_target(LANGUAGE_EN)


async def test_a_pure_modify_is_inspected_like_a_create() -> None:
    """A follow-up is a new business request: an overlap in it must still be negotiated."""
    handler = _handler()
    task = _settled_task()

    outcome = await handler.handle(
        _context(
            "Overlapping guarantee windows: {08:00-12:00,10Mbps}, {11:00-18:00,5Mbps}.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.input_required_task is not None
    assert outcome.input_required_task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "target"


async def test_a_complete_pure_modify_is_executed_on_the_existing_task() -> None:
    """A Modify that needs no negotiation must run, not answer with the Task's current snapshot."""
    handler = _handler()
    task = _settled_task()
    text = "Modify Region A: guarantee {08:00-12:00,10Mbps} and {12:00-18:00,5Mbps}."

    outcome = await handler.handle(
        _context(text, task=task, task_id=task.id, context_id=task.context_id)
    )

    assert outcome.input_required_task is None
    assert outcome.task_request is not None
    assert outcome.resume_prompt is None
    assert outcome.modify_prompt == text


async def test_an_unserved_region_opens_an_information_question() -> None:
    handler = _handler(served_region="A2ATestRegion")

    outcome = await handler.handle(
        _context(
            "Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}."
        )
    )

    task = outcome.input_required_task
    assert task is not None
    assert task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "region"


async def test_the_configured_region_is_served_on_the_pure_hop() -> None:
    handler = _handler(served_region="A2ATestRegion")

    outcome = await handler.handle(
        _context(
            "Enable energy saving in A2ATestRegion. The guaranteed rate is "
            "{00:00-07:00,2Mbps}, {07:00-18:00,10Mbps}, {18:00-24:00,2Mbps}."
        )
    )

    assert outcome.input_required_task is None
    assert outcome.task_request is not None


async def test_a_variant_of_the_configured_region_is_not_served() -> None:
    """A multi-region request names A2ATestRegion3; that is a different region."""
    handler = _handler(served_region="A2ATestRegion")

    outcome = await handler.handle(
        _context(
            "Enable energy saving in A2ATestRegion, A2ATestRegion2, and A2ATestRegion3. "
            "The guaranteed rate is {00:00-07:00,2Mbps}."
        )
    )

    task = outcome.input_required_task
    assert task is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "region"
    question = task.status.message.parts[0].text
    assert "A2ATestRegion3" in question
    assert "Served areas: A2ATestRegion;" in question


async def test_a_pure_modify_naming_an_unserved_region_opens_the_question() -> None:
    handler = _handler(served_region="A2ATestRegion")
    task = _settled_task()

    outcome = await handler.handle(
        _context(
            "Modify Region Z: guarantee {08:00-12:00,10Mbps}.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.input_required_task is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "region"


async def test_a_region_answer_naming_a_served_area_resumes() -> None:
    handler = _handler(served_region="A2ATestRegion")
    first = await handler.handle(
        _context("Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}.")
    )
    task = first.input_required_task
    assert task is not None

    outcome = await handler.handle(
        _context(
            "The region is Region A.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.short_circuit is False
    assert outcome.resume_prompt is not None
    assert "Negotiated region (authoritative): The region is Region A." in outcome.resume_prompt
    assert handler.state_for(task.id) is None


async def test_a_region_answer_naming_an_unserved_area_asks_again() -> None:
    """The client's answer is checked against the served catalog, exactly like A2A-T."""
    handler = _handler(served_region="A2ATestRegion")
    first = await handler.handle(
        _context("Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}.")
    )
    task = first.input_required_task
    assert task is not None

    outcome = await handler.handle(
        _context(
            "The region is Region Z.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    retried = outcome.input_required_task
    assert retried is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.round == 2
    question = retried.status.message.parts[0].text
    assert "Region Z" in question
    assert "Served areas: A2ATestRegion;" in question


async def test_a_region_answer_that_names_no_area_asks_again() -> None:
    handler = _handler(served_region="A2ATestRegion")
    first = await handler.handle(
        _context("Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}.")
    )
    task = first.input_required_task
    assert task is not None

    outcome = await handler.handle(
        _context(
            "Please provide the available value.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    assert outcome.input_required_task is not None


async def test_a_region_negotiation_rejects_after_the_round_budget() -> None:
    handler = _handler(served_region="A2ATestRegion")
    first = await handler.handle(
        _context("Enable energy saving in Region Z. Guarantee {00:00-07:00,2Mbps}.")
    )
    task = first.input_required_task
    assert task is not None

    outcome = first
    for _ in range(3):
        outcome = await handler.handle(
            _context(
                "The region is Region Z.",
                task=task,
                task_id=task.id,
                context_id=task.context_id,
            )
        )
        if outcome.input_required_task is not None:
            task = outcome.input_required_task

    assert outcome.terminal_task is not None
    assert outcome.terminal_task.status.state == TaskState.TASK_STATE_REJECTED
    assert handler.state_for(task.id) is None


async def test_a_prose_target_with_overlapping_windows_opens_a_target_negotiation() -> None:
    """The corpus writes its target in prose ("10 Mbit/s from 08:00 to 12:00")."""
    handler = _handler()
    task = _settled_task()

    outcome = await handler.handle(
        _context(
            "The guaranteed bandwidth needs to be modified to 10 Mbit/s from 08:00 to 12:00 "
            "and 5 Mbit/s from 11:00 to 18:00.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    task = outcome.input_required_task
    assert task is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "target"


async def test_a_prose_long_outage_opens_a_feasibility_question() -> None:
    handler = _handler()
    task = _settled_task()

    outcome = await handler.handle(
        _context(
            "Due to a power outage from 08:00 to 18:00 on Day 2, modify the guaranteed "
            "throughput to 10 Mbps.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )

    task = outcome.input_required_task
    assert task is not None
    state = handler.state_for(task.id)
    assert state is not None
    assert state.kind == "feasibility"


async def test_a_feasibility_answer_above_the_floor_asks_again_and_the_floor_resolves() -> None:
    handler = _handler()
    settled = _settled_task()
    first = await handler.handle(
        _context(
            "Due to a power outage from 08:00 to 18:00 on Day 2, modify the guaranteed "
            "throughput to 10 Mbps.",
            task=settled,
            task_id=settled.id,
            context_id=settled.context_id,
        )
    )
    task = first.input_required_task
    assert task is not None

    still_high = await handler.handle(
        _context(
            "OK, lower the guaranteed throughput to 5Mbps during the outage.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert still_high.input_required_task is task

    resolved = await handler.handle(
        _context(
            "Lower the guaranteed throughput to 2Mbps during the outage.",
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert resolved.modify_prompt is not None
    assert "2Mbps" in resolved.modify_prompt


async def test_a_counter_proposal_gets_a_second_proposal_then_resolves() -> None:
    handler = _handler()
    first = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_TARGET]["en-US"]))
    task = first.input_required_task
    assert task is not None

    counter = await handler.handle(
        _context(
            pure_answer_for(KIND_TARGET, 1, LANGUAGE_EN),
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert counter.input_required_task is task
    state = handler.state_for(task.id)
    assert state is not None
    assert state.round == 2

    resolved = await handler.handle(
        _context(
            pure_answer_for(KIND_TARGET, 2, LANGUAGE_EN),
            task=task,
            task_id=task.id,
            context_id=task.context_id,
        )
    )
    assert resolved.resume_prompt is not None
    assert pure_corrected_target(LANGUAGE_EN) in resolved.resume_prompt


async def test_the_round_budget_rejects_a_non_converging_negotiation() -> None:
    handler = _handler()
    first = await handler.handle(_context(EXAMPLE_REQUESTS[SCENARIO_TARGET]["en-US"]))
    task = first.input_required_task
    assert task is not None

    outcome = first
    for _ in range(3):
        outcome = await handler.handle(
            _context(
                "{00:00~06:00,10Mbps}, {05:00~12:00,20Mbps}",
                task=task,
                task_id=task.id,
                context_id=task.context_id,
            )
        )

    assert outcome.terminal_task is not None
    assert outcome.terminal_task.status.state == TaskState.TASK_STATE_REJECTED


def test_pure_report_metadata_carries_no_a2a_t_keys() -> None:
    metadata = _report_metadata(
        _context(EXAMPLE_REQUESTS[SCENARIO_NIGHT]["en-US"]),
        "summary",
        None,
        pure=True,
    )

    assert TASK_T_EXTENSION_URI not in metadata
    assert "templateUri" not in metadata
    assert "negotiationContext" not in metadata


def test_a_counter_decision_renders_its_counter_proposal() -> None:
    decision = NegotiationDecision(action="counter", rationale="Use a non-overlapping target.")

    assert render_pure_answer(decision) == "Use a non-overlapping target."


def test_an_accept_decision_renders_the_negotiated_target() -> None:
    decision = NegotiationDecision(
        action="accept",
        rationale="Accepted.",
        filled_params={"guaranteedThroughputTarget": "{00:00~06:00,30Mbps}"},
    )

    assert render_pure_answer(decision) == "Set the guaranteed throughput targets: {00:00~06:00,30Mbps}."


def test_a_reject_decision_renders_its_rationale() -> None:
    decision = NegotiationDecision(action="reject", rationale="The target is not feasible.")

    assert render_pure_answer(decision) == "The target is not feasible."


def test_the_vendor_target_notation_parses_for_the_overlap_check() -> None:
    """``{08:00-18:00: 2Mbps}`` is the notation the vendor Task-T carries; it must parse here."""
    segments = parse_target_segments("Time-segmented rate guarantee target: {08:00-18:00: 2Mbps}.")

    assert [(segment.start, segment.end, f"{segment.rate_mbps:g}") for segment in segments] == [
        ("08:00", "18:00", "2")
    ]
