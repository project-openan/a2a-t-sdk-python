"""Deterministic server-side negotiation policy of the RAN energy-saving sample.

The policy is a pure function: :func:`decide` maps the current negotiation state to a
:class:`PolicyDecision`. It never calls an LLM and never sends anything; the gate turns the decision
into SDK-generated protocol content. This keeps protocol correctness (rounds, performatives,
terminal actions) in deterministic code and leaves the ADK agent only the accepted task.

Server-side state machine (design §6.2/§6.3):

* the server is the initiator and is the only side that advances the round;
* a client ``Accept`` hands the agreed Task-T prompt to the ADK executor (``execute``);
* a client ``Reject``/``Abort`` is terminal (``end``);
* a client counter-``Propose`` advances to the next round (``propose``) while the round budget is
  not exhausted; at ``round == maxRounds`` without convergence the server aborts (``abort``) and
  keeps the current round;
* the server never emits ``Accept``: it expresses agreement by publishing a final acceptable
  ``Propose`` that the client can accept.

The kind vocabulary and the protocol-template mapping live in :mod:`protocol.negotiation_kind`;
they are shared with the client. This module owns only the server's decisions.

Sample convention: a client counter proposal may carry ``metadata["sampleProposal"]`` with
``{cellId, window, targetRate}``. The policy evaluates it with :func:`testing.mock_ran_agent.ran_data.evaluate_plan`,
so the demo behaves deterministically. The field is not part of A2A-T; without it the policy advances
through the preset revision sequence.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from a2a_t.core.metadata import NegotiationPerformative
from protocol.negotiation_kind import (
    ABORT_TEMPLATE_URI,
    PROPOSE_TEMPLATE_URI_BY_KIND,
    NegotiationKind,
)
from shared.run_constants import MAX_ROUNDS

#: Policy action of one decision.
PolicyAction = Literal["propose", "abort", "execute", "end"]


@dataclass(frozen=True)
class SampleProposal:
    """One deterministic plan a client counter proposal carries (sample-only convention).

    Attributes:
        cell_id: RAN cell the plan applies to.
        window: energy-saving window (``HH:MM-HH:MM``).
        target_rate: energy-saving target rate as a percentage string.
    """

    cell_id: str
    window: str
    target_rate: str

    @classmethod
    def try_parse(cls, raw: object) -> SampleProposal | None:
        """Parse a ``{cellId, window, targetRate}`` mapping, tolerating snake_case keys."""
        if not isinstance(raw, Mapping):
            return None
        cell_id = raw.get("cellId", raw.get("cell_id"))
        window = raw.get("window")
        target_rate = raw.get("targetRate", raw.get("target_rate"))
        if not isinstance(cell_id, str) or not cell_id.strip():
            return None
        if not isinstance(window, str) or not window.strip():
            return None
        if isinstance(target_rate, bool) or not isinstance(target_rate, (str, int, float)):
            return None
        rendered_rate = str(target_rate).strip()
        if not rendered_rate:
            return None
        return cls(cell_id=cell_id.strip(), window=window.strip(), target_rate=rendered_rate)


@dataclass(frozen=True)
class PlanAssessment:
    """The deployment's verdict on one counter-proposed plan.

    Attributes:
        feasible: whether the plan can be applied.
        reasons: human-readable rejection reasons, empty when feasible.
        revised: the plan the server proposes instead; the requested plan when feasible.
    """

    feasible: bool
    reasons: str
    revised: SampleProposal


class PlanEvaluator(Protocol):
    """Business evaluation of a sample counter proposal, supplied by the EMS integration."""

    def evaluate(self, plan: SampleProposal) -> PlanAssessment:
        """Assess one plan and derive the server's revised proposal."""
        ...

    def preset(self, round_number: int) -> SampleProposal:
        """Return the server's preset plan for a round without a client plan."""
        ...


@dataclass(frozen=True)
class InboundDecision:
    """The client's inbound performative and its optional sample counter proposal.

    Attributes:
        performative: performative of the inbound message.
        sample_proposal: parsed sample-only counter proposal, when carried.
        accepted: whether the accepted Task-T passed the server validation. ``None`` when the
            inbound message is not an accept or the verdict is not relevant yet.
    """

    performative: NegotiationPerformative
    sample_proposal: SampleProposal | None = None
    accepted: bool | None = None


@dataclass(frozen=True)
class NegotiationState:
    """Input of one policy decision.

    Attributes:
        kind: negotiation type family.
        round: current round carried by the inbound message (1-based).
        max_rounds: round budget of the negotiation.
        inbound: inbound performative; ``None`` for the initial Task-T validation failure.
        missing_items: slot names reported by a failed Task-T validation (information kind).
        proposal_text: business text the deployment wants in the first proposal, when it has one.
        options: sample-only choices the client may select (for example served areas).
    """

    kind: NegotiationKind
    round: int
    max_rounds: int = MAX_ROUNDS
    inbound: InboundDecision | None = None
    missing_items: tuple[str, ...] = ()
    proposal_text: str = ""
    options: Mapping[str, object] | None = None


@dataclass(frozen=True)
class ProposalContent:
    """Content of the next server proposal.

    Attributes:
        kind: negotiation type family.
        round: round the proposal is emitted at.
        template_uri: Negotiation-T propose template URI.
        text: natural-language input rendered into the protocol content by the SDK.
        sample_proposal: plan the proposal is based on, when known.
        options: sample-only choices the client may select (for example served areas).
    """

    kind: NegotiationKind
    round: int
    template_uri: str
    text: str
    sample_proposal: SampleProposal | None = None
    options: Mapping[str, object] | None = None


@dataclass(frozen=True)
class AbortContent:
    """Content of the server abort message.

    Attributes:
        round: round the abort is emitted at (kept at the last round).
        template_uri: common abort template URI.
        text: natural-language termination reason.
        reason: short machine-readable reason for logs and tests.
    """

    round: int
    template_uri: str
    text: str
    reason: str


@dataclass(frozen=True)
class PolicyDecision:
    """One deterministic policy decision.

    Attributes:
        action: what the gate must do next.
        content: proposal or abort content, ``None`` for ``execute``/``end``.
        rationale: human-readable reason for logs and the transcript.
    """

    action: PolicyAction
    content: ProposalContent | AbortContent | None
    rationale: str


def decide(
    state: NegotiationState,
    *,
    evaluator: PlanEvaluator | None = None,
) -> PolicyDecision:
    """Return the deterministic server decision for the given negotiation state.

    Args:
        state: current negotiation state.
        evaluator: business evaluation of a counter-proposed plan; supplied by the EMS
            integration. Without one, a counter proposal is answered by asking for a concrete
            plan instead of judging feasibility.

    Returns:
        The next action: ``propose`` on the initial failure, on an acceptable counter and on an
        accept whose agreed Task-T still conflicts, ``abort`` when the round budget is exhausted,
        ``execute`` on a validated accept and ``end`` on reject/abort.
    """
    inbound = state.inbound
    if inbound is None:
        return _initial_decision(state)
    if inbound.performative is NegotiationPerformative.ACCEPT:
        if inbound.accepted is False:
            return _accept_rejected_decision(state)
        return PolicyDecision("execute", None, "The client accepted the proposal.")
    if inbound.performative is NegotiationPerformative.REJECT:
        return PolicyDecision("end", None, "The client rejected the proposal; the negotiation ends.")
    if inbound.performative is NegotiationPerformative.ABORT:
        return PolicyDecision("end", None, "The client aborted the negotiation; the negotiation ends.")
    return _counter_decision(state, evaluator)


def _initial_decision(state: NegotiationState) -> PolicyDecision:
    """Return the first server proposal triggered by a failed Task-T validation."""
    if state.round >= state.max_rounds:
        return _abort_decision(
            state,
            reason="initial-validation",
            text=(
                f"The {state.kind.value} negotiation reached the maximum number of rounds "
                f"({state.max_rounds}) without agreement; the RAN energy saving task cannot start."
            ),
        )
    if state.kind is NegotiationKind.INFORMATION:
        items = ", ".join(state.missing_items) if state.missing_items else "the required task parameters"
        text = state.proposal_text or (
            "Additional information is required before the RAN energy saving task can start. "
            f"Please provide the following missing items: {items}."
        )
    elif state.kind is NegotiationKind.TARGET:
        text = (
            "The target negotiation needs clarification: the time-segment-based guaranteed "
            "throughput target contains overlapping time segments, so the guaranteed rate for the "
            "overlapping period cannot be determined uniquely. Please provide a non-overlapping "
            "time-segment target, or accept a revised target."
        )
    else:
        text = (
            "The feasibility negotiation found that the requested guaranteed throughput target "
            "cannot be satisfied together with the declared background event (power outage). "
            "Please accept an alternative: lower the guaranteed rate during the outage window, or "
            "shorten the required outage duration."
        )
    return PolicyDecision(
        "propose",
        ProposalContent(
            kind=state.kind,
            round=1,
            template_uri=PROPOSE_TEMPLATE_URI_BY_KIND[state.kind],
            text=text,
            options=state.options,
        ),
        f"Task-T validation requires an {state.kind.value} negotiation.",
    )


def _counter_decision(
    state: NegotiationState,
    evaluator: PlanEvaluator | None,
) -> PolicyDecision:
    """Return the server answer to a client counter proposal."""
    # At the last round there is no room for the server's confirming Propose: the server would
    # have to advance past ``maxRounds``. It aborts at the current round instead, even when the
    # counter proposal itself became feasible.
    if state.round >= state.max_rounds:
        return _abort_decision(
            state,
            reason="max-rounds",
            text=(
                f"The {state.kind.value} negotiation reached the maximum number of rounds "
                f"({state.max_rounds}) without convergence; the RAN energy saving task cannot start."
            ),
        )

    next_round = state.round + 1
    sample = state.inbound.sample_proposal if state.inbound is not None else None
    if state.kind is NegotiationKind.INFORMATION:
        items = ", ".join(state.missing_items) if state.missing_items else "the required task parameters"
        text = (
            "The counter proposal does not provide the missing information. Please provide the "
            f"following items before the energy saving task can start: {items}."
        )
        rationale = "The information negotiation still misses required task parameters."
    elif sample is not None and evaluator is not None:
        assessment = evaluator.evaluate(sample)
        if assessment.feasible:
            text = (
                f"The plan proposed in round {state.round} is acceptable: cell {sample.cell_id}, "
                f"window {sample.window}, target rate {sample.target_rate}%. The server publishes it "
                f"as the final agreement in round {next_round}; please accept it."
            )
            rationale = "The client counter proposal is feasible, so the server publishes the final proposal."
        else:
            revised = assessment.revised
            text = (
                f"The plan proposed in round {state.round} is not feasible ({assessment.reasons}). "
                f"Revised proposal for round {next_round}: cell {revised.cell_id}, window "
                f"{revised.window}, target rate {revised.target_rate}%. Please accept this revised "
                "plan."
            )
            rationale = "The client counter proposal is infeasible, so the server proposes a revised plan."
    elif evaluator is not None:
        preset = evaluator.preset(next_round)
        text = (
            f"Revised proposal for round {next_round}: cell {preset.cell_id}, window "
            f"{preset.window}, target rate {preset.target_rate}%. Please accept this revised plan."
        )
        rationale = "No sample counter proposal was carried, so the server advances its preset sequence."
    else:
        text = (
            "The counter proposal cannot be evaluated: no plan evaluator is configured. Provide a "
            "concrete plan (cell, window and target rate) so the server can answer."
        )
        rationale = "No plan evaluator is configured; the server asks for a concrete plan."
    return PolicyDecision(
        "propose",
        ProposalContent(
            kind=state.kind,
            round=next_round,
            template_uri=PROPOSE_TEMPLATE_URI_BY_KIND[state.kind],
            text=text,
            sample_proposal=sample,
        ),
        rationale,
    )


def _accept_rejected_decision(state: NegotiationState) -> PolicyDecision:
    """Return the next proposal when an accept still carries a conflicting target.

    An accept is final only when the agreed Task-T passes validation. A confirmable conflict in the
    accepted target is another round of the same negotiation, not an invalid message: the client
    can still concede (for example 5Mbps -> 2Mbps) or shorten the outage. Only the round budget
    ends the negotiation. The vendor EMS behaves the same way: it keeps asking until the client
    answers with a feasible target.
    """
    if state.round >= state.max_rounds:
        return _abort_decision(
            state,
            reason="accepted-target-still-conflicts",
            text=(
                f"The accepted target still conflicts and the {state.kind.value} negotiation reached "
                f"the maximum number of rounds ({state.max_rounds}); the RAN energy saving task "
                "cannot start."
            ),
        )
    next_round = state.round + 1
    if state.kind is NegotiationKind.FEASIBILITY:
        text = (
            "The accepted target is still infeasible: the declared power outage is longer than "
            "four hours and the guaranteed rate inside the outage is still above 2Mbps. Lower the "
            "guaranteed rate during the outage to 2Mbps, or shorten the outage window "
            f"(round {next_round} of {state.max_rounds})."
        )
        rationale = "The accepted Task-T still conflicts with the declared outage."
    elif state.kind is NegotiationKind.TARGET:
        text = (
            "The accepted target still contains overlapping time windows, so the guaranteed rate "
            "for the overlap cannot be determined uniquely. Provide a non-overlapping target "
            f"(round {next_round} of {state.max_rounds})."
        )
        rationale = "The accepted Task-T still contains overlapping time windows."
    else:
        text = (
            "The accepted target does not satisfy the task requirements yet. Revise it and accept "
            f"again (round {next_round} of {state.max_rounds})."
        )
        rationale = "The accepted Task-T still conflicts with the task requirements."
    return PolicyDecision(
        "propose",
        ProposalContent(
            kind=state.kind,
            round=next_round,
            template_uri=PROPOSE_TEMPLATE_URI_BY_KIND[state.kind],
            text=text,
        ),
        rationale,
    )


def _abort_decision(state: NegotiationState, *, reason: str, text: str) -> PolicyDecision:
    """Return the abort decision at the current round (never advancing past ``maxRounds``)."""
    return PolicyDecision(
        "abort",
        AbortContent(
            round=state.round,
            template_uri=ABORT_TEMPLATE_URI,
            text=text,
            reason=reason,
        ),
        f"The negotiation cannot converge within {state.max_rounds} rounds.",
    )


__all__ = [
    "AbortContent",
    "InboundDecision",
    "NegotiationState",
    "PlanAssessment",
    "PlanEvaluator",
    "PolicyAction",
    "PolicyDecision",
    "ProposalContent",
    "SampleProposal",
    "decide",
]
