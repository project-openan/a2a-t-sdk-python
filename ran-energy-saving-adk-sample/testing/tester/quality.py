"""Decision-quality observations of one tester run."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from ossagent.runtime.service import RunState

from testing.corpus.client_quality import ClientQualityObservation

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
    sent: list[dict[str, object]] = []
    records: list[dict[str, object]] = []
    for index, trace in enumerate(traces):
        kind = trace.get("kind")
        if kind == "message_sent":
            detail = trace.get("detail")
            detail_map = detail if isinstance(detail, Mapping) else {}
            sent.append(
                {
                    "round": _round_number(trace.get("round")),
                    "performative": str(detail_map.get("performative") or "").upper(),
                    "summary": str(detail_map.get("summary") or ""),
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
        matching = next(
            (
                entry
                for entry in sent
                if wanted is not None
                and entry["performative"] == wanted
                and (
                    round_number is None
                    or entry["round"] is None
                    or entry["round"] == round_number
                )
            ),
            None,
        )
        observations.append(
            ClientQualityObservation(
                round=round_number if isinstance(round_number, int) else index + 1,
                proposal=proposal.content if proposal is not None else "",
                decision=action,
                # A decision that never dispatched its performative is structurally wrong.
                structure_ok=matching is not None,
            )
        )
    return observations


__all__ = [
    "_client_quality_observations",
]
