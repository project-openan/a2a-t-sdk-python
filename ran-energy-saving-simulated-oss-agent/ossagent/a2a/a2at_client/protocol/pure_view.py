"""Proposal view of one relayed pure A2A question.

The pure hop has no Negotiation-T metadata, so its proposal view is derived from the question
text and the sample-local ``pure`` tags. The runtime, the confirmation card and the deterministic
answer all read the same view, which keeps the run's negotiation panel and the tester's round
assertion honest.

The module is part of the decision layer: it depends on the decision vocabulary and on plain
dictionaries, never on the runtime that carries the event.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from a2a_t.core.metadata import NegotiationContext, NegotiationPerformative

from data_model.models import NegotiationProposeView

from ossagent.negotiation.domain.grounding import server_target_rates
from ossagent.negotiation.domain.manual_answer import reports_target_conflict, requires_operator_decision

_LOGGER = logging.getLogger("ran_energy_saving.pure_view")

#: Negotiation kinds the A2A-T side already uses; a forwarding peer may tag one on the pure hop.
_NEGOTIATION_KINDS: frozenset[str] = frozenset({"information", "target", "feasibility"})

#: ``pure.phase`` values that describe the relay hop rather than the negotiation itself.
_RELAY_PHASES: frozenset[str] = frozenset({"question", "answer"})

#: ``pure.phase`` values that ask for one information item. ``region`` is the peer's served-area
#: question: it asks the client to name the region, which is an information request.
_QUESTION_PHASES: frozenset[str] = frozenset({"region"})


def pure_metadata(event: Mapping[str, object]) -> dict[str, object]:
    """Return the sample-local ``pure`` metadata of one normalized event."""
    metadata = event.get("metadata")
    if not isinstance(metadata, Mapping):
        return {}
    raw = metadata.get("pure")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _positive_int(value: object, default: int) -> int:
    """Return one positive int metadata value, or the default."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def pure_negotiation_kind(pure: Mapping[str, object]) -> str:
    """Return the negotiation kind of one sample-local ``pure`` metadata blob.

    ``negotiationKind`` is the explicit tag a forwarding peer forwards from its downstream hop. A
    direct peer tags its own questions with ``phase``. A relay only carries
    ``phase="question"``/``"answer"``, which describes the hop rather than the negotiation, so it
    falls back to the generic ``information`` kind. A question with no tag at all is likewise a
    request for information, and so is a served-area question, which asks for one item's value.
    """
    for key in ("negotiationKind", "phase"):
        raw = pure.get(key)
        if not isinstance(raw, str):
            continue
        value = raw.strip().lower()
        if value in _NEGOTIATION_KINDS:
            return value
        if value in _RELAY_PHASES or value in _QUESTION_PHASES:
            return "information"
        if value:
            # Unknown is not a business value: record it as unknown instead of guessing a kind.
            _LOGGER.warning("unknown pure negotiation kind %r; recording it as unknown", raw)
            return "unknown"
    return "information"


def _is_tagged_question(pure: Mapping[str, object]) -> bool:
    """Return whether the server tagged this question with its own phase."""
    raw = pure.get("phase")
    return isinstance(raw, str) and raw.strip().lower() in _QUESTION_PHASES


def pure_proposal_view(
    event: Mapping[str, object],
    *,
    default_max_rounds: int = 3,
    fallback_round: int | None = None,
) -> tuple[NegotiationProposeView, NegotiationContext]:
    """Build the proposal view of one relayed pure A2A question.

    Args:
        event: One normalized downstream question.
        default_max_rounds: Round budget used when the event carries none.
        fallback_round: Round number for a peer that does not number its rounds. Callers pass the
            count of questions already answered in this run.
    """
    pure = pure_metadata(event)
    text = str(event.get("text") or "").strip() or (
        "The downstream requested additional information."
    )
    context_id = str(event.get("context_id") or event.get("task_id") or "pure-question")
    round_number = _positive_int(pure.get("round"), fallback_round if fallback_round is not None else 1)
    max_rounds = _positive_int(pure.get("maxRounds"), default_max_rounds)
    kind = pure_negotiation_kind(pure)
    # A question the server tagged is already classified; the wording heuristics below exist only
    # for the untagged prose of a vendor front end. The served-area question says "please confirm",
    # which would otherwise turn this information request into a feasibility objection.
    tagged_question = _is_tagged_question(pure)
    if kind == "information" and not tagged_question and reports_target_conflict(text):
        # The vendor reports that the target it received is not one plan ("Overlapping time
        # periods ... prevent determining a unique target"). The client has to correct the
        # target, not supply a missing value: labelling it information made the guard drop the
        # corrected target as "a counter is not an answer to an information question"
        # (yellow-zone run 0dad00a4).
        kind = "target"
    elif kind == "information" and not tagged_question and requires_operator_decision(text):
        # The vendor's plain-A2A front end does not tag its questions. "Not feasible, please
        # confirm" is a feasibility objection, not a missing-value request: labelling it
        # information would send the decision agent down the wrong rule set.
        kind = "feasibility"
    propose = NegotiationProposeView(
        negotiation_id=context_id,
        kind=kind,
        round=round_number,
        max_rounds=max_rounds,
        content=text,
        template_uri=None,
        context_id=context_id,
    )
    if kind == "feasibility" and not server_target_rates(propose):
        # A plan-less feasibility objection names nothing to agree to. Mark it so the decision
        # prompt asks for a concrete concession instead of following the "accept the server's
        # alternative" rule. A target conflict is corrected, not conceded, so it must not carry
        # the concession fact.
        propose = propose.model_copy(
            update={"parameters": {"pureConfirmation": True}}
        )
    session = NegotiationContext(
        id=context_id,
        round=round_number,
        max_rounds=max_rounds,
        performative=NegotiationPerformative.PROPOSE,
    )
    return propose, session


__all__ = ["pure_metadata", "pure_negotiation_kind", "pure_proposal_view"]
