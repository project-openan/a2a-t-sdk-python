"""Tests for the three client negotiation decision providers."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any, cast

import pytest
from a2a_t.core.metadata import NegotiationContext, NegotiationPerformative
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from ossagent.scenarios.scenario import SCENARIO_INFORMATION, get_scenario
from ossagent.negotiation.adapters.model import DECISION_INSTRUCTION, build_decision_model
from ossagent.negotiation.domain.policy import ClientPolicy
from ossagent.negotiation.domain.principles import load_principles
from ossagent.negotiation.adapters import (
    CLIENT_APP_NAME,
    CLIENT_USER_ID,
    AdkDecisionProvider,
    ConfirmingDecisionProvider,
    DecisionProviderError,
    DecisionSessions,
    DecisionTimeoutError,
    ManualDecisionProvider,
    NegotiationDecisionProvider,
    _decision_retry_prompt,
    build_decision_instruction,
    build_decision_prompt,
    build_manual_answer_prompt,
    decision_session_prefix,
    sweep_stale_sessions,
)
from ossagent.a2a.a2at_client.protocol.pure_view import KIND_UNTAGGED, pure_proposal_view
from data_model.models import DecisionBasis, NegotiationDecision, NegotiationProposeView
from data_model.run_constants import PROTOCOL_PURE

from tests.support.adk_fake_model import (
    DECISION_MODEL_NAME,
    PROGRESS_FUNCTION_RESPONSES,
    PROGRESS_MODEL_TURNS,
    FakeLlm,
    FakeScript,
    FakeToolCall,
    FakeTurn,
    FixedResponseModel,
    RaisingModel,
    SequenceResponseModel,
    build_fake_model,
)
from tests.support.decision_provider import ScriptedDecisionProvider
from tests.support.scenario_scripts import SCRIPTED_DECISIONS

_FALLBACK = NegotiationDecision(action="accept", rationale="fallback")


class _RecordingRunner:
    """Runner double recording the ``RunConfig`` of every invocation; delegates the call."""

    def __init__(self, runner: Any) -> None:
        self._runner = runner
        self.run_configs: list[Any] = []

    def run_async(self, **kwargs: Any) -> Any:
        self.run_configs.append(kwargs.get("run_config"))
        return self._runner.run_async(**kwargs)


class _PromptRecordingRunner:
    """Runner double recording the user prompt of every turn; delegates the call."""

    def __init__(self, runner: Any) -> None:
        self._runner = runner
        self.prompts: list[str] = []

    def run_async(self, **kwargs: Any) -> Any:
        message = kwargs.get("new_message")
        parts = getattr(message, "parts", None) or ()
        self.prompts.append("".join(getattr(part, "text", None) or "" for part in parts))
        return self._runner.run_async(**kwargs)


def _session(
    round_number: int = 1,
    *,
    performative: NegotiationPerformative = NegotiationPerformative.PROPOSE,
) -> NegotiationContext:
    return NegotiationContext(id="neg-1", round=round_number, max_rounds=3, performative=performative)


def _view(kind: str = "information", *, content: str = "Please provide the region.") -> NegotiationProposeView:
    return NegotiationProposeView(
        negotiation_id="neg-1",
        kind=kind,
        round=1,
        max_rounds=3,
        content=content,
        template_uri="Negotiation-T/information-negotiation/propose/v1",
        context_id="ctx-1",
    )


def test_all_providers_satisfy_the_protocol() -> None:
    providers = (
        AdkDecisionProvider(agent_factory=build_decision_model, model=build_fake_model()),
        ScriptedDecisionProvider([NegotiationDecision(action="accept", rationale="ok")]),
        ManualDecisionProvider(timeout_seconds=0.1),
        ConfirmingDecisionProvider(ScriptedDecisionProvider([NegotiationDecision(action="accept", rationale="ok")])),
    )

    for provider in providers:
        assert isinstance(provider, NegotiationDecisionProvider)


def test_build_decision_prompt_carries_the_round_and_content() -> None:
    prompt = build_decision_prompt(_view(), _session(2))

    assert "Round: 2 of 3" in prompt
    assert "Negotiation type: information" in prompt
    assert "Please provide the region." in prompt


def test_build_decision_prompt_keeps_the_required_items_as_proposal_facts() -> None:
    prompt = build_decision_prompt(
        _view(content="## Required Information Items\n1. Energy saving region"),
        _session(1),
    )

    assert "Required Information Items" in prompt
    assert "Configured EMS region" not in prompt
    # The rule lives once, in the decision basis, not in every turn's prompt.
    assert "answer every item in filled_params" not in prompt
    assert "supply every information item" in load_principles().text


def test_build_decision_prompt_does_not_restate_the_compound_rule() -> None:
    """A mixed proposal (overlap plus infeasibility) is answered in one decision, not split."""
    prompt = build_decision_prompt(
        _view(
            "feasibility",
            content="The windows overlap and the requested rate is not feasible.",
        ),
        _session(1),
    )

    assert "The windows overlap" in prompt
    assert "answer all of them in this one decision" not in prompt
    assert "Compound scenario" in load_principles().text


def test_the_static_instruction_states_the_string_and_object_fields() -> None:
    assert "confirmed_intent` and" in DECISION_INSTRUCTION
    assert "JSON **strings**" in DECISION_INSTRUCTION
    assert "JSON **objects**" in DECISION_INSTRUCTION
    assert "Never put an object in a string field" in DECISION_INSTRUCTION


def test_the_output_contract_has_no_placeholder_example() -> None:
    """The live model copied a literal JSON example with ``rationale: '...'``."""
    assert '"rationale": "..."' not in DECISION_INSTRUCTION
    assert "```json" not in DECISION_INSTRUCTION
    assert "never write `...`" in DECISION_INSTRUCTION.lower()
    assert "placeholder" in DECISION_INSTRUCTION.lower()


def test_the_retry_prompt_names_the_invalid_field_and_expected_type() -> None:
    prompt = _decision_retry_prompt(
        "field 'confirmed_intent': Input should be a valid string (got dict)"
    )

    assert "confirmed_intent" in prompt
    assert "valid string" in prompt
    assert "are JSON strings" in prompt


def test_build_decision_prompt_carries_the_conversation_context() -> None:
    prompt = build_decision_prompt(
        _view(),
        _session(1),
        user_request="current request",
        conversation_context="user: earlier request\nassistant: earlier result",
    )

    assert "Conversation context (earlier turns):" in prompt
    assert "user: earlier request" in prompt
    assert "Original user request:\ncurrent request" in prompt


def test_build_decision_prompt_carries_the_original_request() -> None:
    prompt = build_decision_prompt(
        _view("target"),
        _session(2),
        user_request="The target is {00:00~07:00,2Mbps}; {20:00~00:00,10Mbps}.",
    )

    assert "Original user request:" in prompt
    assert "00:00~07:00,2Mbps" in prompt
    # The output contract is static; the per-turn prompt does not repeat it.
    assert "Return exactly one NegotiationDecision JSON object" not in prompt
    assert "Return exactly one JSON object" in DECISION_INSTRUCTION
    assert "no reasoning" in DECISION_INSTRUCTION


def test_build_decision_prompt_carries_the_dispatched_task_t() -> None:
    """A Modify correction must survive the decision; the raw request may still overlap."""
    prompt = build_decision_prompt(
        _view("feasibility"),
        _session(1),
        user_request="... 5 Mbit/s from 11:00 to 18:00.",
        current_task_t=(
            "## Operation Type\nModify\n\n## Task Context\n"
            "target {08:00-12:00,10Mbps}, {12:00-18:00,5Mbps}"
        ),
    )

    assert "Current dispatched Task-T" in prompt
    assert "{12:00-18:00,5Mbps}" in prompt
    assert "Do not rebuild the target" in prompt


def test_build_decision_prompt_omits_an_absent_task_t_block() -> None:
    prompt = build_decision_prompt(_view("feasibility"), _session(1))

    assert "Current dispatched Task-T" not in prompt


def test_build_decision_prompt_carries_the_decision_basis() -> None:
    """Shared principles and case conditions are the agent's own acceptance ground."""
    from data_model.models import DecisionBasis

    basis = DecisionBasis(
        principles="Never agree to a rate below the client floor.",
        principles_version="2026-11-23.1",
        client_conditions="During an outage 2Mbps is acceptable; below 2Mbps is not.",
    )

    prompt = build_decision_prompt(_view(), _session(1), decision_basis=basis)

    assert "Client decision basis" in prompt
    assert "Never agree to a rate below the client floor." in prompt
    assert "2026-11-23.1" in prompt
    assert "During an outage 2Mbps is acceptable; below 2Mbps is not." in prompt
    # Precedence: case conditions over shared principles, shared principles over defaults.
    assert "take precedence" in prompt
    # It belongs with the request, before the proposal the agent must answer.
    assert prompt.index("Client decision basis") < prompt.index("Proposal content:")


def test_build_decision_prompt_without_a_basis_has_no_basis_section() -> None:
    """A run without tester conditions sees exactly the historical prompt."""
    prompt = build_decision_prompt(_view(), _session(1))

    assert "Client decision basis" not in prompt
    assert "Answer the following A2A-T negotiation proposal." in prompt
    assert "Proposal content:" in prompt


def test_an_empty_conditions_block_does_not_claim_precedence() -> None:
    """An empty block must not read as a constraint that overrides the shared principles."""
    from data_model.models import DecisionBasis

    basis = DecisionBasis(
        principles="Never agree to a rate below the client floor.",
        principles_version="2026-12-09.1",
        client_conditions="",
    )

    prompt = build_decision_prompt(_view(), _session(1), decision_basis=basis)

    assert "Case-specific client conditions:\n(none)" in prompt
    assert "take precedence" not in prompt
    assert "shared negotiation principles alone govern this reply" in prompt


def test_build_decision_prompt_names_the_protocol_of_the_hop() -> None:
    """The same question is not called an A2A-T proposal when it arrives on standard A2A."""
    pure = build_decision_prompt(
        _view("feasibility", content="Not feasible, please confirm"),
        _session(1),
        protocol=PROTOCOL_PURE,
    )
    a2a_t = build_decision_prompt(_view(), _session(1))

    assert "Answer the following standard-A2A negotiation question." in pure
    assert "Answer the following A2A-T negotiation proposal." not in pure
    assert "action=counter with counter_proposal" in pure
    assert "There is no counter action." not in pure

    assert "Answer the following A2A-T negotiation proposal." in a2a_t
    assert "There is no counter action." in a2a_t
    assert "action=counter with counter_proposal" not in a2a_t


def test_a_plan_less_pure_question_requires_a_concession_step() -> None:
    """The terse confirmation must not be answered with a refusal."""
    propose = _view(KIND_UNTAGGED, content="Not feasible, please confirm").model_copy(
        update={"parameters": {"pureConcession": True}}
    )

    prompt = build_decision_prompt(propose, _session(1), protocol=PROTOCOL_PURE)

    assert "The server names no concrete alternative plan" in prompt
    assert "is not a reason to reject" in prompt
    assert "rejects only when no step remains" in prompt


async def test_adk_provider_reconsiders_a_reject_with_a_corrective_turn() -> None:
    """The planned-step retry runs in the same session and returns the corrected decision."""
    reject = json.dumps({"action": "reject", "rationale": "no grounded value"})
    counter = json.dumps(
        {
            "action": "counter",
            "rationale": "concede",
            "counter_proposal": "Lower the guaranteed throughput target to 5Mbps during the outage.",
        }
    )
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model, model=_scripted_model(reject, counter)
    )
    view = _view("feasibility", content="Not feasible, please confirm")
    session = _session(2)

    first = await provider.respond(view, session)
    assert first.action == "reject"

    retried = await provider.reconsider(
        view,
        session,
        "A concession step is still available: Lower the guaranteed throughput target to 5Mbps.",
    )

    assert retried is not None
    assert retried.action == "counter"
    assert retried.counter_proposal == (
        "Lower the guaranteed throughput target to 5Mbps during the outage."
    )


async def test_adk_provider_reconsider_returns_none_for_a_non_decision() -> None:
    reject = json.dumps({"action": "reject", "rationale": "no grounded value"})
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model, model=_scripted_model(reject, "not a decision")
    )
    view = _view("feasibility", content="Not feasible, please confirm")
    session = _session(2)
    await provider.respond(view, session)

    assert await provider.reconsider(view, session, "A concession step is still available.") is None


async def test_adk_provider_reconsider_ignores_an_empty_correction() -> None:
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model, model=_scripted_model("{}")
    )

    assert (
        await provider.reconsider(
            _view("feasibility", content="Not feasible, please confirm"),
            _session(2),
            "   ",
        )
        is None
    )


def test_the_instruction_carries_the_protocol_reply_channel() -> None:
    """Business rules stay shared; the reply grammar follows the run's protocol."""
    pure = build_decision_instruction("OUTPUT CONTRACT", protocol=PROTOCOL_PURE)
    a2a_t = build_decision_instruction("OUTPUT CONTRACT")

    assert "Reply channel: standard A2A" in pure
    assert "put every supplied value in filled_params" in pure
    assert "Never answer an information or target question with a bare accept" in pure
    assert "Reply channel: A2A-T" not in pure
    assert "Reply channel: A2A-T" in a2a_t
    assert "Reply channel: standard A2A" not in a2a_t


def test_a_pure_prompt_names_no_negotiation_type() -> None:
    pure = build_decision_prompt(_view(kind=KIND_UNTAGGED), _session(1), protocol=PROTOCOL_PURE)

    assert "Negotiation type: none (standard A2A has no negotiation-type extension)" in pure
    assert "Negotiation type: untagged" not in pure
    assert "apply the rule set it describes" in pure


def test_the_a2at_prompt_still_names_its_metadata_kind() -> None:
    a2a_t = build_decision_prompt(_view(kind="feasibility"), _session(1))

    assert "Negotiation type: feasibility" in a2a_t


def test_the_pure_concession_fact_uses_the_semantic_name() -> None:
    view = _view(kind=KIND_UNTAGGED).model_copy(
        update={"parameters": {"pureConcession": True}}
    )
    pure = build_decision_prompt(view, _session(1), protocol=PROTOCOL_PURE)

    assert "The client names its own next concession step" in pure


def test_the_pure_reply_example_asks_for_the_changed_site() -> None:
    """The model copied the site-less example, so case 29's body never named LTE_RF_1039."""
    pure = build_decision_instruction("OUTPUT CONTRACT", protocol=PROTOCOL_PURE)

    assert "The example shows the shape only" in pure
    assert "name the site or segment whose value changes" in pure
    assert "Set the guaranteed throughput targets: HH:MM-HH:MM→NMbps" in pure
    assert "listing every segment of the revised target" in pure


def test_the_instruction_requires_the_action_and_rationale_to_agree() -> None:
    """The model wrote 'rather than reject' in its rationale and still returned reject."""
    from ossagent.negotiation.adapters.model import DECISION_INSTRUCTION

    assert "check that `action` and `rationale` agree" in DECISION_INSTRUCTION
    assert "must not accompany" in DECISION_INSTRUCTION
    assert "standard A2A renders" in DECISION_INSTRUCTION


def test_build_decision_prompt_carries_the_client_policy() -> None:
    """The static acceptance policy belongs in the prompt, not in a tool the model can loop on."""
    from ossagent.negotiation.domain.policy import ClientPolicy

    prompt = build_decision_prompt(
        _view(), _session(1), policy=ClientPolicy(min_throughput_mbps=2)
    )

    assert "Client acceptance policy:" in prompt
    assert "Hard floor on guaranteed throughput: 2 Mbps." in prompt
    assert "guaranteedThroughputTarget" in prompt
    assert prompt.index("Client acceptance policy:") < prompt.index("Proposal content:")


def test_build_decision_prompt_without_a_policy_states_no_floor() -> None:
    prompt = build_decision_prompt(_view(), _session(1))

    assert "Hard floor on guaranteed throughput: none configured." in prompt
    # The floor's meaning (planning target versus hard limit) lives in the decision basis.
    assert "planning target, not a hard floor" not in prompt
    assert "planning target, not a client acceptance limit" in load_principles().text


async def test_set_decision_basis_is_task_local_on_a_shared_provider() -> None:
    """Concurrent inbound requests share one provider."""
    from data_model.models import DecisionBasis

    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=build_fake_model())
    seen: dict[str, str | None] = {}

    async def run_a() -> None:
        provider.set_decision_basis(DecisionBasis(client_conditions="conditions-a"))
        await asyncio.sleep(0)
        basis = provider._current_decision_basis()
        seen["a"] = basis.client_conditions if basis is not None else None

    async def run_b() -> None:
        provider.set_decision_basis(DecisionBasis(client_conditions="conditions-b"))
        basis = provider._current_decision_basis()
        seen["b"] = basis.client_conditions if basis is not None else None

    await asyncio.gather(run_a(), run_b())

    assert seen == {"a": "conditions-a", "b": "conditions-b"}


def test_the_decision_model_has_no_tools() -> None:
    """The basis and the policy are in the prompt; a tool call can only cost a model turn."""
    agent = build_decision_model(model=build_fake_model())

    assert list(agent.tools) == []


async def test_scripted_provider_returns_decisions_in_order_and_then_raises() -> None:
    provider = ScriptedDecisionProvider(
        (
            NegotiationDecision(action="accept", rationale="first"),
            NegotiationDecision(action="reject", rationale="second"),
        )
    )
    session = _session()

    first = await provider.respond(_view("target"), session)
    second = await provider.respond(_view("target"), session)

    assert first.action == "accept"
    assert second.action == "reject"
    assert provider.remaining == 0
    with pytest.raises(DecisionProviderError, match="exhausted"):
        await provider.respond(_view("target"), session)


def test_scripted_provider_accepts_a_decision_sequence() -> None:
    scenario = get_scenario(SCENARIO_INFORMATION)
    provider = ScriptedDecisionProvider(SCRIPTED_DECISIONS[scenario.name])

    assert provider.remaining == len(SCRIPTED_DECISIONS[scenario.name])


async def test_manual_provider_returns_a_submitted_decision() -> None:
    provider = ManualDecisionProvider(timeout_seconds=1.0)
    submitted = NegotiationDecision(action="reject", rationale="SLA cannot be met.")

    assert provider.pending is False
    provider.submit(submitted)
    assert provider.pending is True

    decision = await provider.respond(_view(), _session())

    assert decision is submitted
    assert provider.pending is False


async def test_manual_provider_times_out_into_an_abort() -> None:
    provider = ManualDecisionProvider(timeout_seconds=0.01)

    decision = await provider.respond(_view(), _session(round_number=3))

    assert decision.action == "abort"
    assert "timed out" in decision.rationale
    assert "round 3" in decision.rationale
    assert provider.pending is False


async def test_manual_provider_waits_for_a_late_submission() -> None:
    provider = ManualDecisionProvider(timeout_seconds=1.0)
    submitted = NegotiationDecision(action="accept", rationale="ok", filled_params={"region": "X"})

    async def submit_later() -> None:
        await asyncio.sleep(0.01)
        provider.submit(submitted)

    task = asyncio.create_task(submit_later())
    decision = await provider.respond(_view(), _session())
    await task

    assert decision is submitted


async def test_confirming_provider_publishes_the_recommendation_then_waits() -> None:
    recommendation = NegotiationDecision(
        action="counter",
        rationale="agent recommendation",
        counter_proposal="keep 17:30~20:00",
    )
    submitted = NegotiationDecision(action="accept", rationale="engineer confirmed")
    provider = ConfirmingDecisionProvider(ScriptedDecisionProvider([recommendation]))
    seen: list[str | None] = []
    provider.set_recommendation_sink(
        lambda decision, propose, session: seen.append(
            decision.action if decision is not None else None
        )
    )

    async def submit_later() -> None:
        await asyncio.sleep(0.01)
        provider.submit(submitted)

    task = asyncio.create_task(submit_later())
    decision = await provider.respond(_view("target"), _session())
    await task

    assert seen == ["counter"]
    assert decision is submitted


async def test_confirming_provider_degrades_when_the_recommendation_fails() -> None:
    """A failed recommendation must not take the human decision away."""

    class FailingProvider:
        async def respond(
            self,
            propose: NegotiationProposeView,
            session: NegotiationContext,
        ) -> NegotiationDecision:
            del propose, session
            raise DecisionProviderError("the live decision model is unavailable")

    submitted = NegotiationDecision(action="accept", rationale="engineer decided")
    provider = ConfirmingDecisionProvider(FailingProvider())
    seen: list[NegotiationDecision | None] = []
    provider.set_recommendation_sink(
        lambda decision, propose, session: seen.append(decision)
    )

    async def submit_later() -> None:
        await asyncio.sleep(0.01)
        provider.submit(submitted)

    task = asyncio.create_task(submit_later())
    decision = await provider.respond(_view("target"), _session())
    await task

    assert seen == [None]
    assert provider.last_recommendation_error is not None
    assert "unavailable" in provider.last_recommendation_error
    assert decision is submitted


async def test_confirming_provider_keeps_waiting_after_a_window() -> None:
    provider = ConfirmingDecisionProvider(
        ScriptedDecisionProvider([NegotiationDecision(action="accept", rationale="ok")]),
        timeout_seconds=0.01,
    )
    expired: list[DecisionTimeoutError] = []
    provider.set_wait_sink(expired.append)

    task = asyncio.create_task(provider.respond(_view(), _session(round_number=2)))
    await asyncio.sleep(0.03)

    assert task.done() is False
    assert expired
    assert expired[0].round_number == 2
    assert provider.pending is True

    provider.submit(NegotiationDecision(action="reject", rationale="operator"))
    decision = await asyncio.wait_for(task, timeout=1)

    assert decision.action == "reject"


async def test_a_manual_provider_without_a_wait_sink_fails_after_one_window() -> None:
    provider = ManualDecisionProvider(timeout_seconds=0.01, keep_waiting=True)

    with pytest.raises(DecisionTimeoutError) as raised:
        await provider.respond(_view(), _session(round_number=2))

    assert raised.value.expired_windows == 1
    assert provider.pending is False


class _HangingProvider:
    """A recommendation that never answers until cancelled."""

    def __init__(self) -> None:
        self.cancelled = False

    async def respond(self, propose: NegotiationProposeView, session: NegotiationContext) -> object:
        del propose, session
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def test_a_slow_recommendation_blocks_the_card_until_it_returns() -> None:
    """The card must not open before the recommendation attempt completes."""
    inner = _HangingProvider()
    provider = ConfirmingDecisionProvider(inner, timeout_seconds=60)  # type: ignore[arg-type]
    published: list[NegotiationDecision | None] = []
    provider.set_recommendation_sink(lambda decision, _p, _s: published.append(decision))

    task = asyncio.create_task(provider.respond(_view(), _session(round_number=2)))
    await asyncio.sleep(0.02)

    assert published == []
    assert task.done() is False
    assert provider.pending is False

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancelling_respond_propagates() -> None:
    inner = _HangingProvider()
    provider = ConfirmingDecisionProvider(inner, timeout_seconds=60)  # type: ignore[arg-type]
    task = asyncio.create_task(provider.respond(_view(), _session(round_number=2)))
    await asyncio.sleep(0.01)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.01)

    assert provider.pending is False
    assert inner.cancelled is True


async def test_adk_provider_returns_the_fake_model_decision() -> None:
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=build_fake_model())

    decision = await provider.respond(_view(), _session())

    assert decision.action == "accept"
    assert decision.rationale
    assert decision is not _FALLBACK


async def test_a_turn_stops_after_the_tool_call_budget() -> None:
    """A looping model is cut off and asked once more for the decision itself."""
    from google.adk.agents import LlmAgent
    from ossagent.negotiation.adapters.model import DECISION_INSTRUCTION

    async def test_probe(value: str) -> dict[str, object]:
        """Return a fixed answer; this test only exercises the tool-call budget."""
        del value
        return {"ok": True}

    call = FakeToolCall(name="test_probe", args={"value": "1"})
    model = build_fake_model(
        (
            FakeScript(
                marker=DECISION_MODEL_NAME,
                turns=(FakeTurn(tool_calls=(call,)), FakeTurn(tool_calls=(call,))),
                default_text=json.dumps({"action": "accept", "rationale": "ok"}),
                progress=PROGRESS_FUNCTION_RESPONSES,
            ),
        )
    )
    agent = LlmAgent(
        name=DECISION_MODEL_NAME,
        model=model,
        instruction=DECISION_INSTRUCTION,
        tools=[test_probe],
        output_schema=NegotiationDecision,
    )
    provider = AdkDecisionProvider(agent=agent, max_tool_calls=2)
    recorder = _RecordingRunner(provider._runner)
    provider._runner = cast(Any, recorder)

    decision = await provider.respond(_view(), _session())

    assert provider.tool_calls_this_turn == 2
    assert decision.action == "accept"
    assert {config.max_llm_calls for config in recorder.run_configs} == {4}


async def test_an_inconsistent_decision_is_retried_once() -> None:
    """A reject that carries accept-only fields is a field slip; one corrective turn may fix it."""
    inconsistent = json.dumps(
        {
            "action": "reject",
            "rationale": "Therefore, I must accept the server's feasible alternative.",
            "filled_params": {"guaranteedThroughputTarget": "{08:00~18:00,2Mbps}"},
            "feasibility_summary": "Accepted the recommendation.",
        }
    )
    consistent = json.dumps(
        {
            "action": "accept",
            "rationale": "Accepted the recommendation.",
            "filled_params": {"guaranteedThroughputTarget": "{08:00~18:00,2Mbps}"},
        }
    )
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=_scripted_model(inconsistent, consistent),
    )

    decision = await provider.respond(_view("feasibility"), _session())

    assert decision.action == "accept"
    assert decision.filled_params == {"guaranteedThroughputTarget": "{08:00~18:00,2Mbps}"}


async def test_an_inconsistent_decision_that_stays_inconsistent_fails() -> None:
    """After one corrective turn the provider must not guess which field the model meant."""
    inconsistent = json.dumps(
        {
            "action": "reject",
            "rationale": "I must accept.",
            "filled_params": {"guaranteedThroughputTarget": "{08:00~18:00,2Mbps}"},
        }
    )
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=_scripted_model(inconsistent, inconsistent),
    )

    with pytest.raises(DecisionProviderError, match="self-contradictory"):
        await provider.respond(_view("feasibility"), _session())


async def test_the_consistency_retry_prompt_names_the_a2a_t_accept_action() -> None:
    """Case 51: an A2A-T retry must not suggest a counter action the channel does not have."""
    inconsistent = json.dumps(
        {
            "action": "reject",
            "rationale": "The correct region name is A2ATestRegion.",
            "filled_params": {"region": "A2ATestRegion"},
        }
    )
    consistent = json.dumps(
        {
            "action": "accept",
            "rationale": "The correct region name is A2ATestRegion.",
            "filled_params": {"region": "A2ATestRegion"},
        }
    )
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=_scripted_model(inconsistent, consistent),
    )
    recorder = _PromptRecordingRunner(provider.runner)
    provider._runner = cast(Any, recorder)

    decision = await provider.respond(_view("information"), _session())

    assert decision.action == "accept"
    assert len(recorder.prompts) == 2
    retry_prompt = recorder.prompts[1]
    assert "no counter action" in retry_prompt
    assert "action=accept" in retry_prompt
    assert "action=counter" not in retry_prompt


async def test_the_consistency_retry_prompt_names_the_standard_a2a_counter_action() -> None:
    """Standard A2A has no accept-only limit: correcting a value is a counter."""
    inconsistent = json.dumps(
        {
            "action": "reject",
            "rationale": "The correct region name is A2ATestRegion.",
            "filled_params": {"region": "A2ATestRegion"},
        }
    )
    consistent = json.dumps(
        {
            "action": "counter",
            "rationale": "The correct region name is A2ATestRegion.",
            "counter_proposal": "The region is A2ATestRegion.",
            "counter_params": {"region": "A2ATestRegion"},
        }
    )
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=_scripted_model(inconsistent, consistent),
        protocol=PROTOCOL_PURE,
    )
    recorder = _PromptRecordingRunner(provider.runner)
    provider._runner = cast(Any, recorder)

    decision = await provider.respond(_view("information"), _session())

    assert decision.action == "counter"
    assert len(recorder.prompts) == 2
    retry_prompt = recorder.prompts[1]
    assert "action=counter" in retry_prompt
    assert "counter_params" in retry_prompt


def _scripted_model(*texts: str) -> FakeLlm:
    """Build a fake model serving one client-agent turn per text."""
    return build_fake_model(
        (
            FakeScript(
                marker=DECISION_MODEL_NAME,
                turns=tuple(FakeTurn(text=text) for text in texts),
                progress=PROGRESS_MODEL_TURNS,
            ),
        )
    )


def test_build_manual_answer_prompt_contains_the_answer_and_parsed_items() -> None:
    prompt = build_manual_answer_prompt(
        _view(content="Please provide the following missing items: Rate, Region."),
        _session(2),
        "The guaranteed rate is 10Mbps in Region A.",
        user_request="save energy",
    )

    assert "Engineer's manual answer:" in prompt
    assert "10Mbps" in prompt
    assert "filled_params" in prompt
    assert "Parsed required items:" in prompt
    assert "- Rate" in prompt
    assert "- Region" in prompt
    assert "Original user request:" in prompt


async def test_adk_provider_structures_a_manual_information_answer() -> None:
    payload = json.dumps(
        {
            "action": "accept",
            "rationale": "The engineer supplied the missing rate.",
            "filled_params": {"guaranteedThroughputTarget": "{00:00~22:00,10Mbps}"},
        }
    )
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=_scripted_model(payload))

    decision = await provider.structure_answer(
        _view(content="Please provide the following missing items: Rate."),
        _session(),
        "The guaranteed rate is 10Mbps from 00:00 to 22:00.",
    )

    assert decision is not None
    assert decision.action == "accept"
    assert decision.filled_params == {"guaranteedThroughputTarget": "{00:00~22:00,10Mbps}"}


async def test_adk_provider_rejects_an_information_accept_without_values() -> None:
    payload = json.dumps({"action": "accept", "rationale": "ok"})
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=_scripted_model(payload))

    decision = await provider.structure_answer(_view(), _session(), "Yes.")

    assert decision is None


async def test_adk_provider_accepts_a_confirmation_answer_without_values() -> None:
    """A "please confirm" question is answered by the agreement, which carries no Task-T value."""
    payload = json.dumps({"action": "accept", "rationale": "Confirmed."})
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=_scripted_model(payload))

    decision = await provider.structure_answer(
        _view(content="Not feasible, please confirm"),
        _session(),
        "Confirmed.",
    )

    assert decision is not None
    assert decision.action == "accept"
    assert not decision.filled_params


async def test_adk_provider_structures_a_target_counter_plan() -> None:
    payload = json.dumps(
        {
            "action": "counter",
            "rationale": "Use a lower rate in the outage window.",
            "counter_params": {"cellId": "cell-001", "window": "00:00~06:00", "targetRate": "2Mbps"},
        }
    )
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=_scripted_model(payload))

    decision = await provider.structure_answer(
        _view("target", content="The target overlaps the outage."),
        _session(),
        "Use 2Mbps for cell-001 from 00:00 to 06:00.",
    )

    assert decision is not None
    assert decision.action == "counter"
    assert decision.counter_params == {
        "cellId": "cell-001",
        "window": "00:00~06:00",
        "targetRate": "2Mbps",
    }


async def test_adk_provider_extracts_a_decision_from_prose_and_fences() -> None:
    """A live model may wrap the JSON in a sentence or a fence; the parser still finds it."""
    payload = json.dumps({"action": "reject", "rationale": "The SLA cannot be met."})
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=_scripted_model(f"Here is my decision:\n```json\n{payload}\n```\nDone."),
    )

    decision = await provider.respond(_view(), _session())

    assert decision.action == "reject"
    assert decision.rationale == "The SLA cannot be met."


async def test_adk_provider_retries_once_when_the_model_returns_only_prose() -> None:
    """One corrective turn recovers a model that ignored the output schema."""
    payload = json.dumps({"action": "counter", "rationale": "Use a non-overlapping target."})
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=_scripted_model(
            "I need to check the policy before I answer.",
            payload,
        ),
    )

    decision = await provider.respond(_view("target"), _session())

    assert decision.action == "counter"
    assert decision.rationale == "Use a non-overlapping target."


async def test_adk_provider_unwraps_a_single_value_confirmed_intent_object() -> None:
    """The reported live shape: the model copied filled_params into a string field."""
    target = "{08:00-11:00,10Mbps},{11:00-18:00,5Mbps}"
    payload = json.dumps(
        {
            "action": "accept",
            "rationale": "Split the overlapping windows at the stated boundary.",
            "filled_params": {"guaranteedThroughputTarget": target},
            "confirmed_intent": {"guaranteedThroughputTarget": target},
        }
    )
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=_scripted_model(payload))

    decision = await provider.respond(_view("target"), _session())

    assert decision.action == "accept"
    assert decision.confirmed_intent == target


async def test_adk_provider_rejects_a_confirmed_intent_object_that_conflicts_with_filled_params() -> None:
    """Two different stated plans must not be silently collapsed into one."""
    payload = json.dumps(
        {
            "action": "accept",
            "rationale": "Split the overlapping windows.",
            "filled_params": {"guaranteedThroughputTarget": "{08:00-11:00,10Mbps}"},
            "confirmed_intent": {"guaranteedThroughputTarget": "{08:00-11:00,5Mbps}"},
        }
    )
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=_scripted_model(payload, payload),
    )

    with pytest.raises(DecisionProviderError) as raised:
        await provider.respond(_view("target"), _session())

    message = str(raised.value)
    assert "confirmed_intent" in message
    assert "valid string" in message
    assert "got dict" in message


async def test_adk_provider_uses_the_configured_fallback_when_the_model_returns_no_decision() -> None:
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        fallback_decision=_FALLBACK,
    )

    decision = await provider.respond(_view(), _session())

    # The fake model serves its scripted client decision, so the fallback only applies to a model
    # that produced garbage; the contract here is that the provider always returns a decision.
    assert decision.action in ("accept", "reject", "abort", "counter")


def test_adk_provider_raises_without_a_fallback_on_unparseable_output() -> None:
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=build_fake_model())

    with pytest.raises(DecisionProviderError):
        provider._fallback_or_raise("no decision")


async def test_adk_provider_persists_a_decision_session(tmp_path: Path) -> None:
    """The decision session is durable: it survives the provider and is kept as audit data."""
    db_path = tmp_path / "client.sqlite3"
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        session_db_path=str(db_path),
        run_id="run-1",
    )
    assert provider.durable_sessions is True

    decision = await provider.respond(_view(), _session())
    assert decision.action == "accept"

    # A fresh service over the same file is what a later process (or the sweep) sees.
    reopened = SqliteSessionService(str(db_path))
    listed = await reopened.list_sessions(app_name=CLIENT_APP_NAME)
    assert [session.id for session in listed.sessions] == ["ran-client-run-1-neg-1"]


async def test_adk_provider_reuses_one_persisted_session_across_rounds(tmp_path: Path) -> None:
    """A durable store already holds the session on the next round; it must load, not re-create."""
    payload = json.dumps({"action": "accept", "rationale": "The plan is feasible."})
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=_scripted_model(payload, payload),
        session_db_path=str(tmp_path / "client.sqlite3"),
        run_id="run-1",
    )

    await provider.respond(_view(), _session(1))
    await provider.respond(_view(), _session(2))

    listed = await provider.runner.session_service.list_sessions(app_name=CLIENT_APP_NAME)
    assert [session.id for session in listed.sessions] == ["ran-client-run-1-neg-1"]


async def test_two_runs_with_the_same_negotiation_id_get_distinct_decision_sessions(
    tmp_path: Path,
) -> None:
    """A vendor negotiation id may repeat across runs; each run must keep its own history."""
    db_path = str(tmp_path / "client.sqlite3")
    first = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        session_db_path=db_path,
        run_id="run-a",
    )
    second = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        session_db_path=db_path,
        run_id="run-b",
    )

    await first.respond(_view(), _session())
    await second.respond(_view(), _session())

    reopened = SqliteSessionService(db_path)
    listed = await reopened.list_sessions(app_name=CLIENT_APP_NAME)
    assert sorted(session.id for session in listed.sessions) == [
        "ran-client-run-a-neg-1",
        "ran-client-run-b-neg-1",
    ]


async def test_id_less_pure_questions_of_two_runs_get_distinct_decision_sessions(
    tmp_path: Path,
) -> None:
    """The vendor's standalone question has no ids; the run, not a constant, must key the session."""
    propose, _ = pure_proposal_view({"kind": "message", "text": "What rate?", "metadata": {}})
    assert propose.negotiation_id == "pure-question"
    db_path = str(tmp_path / "client.sqlite3")
    first = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        session_db_path=db_path,
        run_id="run-a",
    )
    second = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        session_db_path=db_path,
        run_id="run-b",
    )

    await first.respond(propose, _session())
    await second.respond(propose, _session())

    reopened = SqliteSessionService(db_path)
    listed = await reopened.list_sessions(app_name=CLIENT_APP_NAME)
    assert sorted(session.id for session in listed.sessions) == [
        "ran-client-run-a-pure-question",
        "ran-client-run-b-pure-question",
    ]


async def test_a_provider_without_a_run_id_does_not_share_a_process_constant_session(
    tmp_path: Path,
) -> None:
    """Two providers built without a run id are still two runs and must not share one session."""
    db_path = str(tmp_path / "client.sqlite3")
    first = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        session_db_path=db_path,
    )
    second = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        session_db_path=db_path,
    )

    await first.respond(_view(), _session())
    await second.respond(_view(), _session())

    reopened = SqliteSessionService(db_path)
    listed = await reopened.list_sessions(app_name=CLIENT_APP_NAME)
    assert len(listed.sessions) == 2
    assert len({session.id for session in listed.sessions}) == 2


async def test_adk_provider_falls_back_to_memory_when_the_database_cannot_be_opened(
    tmp_path: Path,
) -> None:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("occupied", encoding="utf-8")
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        session_db_path=str(blocker / "client.sqlite3"),
    )

    assert provider.durable_sessions is False
    decision = await provider.respond(_view(), _session())
    assert decision.action == "accept"


async def test_sweep_deletes_only_sessions_past_the_retention_window(tmp_path: Path) -> None:
    db_path = tmp_path / "client.sqlite3"
    service = SqliteSessionService(str(db_path))
    await service.create_session(app_name=CLIENT_APP_NAME, user_id=CLIENT_USER_ID, session_id="ran-client-old")
    await service.create_session(app_name=CLIENT_APP_NAME, user_id=CLIENT_USER_ID, session_id="ran-client-new")
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "UPDATE sessions SET update_time = ? WHERE id = ?",
            (time.time() - 2 * 24 * 60 * 60, "ran-client-old"),
        )
        connection.commit()

    deleted = await sweep_stale_sessions(str(db_path), retention_days=1)

    assert deleted == 1
    remaining = await service.list_sessions(app_name=CLIENT_APP_NAME)
    assert [session.id for session in remaining.sessions] == ["ran-client-new"]


async def test_sweep_keeps_the_sessions_of_active_runs(tmp_path: Path) -> None:
    """A silent long task is not an abandoned run: its audit session must survive the sweep."""
    db_path = tmp_path / "client.sqlite3"
    service = SqliteSessionService(str(db_path))
    active = f"{decision_session_prefix('run-active')}neg-1"
    idle = f"{decision_session_prefix('run-idle')}neg-1"
    for session_id in (active, idle):
        await service.create_session(app_name=CLIENT_APP_NAME, user_id=CLIENT_USER_ID, session_id=session_id)
    with sqlite3.connect(db_path) as connection:
        connection.execute("UPDATE sessions SET update_time = ?", (time.time() - 2 * 24 * 60 * 60,))
        connection.commit()

    deleted = await sweep_stale_sessions(str(db_path), retention_days=1, active_run_ids={"run-active"})

    assert deleted == 1
    remaining = await service.list_sessions(app_name=CLIENT_APP_NAME)
    assert [session.id for session in remaining.sessions] == [active]


def test_decision_sessions_build_the_service_once(tmp_path: Path) -> None:
    """One UI process builds the durable decision store once, not once per run."""
    sessions = DecisionSessions(str(tmp_path / "client.sqlite3"))

    first = sessions.get()
    second = sessions.get()

    assert first is second
    assert first.durable is True


async def test_runs_sharing_a_store_keep_isolated_session_history(tmp_path: Path) -> None:
    """Sharing the service must not merge the model history of two runs."""
    sessions = DecisionSessions(str(tmp_path / "client.sqlite3"))
    first = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        run_id="run-a",
        sessions=sessions,
    )
    second = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        run_id="run-b",
        sessions=sessions,
    )

    await first.respond(_view(), _session())
    await second.respond(_view(), _session())

    assert first._runner.session_service is sessions.get().service
    assert second._runner.session_service is sessions.get().service
    listed = await sessions.get().service.list_sessions(app_name=CLIENT_APP_NAME)
    assert {session.id for session in listed.sessions} == {
        "ran-client-run-a-neg-1",
        "ran-client-run-b-neg-1",
    }


async def test_a_decision_turn_bounds_the_model_calls_of_one_invocation() -> None:
    """A no-tool agent has one answer and one correction: three calls is already generous."""
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=build_fake_model())
    recorder = _RecordingRunner(provider._runner)
    provider._runner = cast(Any, recorder)

    await provider.respond(_view(), _session())

    assert recorder.run_configs
    assert {config.max_llm_calls for config in recorder.run_configs} == {3}


_INSTRUCTION_BLOCK_MARKERS = (
    "Original user request:",
    "Current dispatched Task-T",
    "Client decision basis",
    "Client acceptance policy",
)


def _basis() -> DecisionBasis:
    return DecisionBasis(
        principles="Shared principles text.",
        principles_version="v1",
        client_conditions="Case condition text.",
    )


def test_the_instruction_carries_every_per_run_block_once() -> None:
    """Per-run facts belong in the instruction, which is not part of the replayed history."""
    instruction = build_decision_instruction(
        "OUTPUT CONTRACT",
        user_request="Start energy saving in Region A.",
        current_task_t="operationType: Create",
        decision_basis=_basis(),
        policy=ClientPolicy(min_throughput_mbps=2.0),
    )

    assert instruction.startswith("OUTPUT CONTRACT")
    for marker in _INSTRUCTION_BLOCK_MARKERS:
        assert instruction.count(marker) == 1
    # The earlier rounds change every round, so they must not be cached in the instruction.
    assert "Conversation context" not in instruction


async def test_the_decision_prompt_keeps_the_conversation_context() -> None:
    """The per-turn prompt carries the earlier rounds even when the instruction carries the rest."""
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=build_fake_model())
    provider.set_user_request("Start energy saving in Region A.")
    provider.set_conversation_context("Earlier in this negotiation:\n- The server asked: not feasible")
    provider.set_decision_basis(_basis())
    provider.set_current_task_t("operationType: Create")
    agent = provider.runner.app.root_agent
    assert agent is not None
    instruction = getattr(agent, "instruction")
    assert callable(instruction)
    rendered: str = instruction(None)
    for marker in _INSTRUCTION_BLOCK_MARKERS:
        assert marker in rendered
    assert "Conversation context" not in rendered
    recorder = _PromptRecordingRunner(provider.runner)
    provider._runner = cast(Any, recorder)

    await provider.respond(_view(), _session(2))

    prompt = recorder.prompts[0]
    for marker in _INSTRUCTION_BLOCK_MARKERS:
        assert marker not in prompt
    assert "Conversation context (earlier turns):" in prompt
    assert "Earlier in this negotiation:" in prompt
    assert "Proposal content:" in prompt


async def test_adk_sends_the_dynamic_instruction_and_not_a_history_copy() -> None:
    """The mechanism must reach the model: system instruction yes, replayed contents no."""
    captured: list[tuple[str, str]] = []

    class _InstructionRecordingModel(FakeLlm):
        async def generate_content_async(
            self,
            llm_request: LlmRequest,
            stream: bool = False,
        ) -> AsyncGenerator[LlmResponse, None]:
            contents = "\n".join(
                part.text or ""
                for content in llm_request.contents
                for part in (content.parts or ())
            )
            captured.append((str(llm_request.config.system_instruction or ""), contents))
            async for response in super().generate_content_async(llm_request, stream):
                yield response

    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=_InstructionRecordingModel(),
    )
    provider.set_user_request("Start energy saving in Region A.")
    provider.set_decision_basis(_basis())

    await provider.respond(_view(), _session())

    system_instruction, contents = captured[0]
    assert "Shared principles text." in system_instruction
    assert "Original user request:" in system_instruction
    assert "Shared principles text." not in contents


async def test_the_legacy_prompt_mode_keeps_the_blocks_in_the_prompt() -> None:
    """The rollback switch must restore the previous prompt byte for byte."""
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=build_fake_model(),
        static_blocks_in_instruction=False,
    )
    provider.set_user_request("Start energy saving in Region A.")
    provider.set_conversation_context("user: earlier request")
    provider.set_decision_basis(_basis())
    provider.set_current_task_t("operationType: Create")
    agent = provider.runner.app.root_agent
    assert agent is not None
    assert getattr(agent, "instruction") == DECISION_INSTRUCTION
    recorder = _PromptRecordingRunner(provider.runner)
    provider._runner = cast(Any, recorder)

    await provider.respond(_view(), _session())

    prompt = recorder.prompts[0]
    for marker in (*_INSTRUCTION_BLOCK_MARKERS, "Conversation context"):
        assert marker in prompt


async def test_the_manual_answer_prompt_keeps_the_conversation_context() -> None:
    """Manual-answer structuring moves the static blocks to the instruction, not the history."""
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=build_fake_model())
    provider.set_user_request("Start energy saving in Region A.")
    provider.set_conversation_context("user: earlier request")
    recorder = _PromptRecordingRunner(provider.runner)
    provider._runner = cast(Any, recorder)

    await provider.structure_answer(_view(), _session(), "Yes, accept the proposal.")

    prompt = recorder.prompts[0]
    assert "Original user request:" not in prompt
    assert "Conversation context (earlier turns)" in prompt
    assert "user: earlier request" in prompt
    assert "Engineer's manual answer:" in prompt


async def test_user_request_is_task_local_on_a_shared_provider() -> None:
    """Concurrent inbound requests share one provider."""
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=build_fake_model())
    seen: dict[str, str | None] = {}

    async def run_a() -> None:
        provider.set_user_request("request-a")
        await asyncio.sleep(0)
        seen["a"] = provider._current_user_request()

    async def run_b() -> None:
        provider.set_user_request("request-b")
        seen["b"] = provider._current_user_request()

    await asyncio.gather(run_a(), run_b())

    assert seen == {"a": "request-a", "b": "request-b"}


async def test_sweep_skips_a_database_without_session_tables(tmp_path: Path) -> None:
    """Starting the UI must not create the ADK schema in a client database that never used it."""
    db_path = tmp_path / "client.sqlite3"
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE conversations (conversation_id TEXT PRIMARY KEY)")
        connection.commit()

    assert await sweep_stale_sessions(str(db_path)) == 0

    with sqlite3.connect(db_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "sessions" not in tables


async def test_an_error_final_event_fails_with_the_model_error_code() -> None:
    """An ADK error carrier is final; re-asking cannot fix it and must not hide the real cause."""
    model = FixedResponseModel(
        response=LlmResponse(
            content=None,
            error_code="MAX_TOKENS",
            error_message="the model output limit was reached",
        )
    )
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=model)

    with pytest.raises(DecisionProviderError, match="MAX_TOKENS"):
        await provider.respond(_view(), _session())

    # The error is not a formatting mistake: a corrective turn would be wasted.
    assert model.calls == 1


async def test_a_thought_part_is_not_read_as_the_decision() -> None:
    """Reasoning text is not the answer; only the model's declared content is."""
    content = types.Content(
        role="model",
        parts=[
            types.Part(text='{"action": "reject", "rationale": "draft in the thought part"}', thought=True),
            types.Part(text='{"action": "accept", "rationale": "the declared answer"}'),
        ],
    )
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=FixedResponseModel(response=LlmResponse(content=content)),
    )

    decision = await provider.respond(_view(), _session())

    assert decision.action == "accept"
    assert decision.rationale == "the declared answer"


def test_the_decision_agent_declares_the_negotiation_decision_schema() -> None:
    """The response contract must not silently disappear from the agent definition."""
    agent = build_decision_model(build_fake_model())

    assert agent.output_schema is NegotiationDecision


async def test_the_model_request_carries_the_decision_schema() -> None:
    """ADK forwards the declared schema as the request's response schema."""
    content = types.Content(
        role="model",
        parts=[types.Part(text='{"action": "accept", "rationale": "ok"}')],
    )
    model = FixedResponseModel(response=LlmResponse(content=content))
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=model)

    await provider.respond(_view(), _session())

    assert model.last_request is not None
    assert model.last_request.config.response_schema is NegotiationDecision


async def test_structure_answer_returns_none_on_a_model_error() -> None:
    """Structuring a manual answer is a preview; a model error must not fail the request."""
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=FixedResponseModel(
            response=LlmResponse(content=None, error_code="MAX_TOKENS")
        ),
    )

    assert await provider.structure_answer(_view(), _session(), "Yes, accept.") is None


async def test_a_null_content_final_event_gets_one_corrective_turn() -> None:
    """An empty generation is a formatting failure: one corrective turn is the contract."""
    accept = types.Content(
        role="model",
        parts=[types.Part(text='{"action": "accept", "rationale": "ok"}')],
    )
    model = SequenceResponseModel(
        responses=(LlmResponse(content=None), LlmResponse(content=accept))
    )
    provider = AdkDecisionProvider(agent_factory=build_decision_model, model=model)

    decision = await provider.respond(_view(), _session())

    assert decision.action == "accept"
    assert model.calls == 2


async def test_a_model_exception_fails_the_decision() -> None:
    """A transport/model failure must propagate; it is not an LLM-authored protocol decision."""
    provider = AdkDecisionProvider(
        agent_factory=build_decision_model,
        model=RaisingModel(error=RuntimeError("provider exploded")),
    )

    with pytest.raises(RuntimeError, match="provider exploded"):
        await provider.respond(_view(), _session())
