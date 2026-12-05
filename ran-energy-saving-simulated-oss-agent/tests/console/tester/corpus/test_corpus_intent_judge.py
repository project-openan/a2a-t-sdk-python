"""Unit tests of the final-intent comparison.

The tester's final-intent dimension compares the corpus intent with the downstream's own reading.
Most differences are notation (``10 Mbps`` vs ``10Mbps``, ``4G`` vs ``LTE``); the deterministic
comparison decides those. A genuine residual is recorded for human review: the sample has no
independent judge model, so a residual is never reported as a pass or a mismatch.
"""

from __future__ import annotations

from console.tester.corpus.compare import INTENT_ROW_CHANGED, INTENT_ROW_SAME
from console.tester.corpus.intent_judge import (
    KIND_EXACT,
    KIND_NORMALIZED,
    KIND_RESIDUAL,
    METHOD_STRUCTURED,
    METHOD_UNJUDGED,
    STATUS_NO_BASIS,
    STATUS_PASS,
    STATUS_UNJUDGED,
    evaluate_intent,
    expected_intent_digest,
    judge_intent,
)
from console.tester.messages import TesterMessages
from data_model.run_constants import LANGUAGE_EN

#: Residual paths of :func:`_residual_observed` against :func:`_intent`.
_REGION_PATH = "intent.Energy saving region"
_RATE_PATH = "intent.Guaranteed throughput target by zone[0].Guaranteed throughput target"


def _intent(**overrides: object) -> dict[str, object]:
    """Return a small intent document that carries scalar leaves and one nested zone target."""
    intent: dict[str, object] = {
        "Operation type": "Create",
        "Energy saving cell RAT": "LTE",
        "Energy saving region": "RegionA",
        "Energy saving time": "08:00-18:00",
        "Guaranteed throughput target by zone": [
            {"Guaranteed throughput target": "10Mbps", "Effective time period": "08:00-18:00"}
        ],
        "Scenario-based energy saving": [],
    }
    intent.update(overrides)
    return intent


def _normalized_observed() -> dict[str, object]:
    """Same business intent as :func:`_intent`, written in another notation."""
    return _intent(
        **{
            "Energy saving cell RAT": "4G",
            "Energy saving region": " regiona ",
            "Guaranteed throughput target by zone": [
                {"Guaranteed throughput target": "10 Mbps", "Effective time period": "08:00-18:00"}
            ],
        }
    )


def _residual_observed() -> dict[str, object]:
    """Two genuine business differences: another region and another rate."""
    return _intent(
        **{
            "Energy saving region": "RegionB",
            "Guaranteed throughput target by zone": [
                {"Guaranteed throughput target": "5Mbps", "Effective time period": "08:00-18:00"}
            ],
        }
    )


def test_evaluate_intent_is_exact_when_every_leaf_matches_verbatim() -> None:
    expected = _intent()

    evaluation = evaluate_intent(expected, dict(expected))

    assert evaluation.kind == KIND_EXACT
    assert not evaluation.residual
    assert all(row.status == INTENT_ROW_SAME for row in evaluation.rows)


def test_evaluate_intent_is_normalized_when_only_notation_differs() -> None:
    evaluation = evaluate_intent(_intent(), _normalized_observed())

    assert evaluation.kind == KIND_NORMALIZED
    assert not evaluation.residual
    # The verbatim reading changed, the normalized reading agrees: that is what "normalized" means.
    assert any(row.status == INTENT_ROW_CHANGED and row.verdict == INTENT_ROW_SAME for row in evaluation.rows)


def test_evaluate_intent_returns_exactly_the_residual_rows() -> None:
    evaluation = evaluate_intent(_intent(), _residual_observed())

    assert evaluation.kind == KIND_RESIDUAL
    assert {row.path for row in evaluation.residual} == {_REGION_PATH, _RATE_PATH}
    assert all(row.verdict != INTENT_ROW_SAME for row in evaluation.residual)


def test_exact_and_normalized_intents_pass_with_the_structured_method() -> None:
    exact = judge_intent(_intent(), _intent())
    normalized = judge_intent(_intent(), _normalized_observed())

    assert exact.status == STATUS_PASS
    assert exact.method == METHOD_STRUCTURED
    assert normalized.status == STATUS_PASS
    assert normalized.method == METHOD_STRUCTURED


def test_a_residual_is_unjudged_for_human_review() -> None:
    verdict = judge_intent(_intent(), _residual_observed())

    assert verdict.status == STATUS_UNJUDGED
    assert verdict.method == METHOD_UNJUDGED
    assert {row["path"] for row in verdict.residual} == {_REGION_PATH, _RATE_PATH}
    assert "人工复核" in verdict.reason


def test_judge_intent_localizes_its_reasons() -> None:
    messages = TesterMessages(LANGUAGE_EN)
    missing = judge_intent(_intent(), None, messages=messages)
    residual = judge_intent(_intent(), _residual_observed(), messages=messages)

    assert missing.reason == "no structured intent was collected from the downstream"
    assert residual.reason == (
        "no independent judge model is available; needs human review"
    )


def test_a_run_without_an_observed_payload_has_no_basis() -> None:
    verdict = judge_intent(_intent(), None)

    assert verdict.status == STATUS_NO_BASIS
    assert verdict.method == METHOD_UNJUDGED


def test_the_verdict_records_the_expected_digest() -> None:
    verdict = judge_intent(_intent(), _residual_observed())

    assert verdict.expected_sha256 == expected_intent_digest(_intent())
    assert verdict.to_dict()["expectedSha256"] == verdict.expected_sha256
