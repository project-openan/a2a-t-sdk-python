"""Tests of the pure A2A confirmation answer and its plain-text rendering."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from ossagent.negotiation.adapters import DecisionTimeoutError
from ossagent.negotiation.adapters.pure_confirmation import NO_ADJUSTMENT_TEXT, PureConfirmationAnswer
from ossagent.negotiation.domain.pure.policy import render_pure_answer
from data_model.models import NegotiationDecision
from data_model.run_constants import MODE_CONFIRM, MODE_MANUAL

from tests.support.decision_provider import ScriptedDecisionProvider


def _question() -> dict[str, object]:
    pure: dict[str, object] = {
        "kind": "negotiation",
        "phase": "question",
        "round": 1,
        "maxRounds": 5,
    }
    return {
        "kind": "status",
        "task_id": "outer-1",
        "context_id": "ctx-1",
        "state": "TASK_STATE_INPUT_REQUIRED",
        "text": "Please provide a real region.",
        "metadata": {"pure": pure},
    }


def test_render_pure_answer_uses_the_supplied_values() -> None:
    decision = NegotiationDecision(action="accept", rationale="Region A", filled_params={"region": "Region A"})

    assert render_pure_answer(decision) == "The region is Region A."


def test_render_pure_answer_renders_every_supplied_value() -> None:
    decision = NegotiationDecision(
        action="accept",
        rationale="Keep the agreed target.",
        filled_params={"region": "Region A", "guaranteedThroughputTarget": "{00:00~06:00,2Mbps}"},
    )

    text = render_pure_answer(decision)

    # The pure hop carries one text and no structured channel: dropping a supplied value means the
    # vendor never sees it (the W-PURE-2 field bug).
    assert "The region is Region A." in text
    assert "Set the guaranteed throughput targets: {00:00~06:00,2Mbps}." in text


def test_render_pure_answer_keeps_unknown_parameters() -> None:
    decision = NegotiationDecision(
        action="accept",
        rationale="Keep the agreed target.",
        filled_params={"region": "Region A", "customField": "value"},
    )

    assert "customField: value." in render_pure_answer(decision)


async def test_confirm_mode_publishes_the_recommendation_and_sends_the_answer() -> None:
    recommendation = NegotiationDecision(
        action="accept",
        rationale="Region A",
        filled_params={"region": "Region A"},
    )
    answer = PureConfirmationAnswer(
        mode=MODE_CONFIRM,
        timeout_seconds=1.0,
        recommender=ScriptedDecisionProvider([recommendation]),
    )
    proposals: list[object] = []
    recommendations: list[NegotiationDecision | None] = []
    decisions: list[NegotiationDecision] = []
    answer.set_proposal_sink(lambda propose, session: proposals.append(propose))
    answer.set_recommendation_sink(
        lambda decision, propose, session: recommendations.append(decision)
    )
    answer.set_decision_sink(lambda decision, propose, session: decisions.append(decision))

    pending = asyncio.create_task(answer(_question()))
    await asyncio.sleep(0)
    answer.submit(NegotiationDecision(action="accept", rationale="Region A", filled_params={"region": "Region A"}))
    text = await pending

    assert text == "The region is Region A."
    assert proposals[0].content == "Please provide a real region."  # type: ignore[union-attr]
    assert recommendations and recommendations[0] is not None
    assert recommendations[0].rationale == "Region A"
    assert decisions and decisions[0].filled_params == {"region": "Region A"}


async def test_manual_mode_does_not_publish_a_recommendation() -> None:
    answer = PureConfirmationAnswer(mode=MODE_MANUAL, timeout_seconds=1.0)
    recommendations: list[NegotiationDecision | None] = []
    answer.set_recommendation_sink(
        lambda decision, propose, session: recommendations.append(decision)
    )

    pending = asyncio.create_task(answer(_question()))
    await asyncio.sleep(0)
    answer.submit(NegotiationDecision(action="accept", rationale="Region A", filled_params={"region": "Region A"}))
    await pending

    assert recommendations == []


class _FailingRecommender:
    """A local decision model that cannot answer."""

    async def respond(self, propose: object, session: object) -> NegotiationDecision:
        del propose, session
        raise RuntimeError("model unavailable")


async def test_confirm_mode_reports_a_failed_local_recommender() -> None:
    """A failed local recommendation is published as unavailable; the operator still decides."""
    answer = PureConfirmationAnswer(
        mode=MODE_CONFIRM,
        timeout_seconds=1.0,
        recommender=_FailingRecommender(),  # type: ignore[arg-type]
    )
    recommendations: list[NegotiationDecision | None] = []
    answer.set_recommendation_sink(lambda decision, propose, session: recommendations.append(decision))

    pending = asyncio.create_task(answer(_question()))
    await asyncio.sleep(0)
    answer.submit(NegotiationDecision(action="accept", rationale="Region A", filled_params={"region": "Region A"}))
    assert await pending == "The region is Region A."

    assert recommendations == [None]
    assert answer.last_recommendation_error is not None
    assert "model unavailable" in answer.last_recommendation_error


async def test_a_typed_answer_is_sent_verbatim() -> None:
    """The pure hop negotiates in prose; re-rendering the preview loses the operator's wording."""
    answer = PureConfirmationAnswer(mode=MODE_CONFIRM, timeout_seconds=1.0)
    pending = asyncio.create_task(answer(_question()))
    await asyncio.sleep(0)
    answer.set_answer_text("OK, lower to 2Mbps during the outage.")
    answer.submit(
        NegotiationDecision(
            action="accept",
            rationale="The operator confirmed the lower rate.",
            filled_params={"guaranteedThroughputTarget": "2Mbps"},
        )
    )

    assert await pending == "OK, lower to 2Mbps during the outage."


async def test_an_expired_window_is_reported_and_the_wait_continues() -> None:
    """The local window is an observation budget: it must not end the run or answer for the page."""
    answer = PureConfirmationAnswer(mode=MODE_CONFIRM, timeout_seconds=0.01)
    expired: list[object] = []
    answer.set_wait_sink(expired.append)
    pending = asyncio.create_task(answer(_question()))
    await asyncio.sleep(0.05)
    assert not pending.done()
    assert expired
    assert isinstance(expired[-1], DecisionTimeoutError)
    assert expired[-1].expired_windows >= 1

    answer.submit(NegotiationDecision(action="accept", rationale="Region A", filled_params={"region": "Region A"}))
    assert await pending == "The region is Region A."


def test_the_question_metadata_is_only_sample_local() -> None:
    """Sanity: the fixture matches the event shape the pure flow normalizes."""
    metadata = _question()["metadata"]
    assert isinstance(metadata, Mapping)
    assert metadata["pure"]["kind"] == "negotiation"


async def test_a_peer_that_does_not_number_its_rounds_gets_a_sequence() -> None:
    """Two unlabelled questions are rounds 1 and 2, like the A2A-T propose counter."""
    answer = PureConfirmationAnswer(mode=MODE_MANUAL, timeout_seconds=1.0)
    rounds: list[int] = []
    answer.set_proposal_sink(lambda propose, session: rounds.append(session.round))
    question = _question()
    metadata = question["metadata"]
    assert isinstance(metadata, dict)
    pure = metadata["pure"]
    assert isinstance(pure, dict)
    pure.pop("round")

    for _ in range(2):
        pending = asyncio.create_task(answer(question))
        await asyncio.sleep(0)
        answer.submit(
            NegotiationDecision(action="accept", rationale="Region A", filled_params={"region": "Region A"})
        )
        await pending

    assert rounds == [1, 2]


def _vendor_confirmation_question() -> dict[str, object]:
    """The vendor's pure-A2A question: fixed prose that names no value."""
    return {
        "kind": "status",
        "task_id": "task-1",
        "context_id": "ctx-1",
        "state": "TASK_STATE_INPUT_REQUIRED",
        "text": "Not feasible, please confirm",
        "metadata": {"pure": {"kind": "negotiation", "phase": "question", "round": 1, "maxRounds": 5}},
    }


async def _accept(answer: PureConfirmationAnswer, question: dict[str, object]) -> str:
    task = asyncio.create_task(answer(question))
    await asyncio.sleep(0)
    answer.submit(NegotiationDecision(action="accept", rationale="ok"))
    return await task


async def test_a_value_less_accept_becomes_an_explicit_refusal_after_the_budget() -> None:
    """The vendor proposes no value in pure A2A, so a bare accept cannot converge.

    After ``MAX_VALUE_LESS_ACCEPTS`` rounds the client states the refusal in words instead of
    sending another acceptance the vendor cannot act on.
    """
    answer = PureConfirmationAnswer(mode=MODE_CONFIRM, timeout_seconds=1.0)
    question = _vendor_confirmation_question()

    assert NO_ADJUSTMENT_TEXT not in await _accept(answer, question)
    assert NO_ADJUSTMENT_TEXT not in await _accept(answer, question)
    assert await _accept(answer, question) == NO_ADJUSTMENT_TEXT


async def test_an_accept_of_a_proposal_that_names_a_rate_stays_an_acceptance() -> None:
    """A proposal that states its revised plan is accept-worthy without repeating the value."""
    answer = PureConfirmationAnswer(mode=MODE_CONFIRM, timeout_seconds=1.0)
    question = dict(_vendor_confirmation_question())
    question["text"] = "The revised target is 2Mbps during the outage. Please accept this revised plan."

    for _ in range(5):
        assert await _accept(answer, question) != NO_ADJUSTMENT_TEXT
