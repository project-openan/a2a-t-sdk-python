"""Automatic pure-A2A answer: deterministic plan, grounded model answer, server-owned values."""

from __future__ import annotations

import pytest
from a2a_t.core.metadata import NegotiationContext
from ossagent.negotiation.domain.policy import ClientPolicy
from ossagent.negotiation.adapters.pure_auto import (
    ASK_TEMPLATE,
    AutoPureAnswer,
    build_auto_pure_answer,
)
from data_model.models import DecisionBasis, NegotiationDecision, NegotiationProposeView


class _Provider:
    """Decision provider double recording every call."""

    def __init__(self, decision: NegotiationDecision) -> None:
        self.decision = decision
        self.calls: list[str] = []
        self.contexts: list[str | None] = []
        self.sessions: list[NegotiationContext] = []
        self.request_text = ""
        self.decision_basis: DecisionBasis | None = None

    async def respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        self.sessions.append(session)
        self.calls.append(propose.content)
        return self.decision

    def set_user_request(self, request_text: str | None) -> None:
        self.request_text = request_text or ""

    def set_decision_basis(self, basis: DecisionBasis | None) -> None:
        self.decision_basis = basis

    def set_conversation_context(self, context: str | None) -> None:
        self.contexts.append(context)

    def grounding_text(self) -> str:
        return self.request_text


class _RetryProvider(_Provider):
    """Decision provider double that also answers the planned-step corrective turn."""

    def __init__(
        self,
        decision: NegotiationDecision,
        retried: NegotiationDecision | None,
    ) -> None:
        super().__init__(decision)
        self.retried = retried
        self.corrections: list[str] = []

    async def reconsider(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
        correction: str,
    ) -> NegotiationDecision | None:
        del propose, session
        self.corrections.append(correction)
        return self.retried


def _event(text: str = "Not feasible, please confirm", round_number: int | None = None) -> dict[str, object]:
    event: dict[str, object] = {"kind": "message", "text": text, "context_id": "ctx-1"}
    if round_number is not None:
        event["metadata"] = {"pure": {"round": round_number}}
    return event


CASE_28_REQUEST = (
    "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone experienced a "
    "power outage from 08:00 to 18:00 on the second day, the guaranteed bandwidth for "
    "LTE_RF_1039 and NRDT_Peru_102_63_21_15 needs to be modified to 10 Mbit/s from 08:00 to "
    "12:00 and 5 Mbit/s from 11:00 to 18:00."
)
CASE_28_R1 = NegotiationDecision(
    action="counter",
    rationale="Correct the overlapping windows.",
    counter_proposal=(
        "Correct the overlapping windows to non-overlapping segments: guarantee 10 Mbit/s from "
        "08:00 to 12:00 and 5 Mbit/s from 12:00 to 18:00."
    ),
    counter_params={"guaranteedThroughputTarget": "{08:00-12:00,10Mbps},{12:00-18:00,5Mbps}"},
)
CASE_28_REJECT = NegotiationDecision(
    action="reject",
    rationale=(
        "The original operator intent and all negotiation sources state a guaranteed throughput "
        "of 10 Mbps from 08:00 to 12:00 and 5 Mbps from 11:00 to 18:00 on the second day. The "
        "client acceptance policy and case-specific conditions do not configure any hard floor on "
        "guaranteed throughput, so no lower rate is a client-acceptable concession."
    ),
)
CASE_28_RETRY = NegotiationDecision(
    action="counter",
    rationale="Concede one rate step.",
    counter_proposal="Lower the guaranteed throughput target to 5Mbps during the outage.",
    counter_params={"guaranteedThroughputTarget": "{08:00-18:00,5Mbps}"},
)
CASE_28_PLAN = "Lower the guaranteed throughput target to 5Mbps during the outage."
CASE_28_R1_QUESTION = (
    "Overlapping time periods in the rate guarantee target prevent determining a unique target "
    "for the overlap."
)
CASE_28_R1_CONFIRM_QUESTION = CASE_28_R1_QUESTION + " Please confirm."


async def _case_28_answer(
    provider: _Provider,
    *,
    enforce_planned_step: bool = True,
) -> tuple[str, AutoPureAnswer]:
    """Run R1 (a target correction) and return the R2 answer object, so the history is real."""
    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text=CASE_28_REQUEST,
        apply_client_policy=False,
        enforce_planned_step=enforce_planned_step,
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = CASE_28_REJECT
    return await answer(_event()), answer


@pytest.mark.asyncio
async def test_a_reject_with_a_planned_step_is_retried_and_the_correction_is_sent() -> None:
    """The model gets one corrective turn; a corrected counter is what reaches the vendor."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_RETRY)

    text, answer = await _case_28_answer(provider)

    assert text == CASE_28_RETRY.counter_proposal
    assert len(provider.corrections) == 1
    assert "concession step is still available" in provider.corrections[0]
    assert "5Mbps" in provider.corrections[0]
    assert any("model corrected after the retry" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_target_correction_reject_is_not_turned_into_a_rate_step() -> None:
    """A target correction is not a concession question, even when the model rejects it."""
    provider = _RetryProvider(
        NegotiationDecision(action="reject", rationale="the overlap must be corrected"),
        NegotiationDecision(action="counter", rationale="unexpected", counter_proposal="x"),
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), request_text=CASE_28_REQUEST)

    text = await answer(_event(CASE_28_R1_CONFIRM_QUESTION))

    assert "5Mbps during the outage" not in text
    assert text == (
        "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps."
    )
    assert len(provider.corrections) == 1
    assert "non-overlapping target" in provider.corrections[0]


@pytest.mark.asyncio
async def test_a_failed_retry_sends_the_deterministic_step() -> None:
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_REJECT)

    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text=CASE_28_REQUEST,
        apply_client_policy=False,
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = CASE_28_REJECT

    text = await answer(_event())

    assert text == CASE_28_PLAN
    assert any("still rejected" in note for note in answer.last_guard_notes)
    assert any("deterministic step" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_provider_without_reconsider_sends_the_deterministic_step() -> None:
    provider = _Provider(CASE_28_REJECT)

    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text=CASE_28_REQUEST,
        apply_client_policy=False,
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = CASE_28_REJECT

    text = await answer(_event())

    assert text == CASE_28_PLAN
    assert any("no reconsider support" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_an_information_reject_is_not_retried() -> None:
    provider = _RetryProvider(
        NegotiationDecision(action="reject", rationale="cannot answer"),
        CASE_28_RETRY,
    )
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_28_REQUEST, apply_client_policy=False
    )

    text = await answer(_event("Please provide the correct region name."))

    assert text == "Reject: cannot answer"
    assert provider.corrections == []
    assert answer.last_guard_notes == []


@pytest.mark.asyncio
async def test_a_reject_with_no_step_is_not_retried() -> None:
    provider = _RetryProvider(
        NegotiationDecision(action="reject", rationale="missing value"),
        CASE_28_RETRY,
    )
    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text="Create an energy saving task with no usable value.",
        apply_client_policy=False,
    )

    text = await answer(_event())

    assert text == "Reject: missing value"
    assert provider.corrections == []


@pytest.mark.asyncio
async def test_the_planned_step_guard_can_be_disabled() -> None:
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_RETRY)

    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text=CASE_28_REQUEST,
        apply_client_policy=False,
        enforce_planned_step=False,
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = CASE_28_REJECT

    text = await answer(_event())

    assert text.startswith("Reject: ")
    assert provider.corrections == []
    assert any("guard disabled" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_bitrate_term_is_answered_by_the_deterministic_plan() -> None:
    provider = _Provider(NegotiationDecision(action="accept", rationale="unused"))
    answer = build_auto_pure_answer(provider, ClientPolicy())
    answer.set_user_request(
        "Implement energy-saving in A2ATestRegion region, the time range is from 00:00 to 22:00. "
        "ensuring user experience for 720p video."
    )

    text = await answer(_event())

    assert text == "Set the guaranteed throughput targets: 00:00-22:00→2Mbps."
    assert provider.calls == []


@pytest.mark.asyncio
async def test_the_model_answer_is_rendered_as_free_text() -> None:
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="answer",
            filled_params={"region": "A2ATestRegion"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy())
    answer.set_user_request("Create an energy saving task for A2ATestRegion.")

    text = await answer(_event("The region name is missing. Please provide the correct region name."))

    assert text == "The region is A2ATestRegion."
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_a_reject_is_sent_as_the_models_refusal() -> None:
    """A refusal is the model's answer; the guard must not turn it into a server question."""
    provider = _Provider(
        NegotiationDecision(
            action="reject",
            rationale="The request names no concrete site list.",
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy())
    answer.set_user_request("Create an energy saving task with no usable value.")

    text = await answer(_event())

    assert text == "Reject: The request names no concrete site list."


@pytest.mark.asyncio
async def test_a_reject_is_sent_on_every_round() -> None:
    provider = _Provider(
        NegotiationDecision(action="reject", rationale="the region is missing")
    )
    answer = build_auto_pure_answer(provider, ClientPolicy())
    answer.set_user_request("Create an energy saving task with no usable value.")

    texts = [await answer(_event()) for _ in range(3)]

    assert texts == ["Reject: the region is missing"] * 3


@pytest.mark.asyncio
async def test_a_grounded_answer_and_a_later_refusal_are_both_sent() -> None:
    provider = _Provider(NegotiationDecision(action="reject", rationale="missing value"))
    answer = build_auto_pure_answer(provider, ClientPolicy())
    answer.set_user_request("Create an energy saving task with no usable value.")
    assert await answer(_event()) == "Reject: missing value"

    provider.decision = NegotiationDecision(
        action="accept",
        rationale="answer",
        filled_params={"region": "A2ATestRegion"},
    )
    answer.set_user_request("Create an energy saving task for A2ATestRegion.")
    assert await answer(_event("Which region?")) == "The region is A2ATestRegion."

    provider.decision = NegotiationDecision(action="reject", rationale="missing value")
    answer.set_user_request("Create an energy saving task with no usable value.")
    assert await answer(_event()) == "Reject: missing value"


@pytest.mark.asyncio
async def test_an_information_reject_is_sent_as_the_models_refusal() -> None:
    provider = _Provider(NegotiationDecision(action="reject", rationale="cannot answer"))
    answer = build_auto_pure_answer(provider, ClientPolicy())
    answer.set_user_request("Create an energy saving task.")

    text = await answer(_event("Please provide the correct region name."))

    assert text == "Reject: cannot answer"


@pytest.mark.asyncio
async def test_a_confirmation_keeps_the_models_plain_affirmative() -> None:
    provider = _Provider(NegotiationDecision(action="accept", rationale="Confirmed."))
    answer = build_auto_pure_answer(provider, ClientPolicy())
    answer.set_user_request(
        "A power outage from 08:00 to 18:00; the guaranteed rate is 10Mbps."
    )

    text = await answer(_event("Reduce the throughput target from 10Mbps to 2Mbps; confirm it."))

    assert text == "Confirmed."


@pytest.mark.asyncio
async def test_agent_mode_skips_the_deterministic_plan() -> None:
    """The agent source must author the answer; the concession plan would decide instead."""
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="answer",
            filled_params={"region": "A2ATestRegion"},
        )
    )
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), apply_client_policy=False
    )
    answer.set_user_request(
        "Implement energy-saving in A2ATestRegion region, the time range is from 00:00 to 22:00. "
        "ensuring user experience for 720p video."
    )

    text = await answer(_event())

    assert text == "The region is A2ATestRegion."
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_a_case_condition_grounds_a_pure_answer() -> None:
    """The case's own conditions are a legitimate source for the free-text reply."""
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="answer",
            filled_params={"region": "A2ATestRegion"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy())
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions="The only valid test region is A2ATestRegion.",
        )
    )
    answer.set_user_request("Create an energy saving task.")

    text = await answer(
        _event("The region name is missing. Please provide the correct region name.")
    )

    assert text == "The region is A2ATestRegion."
    assert provider.decision_basis is not None
    assert provider.decision_basis.client_conditions.startswith("The only valid")


@pytest.mark.asyncio
async def test_agent_mode_does_not_apply_the_client_floor() -> None:
    """A2A-T agent mode skips the process policy; the pure hop must match it."""
    decision = NegotiationDecision(
        action="accept",
        rationale="answer",
        filled_params={"guaranteedThroughputTarget": "{08:00~18:00,2Mbps}"},
    )
    question = "Reduce the target to {08:00~18:00,2Mbps}."
    strict = build_auto_pure_answer(_Provider(decision), ClientPolicy(min_throughput_mbps=20))
    strict.set_user_request("guarantee 10Mbps during the outage")
    free = build_auto_pure_answer(
        _Provider(decision),
        ClientPolicy(min_throughput_mbps=20),
        apply_client_policy=False,
    )
    free.set_user_request("guarantee 10Mbps during the outage")

    assert await free(_event(question)) == (
        "Set the guaranteed throughput targets: {08:00~18:00,2Mbps}."
    )
    assert await strict(_event(question)) != (
        "Set the guaranteed throughput targets: {08:00~18:00,2Mbps}."
    )


def test_the_answer_object_exposes_the_runtime_hooks() -> None:
    answer = build_auto_pure_answer(
        _Provider(NegotiationDecision(action="accept", rationale="x")),
        ClientPolicy(),
    )

    assert isinstance(answer, AutoPureAnswer)
    assert callable(answer.set_user_request)
    assert callable(answer.set_proposal_sink)
    assert callable(answer.set_decision_sink)


@pytest.mark.asyncio
async def test_each_round_sees_the_previous_question_and_answer() -> None:
    """The vendor repeats its objection; the model must be able to take a further step."""
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="answer",
            filled_params={"region": "A2ATestRegion"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task for A2ATestRegion.")

    first = await answer(_event("Which region? Please confirm the region name."))
    await answer(_event("Still not feasible, please confirm."))

    assert provider.contexts[0] == ""
    assert provider.contexts[1] is not None
    assert "Earlier in this negotiation:" in provider.contexts[1]
    assert "Which region? Please confirm the region name." in provider.contexts[1]
    assert first in provider.contexts[1]


MULTI_REGION_QUESTION_EN = (
    "Multiple regions 'A2ATestRegion, RegionA, RegionB' are not supported. "
    "Please provide a single energy saving region."
)
MULTI_REGION_QUESTION_ZH = (
    "多个区域 'A2ATestRegion, RegionA, RegionB' 不受支持。请提供单个节能区域。"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("question", [MULTI_REGION_QUESTION_EN, MULTI_REGION_QUESTION_ZH])
async def test_a_multi_region_question_is_answered_by_the_decision_model(question: str) -> None:
    """The vendor's multi-region question is the model's to answer; no client-side picker runs."""
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="The case conditions name the region.",
            filled_params={"region": "A2ATestRegion"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Enable energy saving in A2ATestRegion, RegionA, and RegionB.")
    answer.set_decision_basis(
        DecisionBasis(
            client_conditions=(
                "When the request names several test regions, the single region to use is "
                "A2ATestRegion."
            )
        )
    )

    text = await answer(_event(question))

    assert text == "The region is A2ATestRegion."
    assert len(provider.calls) == 1
    assert provider.decision_basis is not None
    assert "single region to use is A2ATestRegion" in provider.decision_basis.client_conditions


@pytest.mark.asyncio
async def test_a_multi_region_refusal_is_sent_as_the_client_refusal() -> None:
    """A model refusal must not be rewritten into a request for the value (run 6518473d)."""
    provider = _Provider(
        NegotiationDecision(
            action="reject",
            rationale="The client has no authority to consolidate multiple regions.",
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Enable energy saving in A2ATestRegion, RegionA, and RegionB.")

    text = await answer(_event(MULTI_REGION_QUESTION_EN))

    assert text == "Reject: The client has no authority to consolidate multiple regions."
    assert "Please provide" not in text
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_an_accept_without_filled_values_is_rendered_from_its_rationale() -> None:
    """An accept that carries no value still has to produce a non-empty answer."""
    provider = _Provider(
        NegotiationDecision(action="accept", rationale="The region is A2ATestRegion.")
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Enable energy saving in A2ATestRegion, RegionA, and RegionB.")

    text = await answer(_event(MULTI_REGION_QUESTION_EN))

    assert text == "The region is A2ATestRegion."
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_a_refusal_reason_is_not_relayed_as_a_request_for_the_value() -> None:
    """Our own reason for refusing must not become "please provide the value (that reason)"."""
    provider = _Provider(
        NegotiationDecision(
            action="reject",
            rationale="The client has no authority to name a region for the operator.",
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task for A2ATestRegion.")

    text = await answer(_event("Which region should the plan apply to?"))

    assert text.startswith("Reject: The client has no authority")
    assert "Please provide" not in text


@pytest.mark.asyncio
async def test_the_overlap_report_is_answered_with_the_corrected_target() -> None:
    """Field run 0dad00a4: the guard dropped this counter and the run ended without a reply."""
    counter = (
        "Use non-overlapping windows: 10 Mbit/s from 08:00 to 11:00 and 5 Mbit/s from 11:00 to "
        "18:00."
    )
    target = "{08:00-11:00,10Mbps},{11:00-18:00,5Mbps}"
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="The original windows overlap between 11:00 and 12:00.",
            counter_proposal=counter,
            counter_params={"guaranteedThroughputTarget": target},
            filled_params={"guaranteedThroughputTarget": target},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request(
        "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone experienced a "
        "power outage from 08:00 to 18:00, the guaranteed bandwidth needs to be modified to "
        "10 Mbit/s from 08:00 to 12:00 and 5 Mbit/s from 11:00 to 18:00."
    )

    text = await answer(
        _event(
            "Overlapping time periods in the rate guarantee target prevent determining a unique "
            "target for the overlap."
        )
    )

    assert text == counter
    assert len(provider.calls) == 1
    assert answer.last_skip_reason == ""


@pytest.mark.asyncio
async def test_an_information_question_keeps_a_counter_that_carries_a_grounded_target() -> None:
    """A vendor may phrase a broken target as an information question; the correction still travels."""
    target = "{08:00-11:00,10Mbps},{11:00-18:00,5Mbps}"
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="split the overlapping window",
            counter_proposal="10Mbps from 08:00 to 11:00 and 5Mbps from 11:00 to 18:00.",
            counter_params={"guaranteedThroughputTarget": target},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request(
        "Guarantee 10 Mbit/s from 08:00 to 12:00 and 5 Mbit/s from 11:00 to 18:00."
    )

    text = await answer(_event("Please correct the guaranteed throughput target."))

    assert text == "10Mbps from 08:00 to 11:00 and 5Mbps from 11:00 to 18:00."


@pytest.mark.asyncio
async def test_an_information_counter_with_an_invented_target_is_sent_and_annotated() -> None:
    """The guard annotates an ungrounded value; it no longer suppresses the model's reply."""
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="raise the rate",
            counter_proposal="Raise the rate to 20Mbps.",
            counter_params={"guaranteedThroughputTarget": "{08:00-18:00,20Mbps}"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Guarantee 10Mbps from 08:00 to 18:00.")

    text = await answer(_event("Please provide the correct region name."))

    assert text == "Raise the rate to 20Mbps."
    assert any("ungrounded" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_an_information_counter_takes_a_basis_region() -> None:
    """Case 61: the missing region is in the case conditions, not in the request or question."""
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="the case names the region",
            counter_proposal="The region is A2ATestRegion1.",
            filled_params={"region": "A2ATestRegion1"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions="The region for this request is A2ATestRegion1.",
        )
    )
    answer.set_user_request("Create an energy saving task.")

    text = await answer(
        _event("The energy saving region is missing. Please provide the region.")
    )

    assert text == "The region is A2ATestRegion1."


@pytest.mark.asyncio
async def test_an_information_counter_takes_a_basis_target() -> None:
    """Cases 27/36/67/68/31: the accepted rate is only in the case conditions."""
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="the case names the rate",
            counter_proposal="Set the guaranteed throughput targets: 08:00-12:00→10Mbps.",
            counter_params={"guaranteedThroughputTarget": "{08:00-12:00,10Mbps}"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions="The maximum guaranteed rate the client accepts is 10Mbps.",
        )
    )
    answer.set_user_request(
        "During the 08:00-12:00 outage, maximize the rate as much as possible."
    )

    text = await answer(
        _event("Guaranteed throughput target by site is missing. Please provide it.")
    )

    assert text == "Set the guaranteed throughput targets: 08:00-12:00→10Mbps."


@pytest.mark.asyncio
async def test_an_information_counter_takes_a_basis_non_target_value() -> None:
    """Case 87/20/38: a RAT correction is a value answer, not an invented target."""
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="the case names the valid RAT",
            counter_proposal="The RAT of the energy saving cell is NR.",
            filled_params={"rat": "NR"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions="2G is not supported; the energy-saving cell RAT is NR.",
        )
    )
    answer.set_user_request("Implement energy-saving for 2G in A2ATestRegion.")

    text = await answer(
        _event("The Energy saving cell RAT format is invalid. Please provide a valid value.")
    )

    assert text == "The RAT of the energy saving cell is NR."


@pytest.mark.asyncio
async def test_an_information_counter_takes_a_basis_site_list() -> None:
    """Case 32: the model joins the sites with commas; each site must ground independently."""
    sites = "LTE_81255_Lampsite, BTS59005G101_246_11_8, LTE_RF_1039"
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="the case conditions list the sites",
            counter_proposal=f"The sites are {sites} in A2ATestRegion area.",
            filled_params={"siteList": sites},
            counter_params={"siteList": sites},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions=(
                "The sites affected by the outage in A2ATestRegion are LTE_81255_Lampsite, "
                "BTS59005G101_246_11_8 and LTE_RF_1039."
            ),
        )
    )
    answer.set_user_request(
        "Modify the energy-saving plan for LTE_81255_Lampsite, BTS59005G101_246_11_8, and a "
        "few others in A2ATestRegion region."
    )

    text = await answer(
        _event(
            "The site list is not fully determined due to a vague reference 'a few others'. "
            "Please provide the complete concrete site list."
        )
    )

    assert text == f"The sites are {sites} in A2ATestRegion area."


@pytest.mark.asyncio
async def test_a_prose_only_information_counter_is_sent_and_annotated() -> None:
    """A prose-only answer is the model's reply; it is sent and flagged for review."""
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="the case names the region",
            counter_proposal="The region is A2ATestRegion1.",
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions="The region for this request is A2ATestRegion1.",
        )
    )
    answer.set_user_request("Create an energy saving task.")

    text = await answer(
        _event("The energy saving region is missing. Please provide the region.")
    )

    assert text == "The region is A2ATestRegion1."
    assert any("prose-only" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_bare_accept_to_a_target_conflict_is_sent_and_annotated() -> None:
    """Case 88 R1: the model's bare accept is sent; the annotation says it states no value."""
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="the request states no overlap",
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request(
        "Modify the guaranteed bandwidth to 10 Mbit/s from 08:00 to 12:00 and "
        "5 Mbit/s from 10:00 to 18:00."
    )

    text = await answer(
        _event(
            "Overlapping time periods in the rate guarantee target prevent determining a unique "
            "target for the overlap."
        )
    )

    assert text == "the request states no overlap"
    assert any("bare accept" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_counter_prose_with_an_invented_rate_is_sent_and_annotated() -> None:
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="raise the rate",
            counter_proposal="Raise the rate to 20Mbps.",
            filled_params={"guaranteedThroughputTarget": "{08:00-12:00,10Mbps}"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions="The maximum guaranteed rate the client accepts is 10Mbps.",
        )
    )
    answer.set_user_request("During the outage, maximize the rate.")

    text = await answer(
        _event("Guaranteed throughput target by site is missing. Please provide it.")
    )

    assert text == "Raise the rate to 20Mbps."
    assert any("ungrounded counter rate" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_policy_run_reads_a_counter_written_in_mbit_units() -> None:
    """The model restates the request's ``Mbit/s``; the policy rate check must read it."""
    provider = _Provider(
        NegotiationDecision(
            action="counter",
            rationale="split the overlapping window",
            counter_proposal="Use 10 Mbit/s from 08:00 to 11:00 and 5 Mbit/s from 11:00 to 18:00.",
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy())
    answer.set_user_request(
        "Guarantee 10 Mbit/s from 08:00 to 12:00 and 5 Mbit/s from 11:00 to 18:00."
    )

    text = await answer(
        _event(
            "Overlapping time periods in the rate guarantee target prevent determining a unique "
            "target for the overlap."
        )
    )

    assert text == "Use 10 Mbit/s from 08:00 to 11:00 and 5 Mbit/s from 11:00 to 18:00."


@pytest.mark.asyncio
async def test_the_round_and_budget_follow_the_flow_not_the_vendor() -> None:
    """The vendor numbers no rounds; the prompt must still state the real round and budget."""
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="answer",
            filled_params={"region": "A2ATestRegion"},
        )
    )
    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        apply_client_policy=False,
        max_rounds=8,
    )
    answer.set_user_request("Create an energy saving task for A2ATestRegion.")

    await answer(_event())
    await answer(_event())

    assert [session.round for session in provider.sessions] == [1, 2]
    assert provider.sessions[-1].max_rounds == 8


@pytest.mark.asyncio
async def test_the_earlier_run_memory_is_not_mixed_into_the_negotiation_history() -> None:
    """A previous run's values are not this negotiation's earlier rounds."""
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="answer",
            filled_params={"region": "A2ATestRegion"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task for A2ATestRegion.")
    answer.set_conversation_context("user: an old request\nassistant: an old answer")

    await answer(_event("Which region?"))

    assert provider.contexts == [""]


@pytest.mark.asyncio
async def test_a_rejection_is_recorded_in_the_history() -> None:
    """The history records what was actually sent, including the refusal."""
    provider = _Provider(NegotiationDecision(action="reject", rationale="missing value"))
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task with no usable value.")

    await answer(_event())
    await answer(_event())

    history = provider.contexts[-1]
    assert history is not None
    assert "Reject: missing value" in history


@pytest.mark.asyncio
async def test_a_decision_with_no_content_falls_back_to_the_server_ask() -> None:
    """Only a decision with nothing to send keeps the deterministic ask fallback."""
    provider = _Provider(NegotiationDecision(action="counter", rationale=""))
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task.")

    text = await answer(_event("Please provide the correct region name."))

    assert text == ASK_TEMPLATE.format(item="Region")


@pytest.mark.asyncio
async def test_a_long_rationale_is_excerpted_at_a_sentence_boundary() -> None:
    provider = _Provider(
        NegotiationDecision(
            action="reject",
            rationale=(
                "The request names no site list. It also omits the outage window and the "
                "guaranteed throughput target for every site in the region, which the client "
                "cannot infer from the proposal alone because the proposal only states a "
                "feasibility verdict, and the client cannot recover the value."
            ),
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task with no usable value.")

    text = await answer(_event())

    assert text == "Reject: The request names no site list."


@pytest.mark.asyncio
async def test_an_unlisted_field_rationale_is_not_relayed_as_the_vendors_omission() -> None:
    """Our own reading must not be dressed up as the field the vendor forgot to name."""
    provider = _Provider(
        NegotiationDecision(
            action="reject",
            rationale=(
                "The proposal does not list the specific required information items that are "
                "missing."
            ),
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task with no usable value.")

    text = await answer(_event())

    assert text == (
        "Reject: The proposal does not list the specific required information items that are "
        "missing."
    )


@pytest.mark.asyncio
async def test_a_reject_without_a_named_item_states_the_models_own_reason() -> None:
    """A refusal with no missing field is a refusal; do not disguise it as a request for a value."""
    provider = _Provider(
        NegotiationDecision(
            action="reject",
            rationale="The requested rate violates the client hard floor.",
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Guarantee 10Mbps from 08:00 to 18:00.")

    text = await answer(_event("Reduce the target to {08:00~18:00,2Mbps}."))

    assert text == "Reject: The requested rate violates the client hard floor."
    assert "Please provide" not in text


@pytest.mark.asyncio
async def test_an_ungrounded_accept_is_sent_and_annotated() -> None:
    """An ungrounded value is the model's reply; it is sent and flagged, not turned into a question."""
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="answer",
            filled_params={"region": "InventedRegion"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task.")

    text = await answer(_event("Please confirm."))

    assert text == "The region is InventedRegion."
    assert any("ungrounded region" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_an_ungrounded_accept_is_annotated_and_a_grounded_one_is_clean() -> None:
    """The annotation explains what grounding missed; it never suppresses the reply."""
    provider = _Provider(
        NegotiationDecision(
            action="accept",
            rationale="answer",
            filled_params={"region": "A2ATestRegion"},
        )
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task.")

    text = await answer(_event("Not feasible, please confirm."))

    assert text == "The region is A2ATestRegion."
    assert any("ungrounded region" in note for note in answer.last_guard_notes)

    provider.decision = NegotiationDecision(
        action="accept",
        rationale="answer",
        filled_params={"region": "A2ATestRegion"},
    )
    answer.set_user_request("Create an energy saving task for A2ATestRegion.")
    assert await answer(_event("Which region?")) == "The region is A2ATestRegion."
    assert answer.last_guard_notes == []


CASE_28_R2_ECHO = (
    "Not feasible, please confirm.\n"
    "The task is to modify the guaranteed bandwidth for LTE_RF_1039 and "
    "NRDT_Peru_102_63_21_15 in A2ATestRegion during a power outage scenario (08:00–18:00).\n"
    "Current targets:\n"
    "- 10 Mbps from 08:00 to 11:00\n"
    "- 5 Mbps from 11:00 to 18:00\n"
    "Please confirm whether you still want to proceed with these targets, or provide adjusted "
    "rates/time ranges that are feasible."
)
CASE_28_R3_ECHO = (
    "Not feasible, please confirm. The current targets:\n"
    "- 5 Mbps from 08:00 to 11:00\n"
    "- 5 Mbps from 11:00 to 18:00\n"
    "Please provide adjusted rates/time ranges that are feasible."
)
CASE_30_REQUEST = (
    "Due to power outages at LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion area "
    "from 08:00 to 10:00 and from 15:00 to 18:00 on the second day, the guaranteed bandwidth for "
    "LTE_RF_1039 and NRDT_Peru_102_63_21_15 during the power outage period needs to be modified "
    "to 15 Mbps."
)


def _case_30_echo(rate: str, *, suffix: str = "") -> str:
    return (
        "Not feasible, please confirm. The task is to modify the guaranteed bandwidth for "
        "LTE_RF_1039 and NRDT_Peru_102_63_21_15 in A2ATestRegion during a power outage scenario. "
        f"The current rate target is {rate} Mbps during 08:00-10:00 and {rate} Mbps during "
        f"15:00-18:00. Please provide the rate and time range in HH:MM-HH:MM format.{suffix}"
    )


@pytest.mark.asyncio
async def test_the_case_28_echo_reply_still_enforces_the_planned_step() -> None:
    """Blue-zone case 28 R2: the EMS restated the corrected target; the reject must not go out."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_REJECT)

    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text=CASE_28_REQUEST,
        apply_client_policy=False,
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = CASE_28_REJECT

    text = await answer(_event(CASE_28_R2_ECHO))

    assert text == CASE_28_PLAN
    assert any("still rejected" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_the_case_28_ladder_continues_on_the_next_echo_round() -> None:
    """R3 must move from 5Mbps to 2Mbps instead of repeating the previous answer."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_REJECT)

    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text=CASE_28_REQUEST,
        apply_client_policy=False,
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = CASE_28_REJECT
    first = await answer(_event(CASE_28_R2_ECHO))
    second = await answer(_event(CASE_28_R3_ECHO))

    assert first == CASE_28_PLAN
    assert second == "Lower the guaranteed throughput target to 2Mbps during the outage."


@pytest.mark.asyncio
async def test_the_policy_run_walks_the_ladder_over_echo_rounds() -> None:
    """A policy run must not repeat 10Mbps when the vendor echoes the current target each round."""
    provider = _Provider(NegotiationDecision(action="accept", rationale="unused"))
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_30_REQUEST, apply_client_policy=True
    )

    first = await answer(_event(_case_30_echo("15", suffix=" Please adjust."), 1))
    second = await answer(_event(_case_30_echo("10", suffix=" Still too high."), 2))
    third = await answer(_event(_case_30_echo("5", suffix=" One more try."), 3))

    assert "10Mbps" in first and "08:00-10:00" in first and "15:00-18:00" in first
    assert "5Mbps" in second
    assert "2Mbps" in third
    assert provider.calls == []


@pytest.mark.asyncio
async def test_a_condition_floor_stops_the_planned_step_guard() -> None:
    """Case conditions take precedence over the built-in ladder."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_RETRY)
    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text=CASE_28_REQUEST,
        apply_client_policy=False,
    )
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions="The client's minimum guaranteed throughput is 8Mbps.",
        )
    )

    text = await answer(_event(CASE_28_R2_ECHO))

    assert text.startswith("Reject: ")
    assert provider.corrections == []


@pytest.mark.asyncio
async def test_a_condition_custom_ladder_skips_the_deterministic_plan() -> None:
    """A case that defines its own ladder lets the decision model use it."""
    provider = _Provider(
        NegotiationDecision(action="counter", rationale="use the case ladder", counter_proposal="Lower to 8Mbps.")
    )
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_30_REQUEST, apply_client_policy=True
    )
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions="The concession ladder for this case is 8Mbps then 4Mbps.",
        )
    )

    text = await answer(_event(_case_30_echo("15"), 1))

    assert text == "Lower to 8Mbps."
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_a_condition_custom_ladder_skips_the_planned_step_guard() -> None:
    """A custom ladder is the case's acceptance ground, not the built-in guard's to overrule."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_RETRY)
    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text=CASE_28_REQUEST,
        apply_client_policy=False,
    )
    answer.set_decision_basis(
        DecisionBasis(
            principles_version="test",
            client_conditions="The concession ladder for this case is 8Mbps then 4Mbps.",
        )
    )

    text = await answer(_event())

    assert text.startswith("Reject: ")
    assert provider.corrections == []
    assert any("custom concession ladder" in note for note in answer.last_guard_notes)

CASE_28_R2_PROPOSED_RATES = (
    "Not feasible, please confirm. The requested values need a small adjustment before this task "
    "can continue.\n\n"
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
)


@pytest.mark.asyncio
async def test_the_case_28_proposed_rates_echo_enforces_the_planned_step() -> None:
    """Yellow-zone case 28 R2 (2026-12-17): the echoed rates must not disable the guard."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_REJECT)

    answer = build_auto_pure_answer(
        provider,
        ClientPolicy(),
        request_text=CASE_28_REQUEST,
        apply_client_policy=False,
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = CASE_28_REJECT

    text = await answer(_event(CASE_28_R2_PROPOSED_RATES))

    assert text == CASE_28_PLAN
    assert any("still rejected" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_the_policy_run_answers_the_proposed_rates_echo_with_the_ladder() -> None:
    provider = _Provider(CASE_28_REJECT)
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_28_REQUEST, apply_client_policy=True
    )

    text = await answer(_event(CASE_28_R2_PROPOSED_RATES))

    assert text == CASE_28_PLAN
    assert provider.calls == []


CASE_29_REQUEST = (
    "Due to a power outage at LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion area "
    "from 08:00 to 18:00 on the second day, the guaranteed bandwidth of LTE_RF_1039 needs to be "
    "changed to 15 Mbit/s from 08:00 to 18:00, and the guaranteed bandwidth of "
    "NRDT_Peru_102_63_21_15 needs to be changed to 2 Mbit/s from 08:00 to 18:00."
)
CASE_29_QUESTION = (
    "Not feasible, please confirm. The current configuration leaves a gap between the outage "
    "length and the requested rate. Power outage 08:00-18:00 lasts 10h, and the rate targets "
    "15Mbit/s during 08:00-18:00;"
)
CASE_29_STEP = (
    "Lower the guaranteed throughput target for LTE_RF_1039 to 10Mbps during the outage."
)
CASE_28_REPEAT = (
    "Set the guaranteed throughput targets: 08:00-11:00,10Mbps,11:00-18:00,5Mbps."
)


@pytest.mark.asyncio
async def test_a_placeholder_accept_is_retried_with_the_planned_step() -> None:
    """Issue 1: the model copied ``rationale='...'`` for an infeasible proposal."""
    provider = _RetryProvider(
        NegotiationDecision(action="accept", rationale="..."),
        NegotiationDecision(action="counter", rationale="concede", counter_proposal=CASE_29_STEP),
    )
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_29_REQUEST, apply_client_policy=False
    )

    text = await answer(_event(CASE_29_QUESTION))

    assert text == CASE_29_STEP
    assert len(provider.corrections) == 1
    assert "10Mbps" in provider.corrections[0]
    assert any("placeholder retry: model corrected" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_placeholder_accept_falls_back_to_the_deterministic_step() -> None:
    provider = _RetryProvider(
        NegotiationDecision(action="accept", rationale="..."),
        NegotiationDecision(action="accept", rationale="..."),
    )
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_29_REQUEST, apply_client_policy=False
    )

    text = await answer(_event(CASE_29_QUESTION))

    assert text == CASE_29_STEP
    assert text != "..."
    assert any("sent the deterministic step" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_placeholder_answer_on_an_information_question_is_retried() -> None:
    provider = _RetryProvider(
        NegotiationDecision(action="accept", rationale="..."),
        NegotiationDecision(
            action="accept",
            rationale="answer",
            filled_params={"region": "A2ATestRegion"},
        ),
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task for A2ATestRegion.")

    text = await answer(
        _event("The region name is missing. Please provide the correct region name.")
    )

    assert text == "The region is A2ATestRegion."
    assert len(provider.corrections) == 1
    assert any("placeholder retry: model corrected" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_contentless_accept_is_not_rendered_as_an_affirmative() -> None:
    """Degrading a copied placeholder accept must never turn into 'Accepted. Please proceed.'."""
    provider = _RetryProvider(
        NegotiationDecision(action="accept", rationale="..."),
        None,
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), apply_client_policy=False)
    answer.set_user_request("Create an energy saving task with no usable value.")

    text = await answer(_event("Not feasible, please confirm."))

    assert text == ""
    assert "Accepted" not in text
    assert answer.last_skip_reason


@pytest.mark.asyncio
async def test_a_repeated_feasibility_answer_is_sent_unchanged_without_a_progress_guard() -> None:
    """The decision model owns a normal counter; no repeat heuristic rewrites it."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_RETRY)

    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_28_REQUEST, apply_client_policy=False
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    repeated = NegotiationDecision(
        action="counter", rationale="restated", counter_proposal=CASE_28_REPEAT
    )
    provider.decision = repeated

    text = await answer(_event("Not feasible, please confirm."))

    assert text == CASE_28_REPEAT
    assert provider.corrections == []
    assert not any("progress guard" in note for note in answer.last_guard_notes)


@pytest.mark.asyncio
async def test_a_correct_concession_with_an_old_rate_in_its_rationale_is_sent_unchanged() -> None:
    """Yellow-zone 4c553944: a rationale restating the rejected 15Mbps is not the answer."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_RETRY)
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_30_REQUEST, apply_client_policy=False
    )
    conceded = NegotiationDecision(
        action="counter",
        rationale="The server rejects the 15 Mbps target, so lower the target to 10 Mbps.",
        counter_proposal=(
            "Set the guaranteed throughput targets: "
            "08:00-10:00→10Mbps,15:00-18:00→10Mbps."
        ),
        counter_params={
            "guaranteedThroughputTarget": "{08:00-10:00,10Mbps},{15:00-18:00,10Mbps}"
        },
    )
    provider.decision = conceded

    text = await answer(_event("Not feasible, please lower the guaranteed throughput target."))

    assert text == conceded.counter_proposal
    assert provider.corrections == []


@pytest.mark.asyncio
async def test_a_correct_split_concession_with_previous_rates_in_rationale_is_sent_unchanged() -> None:
    """Yellow-zone 2e387ef9: a rationale echoing 10/5Mbps must not mark 5/5Mbps as repeated."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_RETRY)
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_28_REQUEST, apply_client_policy=False
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    conceded = NegotiationDecision(
        action="counter",
        rationale=(
            "The previously sent 08:00-12:00→10Mbps,12:00-18:00→5Mbps was too high; "
            "lower both windows to 5Mbps."
        ),
        counter_proposal=(
            "Set the guaranteed throughput targets: 08:00-12:00→5Mbps,12:00-18:00→5Mbps."
        ),
        counter_params={
            "guaranteedThroughputTarget": "{08:00-12:00,5Mbps},{12:00-18:00,5Mbps}"
        },
    )
    provider.decision = conceded

    text = await answer(_event("Not feasible, please lower the guaranteed throughput target."))

    assert text == conceded.counter_proposal
    assert provider.corrections == []


@pytest.mark.asyncio
async def test_a_retry_that_concedes_past_the_step_falls_back_to_the_deterministic_step() -> None:
    """A corrective retry must name the step, not a lower rung the guard did not request."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_REJECT)

    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_28_REQUEST, apply_client_policy=False
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = CASE_28_REJECT
    provider.retried = NegotiationDecision(
        action="counter",
        rationale="concede further",
        counter_proposal="Lower the guaranteed throughput target to 2Mbps during the outage.",
        counter_params={"guaranteedThroughputTarget": "{08:00-18:00,2Mbps}"},
    )

    text = await answer(_event("Not feasible, please confirm."))

    assert text == CASE_28_PLAN
    assert "2Mbps" not in text
    assert len(provider.corrections) == 1
    assert any(
        "planned-step retry: model still rejected; sent the deterministic step" in note
        for note in answer.last_guard_notes
    )


@pytest.mark.asyncio
async def test_a_retry_rationale_echoing_the_rejected_rate_still_matches_the_step() -> None:
    """Only the retry's sendable fields are compared with the step, not its rationale."""
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_REJECT)

    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_28_REQUEST, apply_client_policy=False
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = CASE_28_REJECT
    provider.retried = NegotiationDecision(
        action="counter",
        rationale="The server rejected the 10Mbps target; the step is 5Mbps.",
        counter_proposal=CASE_28_PLAN,
        counter_params={"guaranteedThroughputTarget": "{08:00-18:00,5Mbps}"},
    )

    text = await answer(_event("Not feasible, please confirm."))

    assert text == CASE_28_PLAN
    assert any(
        "planned-step retry: model corrected after the retry" in note
        for note in answer.last_guard_notes
    )


@pytest.mark.asyncio
async def test_a_legitimate_concession_by_the_model_is_sent_unchanged() -> None:
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_RETRY)
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_28_REQUEST, apply_client_policy=False
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    conceded = NegotiationDecision(
        action="counter",
        rationale="concede",
        counter_proposal=(
            "Set the guaranteed throughput targets: 08:00-12:00→5Mbps,12:00-18:00→5Mbps."
        ),
    )
    provider.decision = conceded

    text = await answer(_event("Not feasible, please confirm."))

    assert text == conceded.counter_proposal
    assert provider.corrections == []


@pytest.mark.asyncio
async def test_a_repeated_feasibility_round_tells_the_model_the_previous_answer() -> None:
    provider = _RetryProvider(CASE_28_REJECT, CASE_28_RETRY)
    answer = build_auto_pure_answer(
        provider, ClientPolicy(), request_text=CASE_28_REQUEST, apply_client_policy=False
    )
    provider.decision = CASE_28_R1
    await answer(_event(CASE_28_R1_QUESTION))
    provider.decision = NegotiationDecision(
        action="counter",
        rationale="concede",
        counter_proposal=CASE_28_PLAN,
    )

    await answer(_event("Not feasible, please confirm."))

    context = provider.contexts[-1]
    assert context is not None
    assert "The server raised a feasibility objection without naming a concrete alternative" in context
    assert "Take one further concession step" in context
    assert CASE_28_R1.counter_proposal in context


@pytest.mark.asyncio
async def test_a_target_correction_reject_is_retried_and_the_correction_is_sent() -> None:
    corrected = "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps."
    provider = _RetryProvider(
        NegotiationDecision(action="reject", rationale="the overlap is ambiguous"),
        NegotiationDecision(action="counter", rationale="split", counter_proposal=corrected),
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), request_text=CASE_28_REQUEST)

    text = await answer(_event(CASE_28_R1_QUESTION))

    assert text == corrected
    assert len(provider.corrections) == 1
    assert "non-overlapping target" in provider.corrections[0]
    assert any(
        "target-correction retry: model corrected" in note for note in answer.last_guard_notes
    )


@pytest.mark.asyncio
async def test_a_target_correction_overlap_reject_falls_back_to_the_deterministic_target() -> None:
    provider = _RetryProvider(
        NegotiationDecision(action="reject", rationale="the overlap is ambiguous"),
        NegotiationDecision(action="reject", rationale="still no usable target"),
    )
    answer = build_auto_pure_answer(provider, ClientPolicy(), request_text=CASE_89_REQUEST)

    text = await answer(_event(CASE_28_R1_QUESTION))

    assert text == (
        "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps."
    )
    assert any(
        "target-correction retry: model still rejected; sent the deterministic correction"
        in note
        for note in answer.last_guard_notes
    )


CASE_89_REQUEST = CASE_28_REQUEST.replace("from 11:00 to 18:00", "from 09:00 to 18:00")
