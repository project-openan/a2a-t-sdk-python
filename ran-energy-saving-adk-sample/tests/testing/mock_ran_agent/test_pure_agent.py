"""Model-driven pure A2A request agent.

The pure A2A path must understand a plain request and run the same business checks as the A2A-T
gate, without importing the A2A-T SDK. The tests inject a tiny chat model so the agent's extraction
and its deterministic fallback are both exercised without a live endpoint.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from a2a.server.agent_execution.context import RequestContext
from a2a.server.context import ServerCallContext, UnauthenticatedUser
from a2a.types import Message, Role, SendMessageRequest, Task, TaskState
from langchain_core.messages import AIMessage
from shared.trace import set_global_sink

from testing.mock_ran_agent.ems_knowledge import FINDING_INFORMATION
from testing.mock_ran_agent.pure_a2a import PureTaskHandler
from testing.mock_ran_agent.pure_agent import PureAgentPolicy
from testing.mock_ran_agent.pure_policy import build_demo_pure_agent
from testing.mock_ran_agent.pure_target_policy import PureNegotiationState

_CASE_1 = (
    "Implement energy-saving in A2ATestRegion region, the time range is from 00:00 to 22:00. "
    "Ensuring user experience for 720p video."
)


class _FakeChatModel:
    """Chat model double returning one JSON turn and counting the calls."""

    def __init__(self, payload: dict[str, object] | None = None, *, error: Exception | None = None) -> None:
        self._payload = payload or {}
        self._error = error
        self.calls = 0
        self.model_name = "fake-pure-agent"

    async def ainvoke(self, messages: Any) -> AIMessage:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return AIMessage(content=json.dumps(self._payload))


def _policy(model: Any, *, served_region: str = "A2ATestRegion") -> PureAgentPolicy:
    return PureAgentPolicy(model=model, served_region=served_region, language="en-US")


async def test_case_1_is_accepted_when_the_model_supplies_the_rate() -> None:
    model = _FakeChatModel(
        {
            "operation": "Create",
            "region": "A2ATestRegion",
            "targets": [{"window": "00:00-22:00", "rate": "2Mbps", "rate_mbps": 2.0}],
            "outage_hours": None,
        }
    )

    finding = await _policy(model).inspect(_CASE_1, "en-US")

    assert finding is None
    assert model.calls == 1


async def test_the_model_may_supply_the_rate_from_its_own_knowledge() -> None:
    """The pure agent has no EMS glossary, but its model is not forbidden to know one."""
    model = _FakeChatModel(
        {
            "operation": "Create",
            "region": "A2ATestRegion",
            "targets": [{"window": "00:00-22:00", "rate": "720p video", "rate_mbps": 2.0}],
            "outage_hours": None,
        }
    )

    assert await _policy(model).inspect(_CASE_1, "en-US") is None


async def test_a_model_target_without_a_rate_is_not_a_target() -> None:
    """A phrase alone does not satisfy the target requirement: the rate is still missing."""
    model = _FakeChatModel(
        {
            "operation": "Create",
            "region": "A2ATestRegion",
            "targets": [{"window": "00:00-22:00", "rate": "720p video"}],
            "outage_hours": None,
        }
    )

    finding = await _policy(model).inspect(_CASE_1, "en-US")

    assert finding is not None
    assert finding.kind == FINDING_INFORMATION


async def test_the_agent_publishes_an_llm_span() -> None:
    """The Run Explorer must show the pure A2A agent's model call, like the A2A-T gate."""
    spans: list[Any] = []
    set_global_sink(spans.append)
    model = _FakeChatModel(
        {"operation": "Create", "region": "A2ATestRegion", "targets": [], "outage_hours": None}
    )
    try:
        await _policy(model).inspect(_CASE_1, "en-US")
    finally:
        set_global_sink(None)

    assert any(
        isinstance(span, dict)
        and span.get("kind") == "llm"
        and span.get("stage") == "pure_agent"
        and span.get("side") == "server"
        for span in spans
    )


async def test_inspect_and_operation_for_share_one_model_turn() -> None:
    """The handler asks for the finding and the operation; one model turn serves both."""
    model = _FakeChatModel(
        {
            "operation": "Create",
            "region": "A2ATestRegion",
            "targets": [{"window": "00:00-22:00", "rate": "2Mbps", "rate_mbps": 2.0}],
            "outage_hours": None,
        }
    )
    policy = _policy(model)

    finding = await policy.inspect(_CASE_1, "en-US")
    operation = await policy.operation_for(_CASE_1, "en-US")

    assert finding is None
    assert operation == "Create"
    assert model.calls == 1


async def test_a_request_without_a_target_opens_an_information_question() -> None:
    model = _FakeChatModel(
        {"operation": "Create", "region": "Region A", "targets": [], "outage_hours": None}
    )

    finding = await _policy(model).inspect("Create an energy saving task for Region A.", "en-US")

    assert finding is not None
    assert finding.kind == FINDING_INFORMATION


async def test_the_model_can_supply_a_region_the_regex_misses() -> None:
    model = _FakeChatModel(
        {"operation": "Create", "region": "Region A", "targets": [], "outage_hours": None}
    )

    finding = await _policy(model).inspect(
        "Create an energy saving task in the northern district with a guaranteed rate of 10Mbps.",
        "en-US",
    )

    assert finding is None


async def test_a_model_failure_falls_back_to_the_shared_deterministic_knowledge() -> None:
    """The gateway may be down; the request still gets the same business checks."""
    model = _FakeChatModel(error=TimeoutError("endpoint unavailable"))

    finding = await _policy(model).inspect(
        "Create an energy saving task for A2ATestRegion with guaranteed throughput target "
        "{00:00-22:00,2Mbps}.",
        "en-US",
    )

    assert finding is None


async def test_resolve_merges_the_answer_and_returns_the_negotiated_target() -> None:
    model = _FakeChatModel(
        {"operation": "Create", "region": "Region A", "targets": [], "outage_hours": None}
    )
    state = PureNegotiationState(
        task_id="task-1",
        context_id="ctx-1",
        original_text="Create an energy saving task for Region A.",
        kind="information",
        round=1,
        max_rounds=3,
    )

    resolution = await _policy(model).resolve(
        state, "Set the guaranteed throughput targets: 00:00-22:00→2Mbps.", "en-US"
    )

    assert resolution.kind == "resolved"
    assert resolution.target is not None
    assert "2Mbps" in resolution.target


def _context(text: str, *, task: Task | None = None) -> RequestContext:
    """Build one inbound pure A2A request context."""
    message = Message(message_id="pure-1", role=Role.ROLE_USER, context_id="ctx-pure")
    if task is not None:
        message.task_id = task.id
    message.parts.add(text=text)
    call_context = ServerCallContext(
        state={}, user=UnauthenticatedUser(), requested_extensions=set()
    )
    return RequestContext(
        call_context=call_context,
        request=SendMessageRequest(message=message),
        task_id=task.id if task is not None else None,
        context_id=task.context_id if task is not None else "ctx-pure",
        task=task,
    )


def _settled_task() -> Task:
    task = Task(id="task-settled", context_id="ctx-pure")
    task.status.state = TaskState.TASK_STATE_WORKING
    return task


def test_the_composition_root_builds_the_agent_with_the_served_region() -> None:
    model = _FakeChatModel({})
    config = SimpleNamespace(
        ems_region="A2ATestRegion",
        language="en-US",
        planner_model="fake",
        planner_api_base="",
        planner_api_key="",
        planner_timeout_seconds=1.0,
    )

    policy = build_demo_pure_agent(config, model=model)  # type: ignore[arg-type]

    assert isinstance(policy, PureAgentPolicy)


async def test_the_handler_asks_case_1_for_the_rate_the_a2a_t_template_would_supply() -> None:
    """Without the Task-T glossary the pure A2A handler must negotiate the 720p rate."""
    model = _FakeChatModel(
        {"operation": "Create", "region": "A2ATestRegion", "targets": [], "outage_hours": None}
    )
    handler = PureTaskHandler(
        policy=_policy(model),
        language="en-US",
        max_rounds=3,
        served_region="A2ATestRegion",
    )

    outcome = await handler.handle(_context(_CASE_1))

    assert outcome.input_required_task is not None
    assert outcome.task_request is None


async def test_a_modify_without_a_task_is_rejected_before_any_negotiation() -> None:
    """A Modify cannot start from a question about a Task that does not exist."""
    model = _FakeChatModel(
        {"operation": "Modify", "region": "Region A", "targets": [], "outage_hours": None}
    )
    handler = PureTaskHandler(
        policy=_policy(model), language="en-US", max_rounds=3, served_region="A2ATestRegion"
    )

    outcome = await handler.handle(
        _context(
            "Modify the plan for Site A in Region A with target {08:00-12:00,10Mbps} and "
            "{10:00-18:00,5Mbps}."
        )
    )

    assert outcome.short_circuit is True
    assert outcome.input_required_task is None
    assert outcome.message is not None


async def test_a_modify_follow_up_is_dispatched_as_modify() -> None:
    """The agent's operation fact drives the executor's modify path, not a second create."""
    model = _FakeChatModel(
        {"operation": "Modify", "region": "Region A", "targets": [], "outage_hours": None}
    )
    handler = PureTaskHandler(
        policy=_policy(model), language="en-US", max_rounds=3, served_region="A2ATestRegion"
    )
    task = _settled_task()

    outcome = await handler.handle(
        _context(
            "Modify the energy-saving plan for Site A in Region A; keep 10Mbps.",
            task=task,
        )
    )

    assert outcome.modify_prompt is not None
    assert outcome.resume_prompt is None


async def test_a_modify_request_without_an_existing_task_is_rejected() -> None:
    model = _FakeChatModel(
        {"operation": "Modify", "region": "Region A", "targets": [], "outage_hours": None}
    )
    handler = PureTaskHandler(
        policy=_policy(model), language="en-US", max_rounds=3, served_region="A2ATestRegion"
    )

    outcome = await handler.handle(
        _context("Modify the energy-saving plan for Site A in Region A; keep 10Mbps.")
    )

    assert outcome.short_circuit is True
    assert outcome.message is not None
    assert "must continue an existing" in "".join(
        part.text for part in outcome.message.parts
    )


async def test_resolve_retries_while_the_round_budget_allows_it() -> None:
    model = _FakeChatModel(
        {"operation": "Create", "region": "Region A", "targets": [], "outage_hours": None}
    )
    state = PureNegotiationState(
        task_id="task-1",
        context_id="ctx-1",
        original_text="Create an energy saving task for Region A.",
        kind="information",
        round=1,
        max_rounds=3,
    )

    resolution = await _policy(model).resolve(state, "Not sure.", "en-US")

    assert resolution.kind == "retry"
    assert resolution.question
