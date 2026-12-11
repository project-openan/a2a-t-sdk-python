"""Decision-quality observations of one tester run."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from ossagent.run import RunState

from console.tester.corpus.client_quality import ClientQualityObservation, is_pure_protocol

_DECISION_TRACE_KINDS: Final[frozenset[str]] = frozenset(
    {"accept", "reject", "abort", "counter"}
)
#: Outbound performative that proves a decision was actually dispatched.
_PERFORMATIVE_BY_ACTION: Final[dict[str, str]] = {
    "accept": "ACCEPT",
    "reject": "REJECT",
    "abort": "ABORT",
    "counter": "PROPOSE",
}


def _round_number(value: object) -> int | None:
    """Return a positive 1-based round number, or ``None`` when the value is not one."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


def _client_quality_observations(run: RunState) -> list[ClientQualityObservation]:
    """Reduce one run's negotiation evidence to the decisions the quality checks read.

    The real client flow records a decision as a trace whose ``kind`` is the action and a
    ``message_sent`` trace when it dispatches it. A test harness may only fill
    ``RunResult.decisions``; the fallback pairs those with the recorded proposals, so the appendix
    sees the same decision either way.
    """
    traces = [trace for trace in (run.traces or []) if isinstance(trace, Mapping)]
    proposals = list(run.proposals or [])
    proposals_by_round = {proposal.round: proposal for proposal in proposals}
    pure = is_pure_protocol(str(getattr(run, "protocol", "") or ""))
    sent: list[dict[str, object]] = []
    records: list[dict[str, object]] = []
    for index, trace in enumerate(traces):
        kind = trace.get("kind")
        if kind == "message_sent":
            detail = trace.get("detail")
            detail_map = detail if isinstance(detail, Mapping) else {}
            performative = str(detail_map.get("performative") or "").upper()
            # A2A-T keeps the full Negotiation-T text in the metadata copy and only a short label
            # in the text part; a pure-A2A reply is the sent message itself (performative MESSAGE).
            if performative == "MESSAGE":
                text = str(detail_map.get("summary") or "")
            else:
                text = str(detail_map.get("negotiationT") or "")
            sent.append(
                {
                    "round": _round_number(trace.get("round")),
                    "performative": performative,
                    "text": text,
                }
            )
            continue
        if not isinstance(kind, str) or kind not in _DECISION_TRACE_KINDS:
            continue
        detail = trace.get("detail")
        detail_map = detail if isinstance(detail, Mapping) else {}
        records.append(
            {
                "round": _round_number(trace.get("round"))
                or _round_number(detail_map.get("round"))
                or index + 1,
                "action": str(detail_map.get("action") or kind).strip().lower(),
            }
        )
    if not records:
        result = run.result
        decisions = list(result.decisions) if result is not None else []
        for index, decision in enumerate(decisions):
            proposal = proposals[index] if index < len(proposals) else None
            records.append(
                {
                    "round": proposal.round if proposal is not None else index + 1,
                    "action": str(decision.action).strip().lower(),
                }
            )
    observations: list[ClientQualityObservation] = []
    for index, record in enumerate(records):
        raw_round = record["round"]
        round_number = raw_round if isinstance(raw_round, int) else None
        proposal = proposals_by_round.get(round_number) if round_number is not None else None
        if proposal is None and index < len(proposals):
            proposal = proposals[index]
        action = str(record["action"])
        wanted = _PERFORMATIVE_BY_ACTION.get(action)
        same_round = [
            entry
            for entry in sent
            if round_number is None or entry["round"] is None or entry["round"] == round_number
        ]
        if pure:
            # The pure hop sends a message, not an accept/reject performative: any message of the
            # round is the dispatched answer (a counter included), so it is the structure proof.
            matching = same_round[0] if same_round else None
        else:
            matching = next(
                (entry for entry in same_round if entry["performative"] == wanted),
                None,
            )
        answer = next(
            (str(entry["text"]) for entry in same_round if entry["text"]), ""
        )
        observations.append(
            ClientQualityObservation(
                round=round_number if isinstance(round_number, int) else index + 1,
                proposal=proposal.content if proposal is not None else "",
                decision=action,
                # A decision that never dispatched its performative is structurally wrong.
                structure_ok=matching is not None,
                answer=answer,
            )
        )
    return observations


__all__ = [
    "_client_quality_observations",
]
