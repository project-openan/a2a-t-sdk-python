"""Client decision-quality appendix of the tester.

The appendix reads the case's expected negotiation reply (the block of its own protocol) and the
evidence the run collected, and reports the checks that are deterministic:

* action — the expected reply names accept/reject; the decision must match it;
* structure — an accepted decision must have dispatched the matching performative;
* review — a pre-send interception (invalid input / ungrounded decision) failed before a decision.

Value equivalence and decision-basis coverage need semantics. The sample has no independent judge
model, so those checks stay ``unjudged`` and the row asks for human review; the appendix never
invents a pass or a failure, and it never changes the protocol result.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from data_model.run_constants import (
    FINAL_STATE_DECISION_UNGROUNDED,
    FINAL_STATE_INPUT_INVALID,
    PROTOCOL_A2A_NAME,
    PROTOCOL_PURE,
)
from console.tester.corpus.expectations import compare_negotiation_message
from console.tester.messages import TesterMessages

#: Per-check / per-row / per-result verdict labels.
CHECK_PASS: Final[str] = "pass"
CHECK_FAIL: Final[str] = "fail"
CHECK_UNJUDGED: Final[str] = "unjudged"
#: How a row was decided. The appendix is deterministic-only, so every row is ``unjudged`` at the
#: semantic level.
METHOD_UNJUDGED: Final[str] = "unjudged"

#: A pre-send interception ends the run before any negotiation decision exists.
_PRE_SEND_GATE_STATES: Final[frozenset[str]] = frozenset(
    {FINAL_STATE_INPUT_INVALID, FINAL_STATE_DECISION_UNGROUNDED}
)

#: The recorded reply wording that marks a refusal. Anything else is read as an acceptance.
_REJECT_MARKERS: Final[tuple[str, ...]] = ("reject", "not accept", "decline", "refuse")

#: Protocols whose hop has no accept/reject performative: every decision is plain text.
_PURE_PROTOCOLS: Final[frozenset[str]] = frozenset({PROTOCOL_A2A_NAME, PROTOCOL_PURE})


def is_pure_protocol(protocol: str) -> bool:
    """Return whether the hop sends free text instead of an accept/reject performative."""
    return protocol in _PURE_PROTOCOLS


@dataclass(frozen=True)
class ClientQualityObservation:
    """One observed client decision, reduced to what the deterministic checks need.

    Attributes:
        round: 1-based negotiation round of the decision.
        proposal: the server proposal the client decided on.
        decision: decision action (``accept`` / ``reject`` / ``abort`` / ``counter``).
        structure_ok: whether the run dispatched the matching performative; ``None`` when the
            evidence does not say.
        answer: the outbound text this decision sent, empty when the evidence does not carry it.
    """

    round: int = 1
    proposal: str = ""
    decision: str = ""
    structure_ok: bool | None = None
    answer: str = ""


@dataclass
class QualityRound:
    """One (case, protocol, round) row of the quality appendix.

    Attributes:
        round: 1-based negotiation round.
        proposal: server proposal the client decided on.
        expected: expected reply recorded for the case's protocol.
        decision: observed decision action.
        action: action check verdict.
        value: semantic value-equivalence verdict (always ``unjudged`` here).
        structure: dispatched-performative verdict.
        review: pre-send gate verdict.
        coverage: decision-basis coverage verdict (always ``unjudged`` here).
        quality: aggregate verdict of the row.
        method: always ``unjudged``; the semantic checks have no model.
        reason: explanation shown in the report.
    """

    round: int
    proposal: str = ""
    expected: str = ""
    decision: str = ""
    action: str = CHECK_UNJUDGED
    value: str = CHECK_UNJUDGED
    structure: str = CHECK_UNJUDGED
    review: str = CHECK_PASS
    coverage: str = CHECK_UNJUDGED
    quality: str = CHECK_UNJUDGED
    method: str = METHOD_UNJUDGED
    reason: str = ""

    def checks(self) -> tuple[str, ...]:
        """Return every status that decides the row's aggregate verdict."""
        return (self.action, self.value, self.structure, self.review, self.coverage)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-friendly representation the report sheet reads."""
        return {
            "round": self.round,
            "proposal": self.proposal,
            "expected": self.expected,
            "decision": self.decision,
            "action": self.action,
            "value": self.value,
            "structure": self.structure,
            "review": self.review,
            "coverage": self.coverage,
            "quality": self.quality,
            "method": self.method,
            "reason": self.reason,
        }


@dataclass
class ClientQualityResult:
    """Aggregated quality result of one negotiation item.

    Attributes:
        quality: ``pass`` / ``fail`` / ``unjudged``.
        method: always ``unjudged``; the semantic checks have no model.
        needs_human_review: whether at least one row still needs a human to decide its semantics.
        rounds: one row per observed or expected round.
    """

    quality: str
    method: str
    needs_human_review: bool
    rounds: list[QualityRound] = field(default_factory=list)
    #: Checker queries recorded as decision evidence (D19); they never affect ``quality``.
    checker_calls: list[dict[str, object] | str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-friendly representation the report and the item snapshot read."""
        return {
            "quality": self.quality,
            "method": self.method,
            "needsHumanReview": self.needs_human_review,
            "checkerCalls": self.checker_calls,
            "rounds": [row.to_dict() for row in self.rounds],
        }


def _expected_rounds(case: Mapping[str, Any], protocol: str) -> list[str]:
    """Return the recorded replies of one case's negotiation on ``protocol``.

    A2A-T and A2A keep separate expectation blocks (``a2a-t`` and ``a2a``). Judging a pure item
    against the other protocol's block would compare the agent with another protocol's expected
    dialogue.
    """
    expect = case.get("expect")
    if not isinstance(expect, Mapping):
        return []
    protocols = expect.get("protocols")
    if not isinstance(protocols, Mapping):
        return []
    protocol_block = protocols.get(protocol)
    if not isinstance(protocol_block, Mapping):
        return []
    negotiation = protocol_block.get("negotiation")
    if not isinstance(negotiation, Mapping):
        return []
    rounds = negotiation.get("rounds")
    if not isinstance(rounds, Sequence) or isinstance(rounds, str | bytes):
        return []
    return [str(round_text) for round_text in rounds]


def _expected_action(expected: str) -> str:
    """Return the action the recorded reply names: ``accept`` unless it refuses."""
    lowered = expected.lower()
    return "reject" if any(marker in lowered for marker in _REJECT_MARKERS) else "accept"


def _aggregate(statuses: Sequence[str]) -> str:
    """Aggregate check verdicts: any fail fails, any unjudged leaves the row unjudged."""
    if any(status == CHECK_FAIL for status in statuses):
        return CHECK_FAIL
    if any(status == CHECK_UNJUDGED for status in statuses):
        return CHECK_UNJUDGED
    return CHECK_PASS


def _row_for_round(
    round_number: int,
    expected: str,
    observation: ClientQualityObservation | None,
    *,
    gate_failed: bool,
    gate_reason: str,
    protocol: str,
    messages: TesterMessages,
) -> QualityRound:
    """Build one row from an expected reply and, when present, the observed decision."""
    row = QualityRound(
        round=round_number,
        proposal=observation.proposal if observation is not None else "",
        expected=expected,
        decision=observation.decision if observation is not None else "",
    )
    if gate_failed:
        # The request never reached a negotiation decision, so nothing about the reply can be
        # judged; the gate reason is the whole story of this row.
        row.review = CHECK_FAIL
        row.reason = gate_reason or messages.get("client_quality_gate_blocked")
        row.quality = CHECK_FAIL
        return row
    if observation is not None and observation.structure_ok is not None:
        row.structure = CHECK_PASS if observation.structure_ok else CHECK_FAIL
    if expected and observation is not None:
        observed = observation.decision.strip().lower()
        if is_pure_protocol(protocol) and observed == "counter":
            # The pure hop has no accept/reject performative: a counter is how the client answers
            # a prose question, not a mismatch with the recorded reply (yellow-zone report G).
            observed = "accept"
        row.action = CHECK_PASS if observed == _expected_action(expected) else CHECK_FAIL
        if observation.answer:
            matched, _reason = compare_negotiation_message(
                expected, observation.answer, messages=messages
            )
            row.value = CHECK_PASS if matched else CHECK_FAIL
    return row


def judge_client_quality(
    *,
    case: Mapping[str, Any],
    observations: Sequence[ClientQualityObservation],
    final_state: str | None = None,
    gate_reason: str = "",
    checker_queries: Sequence[object] = (),
    protocol: str = "a2a-t",
    messages: TesterMessages | None = None,
) -> ClientQualityResult:
    """Check the client's negotiation decisions of one case.

    Args:
        case: the case document (the recorded replies live in ``expect.protocols.a2a-t``
            for A2A-T and ``expect.protocols.a2a`` for pure A2A).
        protocol: catalog protocol of the item; selects the recorded reply column.
        observations: observed decisions, one per recorded decision.
        final_state: terminal state of the run; a pre-send interception fails every round.
        gate_reason: operator-facing reason of the pre-send interception.
        checker_queries: reserved for the future checker evidence. It is record-only (D19): no
            checker exists yet, and an empty list must be accepted.

    Returns:
        The aggregated quality result. Semantic checks stay ``unjudged``; this function never
        raises and never changes the protocol result.
    """
    resolved = messages if messages is not None else TesterMessages()
    recorded_queries: list[dict[str, object] | str] = [
        dict(query) if isinstance(query, Mapping) else str(query) for query in checker_queries
    ]
    expected_rounds = _expected_rounds(case, protocol)
    by_round: dict[int, ClientQualityObservation] = {}
    for observation in observations:
        by_round.setdefault(observation.round, observation)
    round_numbers = sorted(set(range(1, len(expected_rounds) + 1)) | set(by_round))
    gate_failed = final_state in _PRE_SEND_GATE_STATES

    rows: list[QualityRound] = []
    for round_number in round_numbers:
        expected = (
            expected_rounds[round_number - 1] if round_number <= len(expected_rounds) else ""
        )
        observation = by_round.get(round_number)
        row = _row_for_round(
            round_number,
            expected,
            observation,
            gate_failed=gate_failed,
            gate_reason=gate_reason,
            protocol=protocol,
            messages=resolved,
        )
        row.quality = _aggregate(row.checks())
        rows.append(row)

    if any(row.quality == CHECK_FAIL for row in rows):
        quality = CHECK_FAIL
    elif any(row.quality == CHECK_UNJUDGED for row in rows):
        quality = CHECK_UNJUDGED
    else:
        quality = CHECK_PASS
    needs_human_review = any(row.quality == CHECK_UNJUDGED for row in rows)
    return ClientQualityResult(
        quality=quality,
        method=METHOD_UNJUDGED,
        needs_human_review=needs_human_review,
        rounds=rows,
        checker_calls=recorded_queries,
    )
