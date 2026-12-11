"""Unit tests of the client decision-quality appendix.

The appendix is deterministic: it reads the case's expected negotiation reply (the block of its
own protocol) and the run evidence, and checks the action, the dispatched performative and the
pre-send gate.
Value equivalence and decision-basis coverage need semantics; the sample has no independent judge,
so those checks stay ``unjudged`` and the row asks for human review instead of inventing a verdict.
"""

from __future__ import annotations

from typing import Any

from data_model.run_constants import FINAL_STATE_INPUT_INVALID, LANGUAGE_EN
from console.tester.corpus.client_quality import ClientQualityObservation, judge_client_quality
from console.tester.messages import TesterMessages

#: A recorded reply in the heading form the corpus uses for feasibility negotiation.
_ACCEPT_REPLY = (
    "## Feasibility Negotiation Result\n\n"
    "Accept\n\n"
    "## Feasibility Negotiation Result in Detail\n\n"
    "Reduce throughput target from 10Mbps to 2Mbps for the power outage period."
)

#: A pure-A2A reply that refuses.
_REJECT_REPLY = "We reject the proposed rate."


def _case(
    rounds: list[str],
    *,
    expected: bool = True,
    pure_rounds: list[str] | None = None,
) -> dict[str, Any]:
    protocols: dict[str, Any] = {
        "a2a-t": {
            "negotiation": {
                "expected": expected,
                "rounds": list(rounds),
            }
        }
    }
    if pure_rounds is not None:
        protocols["a2a"] = {
            "negotiation": {
                "expected": expected,
                "rounds": list(pure_rounds),
            }
        }
    return {"id": 30, "expect": {"protocols": protocols}}


def _observation(
    *,
    round_number: int = 1,
    proposal: str = "Reduce the throughput target to 2Mbps during the power outage.",
    decision: str = "accept",
    structure_ok: bool | None = True,
    answer: str = "",
) -> ClientQualityObservation:
    return ClientQualityObservation(
        round=round_number,
        proposal=proposal,
        decision=decision,
        structure_ok=structure_ok,
        answer=answer,
    )


def test_a_pure_counter_with_the_expected_value_is_a_pass() -> None:
    """A pure-A2A answer is a counter; the panel must not fail every round (report G)."""
    result = judge_client_quality(
        case=_case([], pure_rounds=["The region is A2ATestRegion."]),
        observations=[
            _observation(
                decision="counter",
                answer="The region is A2ATestRegion.",
            )
        ],
        protocol="a2a",
    )

    row = result.rounds[0]
    assert row.action == "pass"
    assert row.value == "pass"
    # Coverage still needs a semantic judge; the row asks for review instead of failing.
    assert row.quality == "unjudged"
    assert result.needs_human_review is True


def test_a_pure_counter_with_another_value_fails_the_value_check() -> None:
    result = judge_client_quality(
        case=_case([], pure_rounds=["The region is A2ATestRegion."]),
        observations=[
            _observation(
                decision="counter",
                answer="The region is RegionB.",
            )
        ],
        protocol="a2a",
    )

    row = result.rounds[0]
    assert row.action == "pass"
    assert row.value == "fail"
    assert row.quality == "fail"


def test_an_a2at_counter_still_mismatches_an_accept_expectation() -> None:
    """A2A-T has real performatives; only the pure hop has no accept/reject performative."""
    result = judge_client_quality(
        case=_case([_ACCEPT_REPLY]),
        observations=[_observation(decision="counter")],
    )

    assert result.rounds[0].action == "fail"


def test_a_pure_item_is_judged_against_its_own_protocol_block() -> None:
    """A2A's expected reply is in its own block; reading the A2A-T block would judge another protocol."""
    case = _case([_ACCEPT_REPLY], pure_rounds=[_REJECT_REPLY])

    result = judge_client_quality(
        case=case,
        observations=[_observation(decision="reject")],
        protocol="a2a",
    )

    assert result.rounds[0].action == "pass"


def test_an_accept_that_matches_the_expected_reply_keeps_the_deterministic_checks_green() -> None:
    result = judge_client_quality(
        case=_case([_ACCEPT_REPLY]),
        observations=[_observation()],
    )

    row = result.rounds[0]
    assert row.action == "pass"
    assert row.structure == "pass"
    assert row.review == "pass"
    assert row.value == "unjudged"
    assert row.coverage == "unjudged"
    assert row.quality == "unjudged"
    assert row.method == "unjudged"
    assert result.needs_human_review is True


def test_a_reject_where_the_expectation_is_accept_fails_the_action_check() -> None:
    result = judge_client_quality(
        case=_case([_ACCEPT_REPLY]),
        observations=[_observation(decision="reject")],
    )

    assert result.quality == "fail"
    assert result.rounds[0].action == "fail"
    assert result.rounds[0].quality == "fail"


def test_a_presend_interception_fails_every_round_with_the_gate_reason() -> None:
    case = _case([_ACCEPT_REPLY, _ACCEPT_REPLY])
    gate_reason = "Task-T 校验未通过：缺少停机窗口。"

    result = judge_client_quality(
        case=case,
        observations=[],
        final_state=FINAL_STATE_INPUT_INVALID,
        gate_reason=gate_reason,
    )

    assert result.quality == "fail"
    assert result.needs_human_review is False
    assert len(result.rounds) == 2
    for row in result.rounds:
        assert row.review == "fail"
        assert row.quality == "fail"
        assert gate_reason in row.reason


def test_the_gate_reason_follows_the_message_language() -> None:
    result = judge_client_quality(
        case=_case([_ACCEPT_REPLY]),
        observations=[],
        final_state=FINAL_STATE_INPUT_INVALID,
        messages=TesterMessages(LANGUAGE_EN),
    )

    assert result.rounds[0].reason == (
        "the request was intercepted before sending, so no negotiation decision "
        "was produced."
    )


def test_a_proposal_without_an_expected_text_is_unjudged() -> None:
    result = judge_client_quality(
        case=_case([]),
        observations=[_observation()],
    )

    assert result.quality == "unjudged"
    row = result.rounds[0]
    assert row.quality == "unjudged"
    assert row.method == "unjudged"
    assert result.needs_human_review is True


def test_an_accept_without_a_valid_structure_fails_the_structure_check() -> None:
    result = judge_client_quality(
        case=_case([_ACCEPT_REPLY]),
        observations=[_observation(structure_ok=False)],
    )

    assert result.quality == "fail"
    assert result.rounds[0].structure == "fail"


def test_the_result_serializes_to_the_columns_the_report_needs() -> None:
    result = judge_client_quality(
        case=_case([_ACCEPT_REPLY]),
        observations=[_observation()],
    )

    data = result.to_dict()

    assert data["quality"] == "unjudged"
    assert data["method"] == "unjudged"
    assert data["needsHumanReview"] is True
    row = data["rounds"][0]
    for key in (
        "round",
        "proposal",
        "expected",
        "decision",
        "action",
        "value",
        "structure",
        "review",
        "coverage",
        "quality",
        "method",
        "reason",
    ):
        assert key in row
