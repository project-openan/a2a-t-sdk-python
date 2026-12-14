"""Proposal view of one relayed pure A2A question.

The pure hop has no Negotiation-T metadata, so its proposal view is derived from the question
text and the sample-local ``pure`` tags. The runtime, the confirmation card and the deterministic
answer all read the same view, which keeps the run's negotiation panel and the tester's round
assertion honest.

The module is part of the decision layer: it depends on the decision vocabulary and on plain
dictionaries, never on the runtime that carries the event.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from a2a_t.core.metadata import NegotiationContext, NegotiationPerformative

from data_model.models import NegotiationProposeView

from ossagent.negotiation.domain.grounding import server_target_rates
from ossagent.negotiation.domain.manual_answer import is_concession_question

#: Standard A2A has no negotiation type. This placeholder says "no protocol type here"; it is
#: never a value the client sends or shows as a negotiation kind.
KIND_UNTAGGED: Final[str] = "untagged"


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
    propose = NegotiationProposeView(
        negotiation_id=context_id,
        kind=KIND_UNTAGGED,
        round=round_number,
        max_rounds=max_rounds,
        content=text,
        template_uri=None,
        context_id=context_id,
    )
    parameters: dict[str, object] = {}
    forwarded_kind = pure.get("negotiationKind")
    if isinstance(forwarded_kind, str) and forwarded_kind.strip():
        parameters["forwardedKind"] = forwarded_kind.strip()
    forwarded_phase = pure.get("phase")
    if isinstance(forwarded_phase, str) and forwarded_phase.strip():
        parameters["forwardedPhase"] = forwarded_phase.strip()
    if is_concession_question(text) and not server_target_rates(propose):
        # The client's own semantic read of the prose, not a protocol type: a plan-less objection
        # names nothing to agree to, so the decision prompt asks for a concrete concession instead
        # of following the "accept the server's alternative" rule.
        parameters["pureConcession"] = True
    if parameters:
        propose = propose.model_copy(update={"parameters": parameters})
    session = NegotiationContext(
        id=context_id,
        round=round_number,
        max_rounds=max_rounds,
        performative=NegotiationPerformative.PROPOSE,
    )
    return propose, session


__all__ = ["KIND_UNTAGGED", "pure_metadata", "pure_proposal_view"]
