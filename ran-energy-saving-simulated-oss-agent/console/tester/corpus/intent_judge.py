"""Final-intent comparison of the tester.

The tester compares the corpus intent with the downstream's own structured reading. Most
differences are pure notation (``10 Mbps`` vs ``10Mbps``, ``4G`` vs ``LTE``); the deterministic
comparison decides those. A genuine residual has no independent judge in this sample, so it stays
``unjudged`` for human review — this module never fabricates a pass or a failure.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from console.tester.corpus.compare import INTENT_ROW_SAME, CompareRow, flatten_intent
from console.tester.messages import TesterMessages

#: How the structured comparison classified one pair of intents.
KIND_EXACT: Final[str] = "exact"
KIND_NORMALIZED: Final[str] = "normalized"
KIND_RESIDUAL: Final[str] = "residual"

#: Verdict status of one intent comparison.
STATUS_PASS: Final[str] = "pass"
STATUS_UNJUDGED: Final[str] = "unjudged"
STATUS_NO_BASIS: Final[str] = "no_basis"

#: How the verdict was reached.
METHOD_STRUCTURED: Final[str] = "structured"
METHOD_UNJUDGED: Final[str] = "unjudged"


@dataclass(frozen=True)
class IntentEvaluation:
    """Result of the deterministic comparison of two intent documents.

    Attributes:
        kind: ``exact`` when every verbatim leaf matches, ``normalized`` when every semantic
            leaf matches, otherwise ``residual``.
        rows: every flattened comparison row.
        residual: the rows whose semantic verdict is not ``same``.
    """

    kind: str
    rows: list[CompareRow]
    residual: list[CompareRow]

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-friendly representation of the comparison."""
        return {
            "kind": self.kind,
            "rows": [row.to_dict() for row in self.rows],
            "residual": [row.to_dict() for row in self.residual],
        }


@dataclass(frozen=True)
class IntentVerdict:
    """One final-intent verdict.

    Attributes:
        status: ``pass`` / ``unjudged`` / ``no_basis``.
        method: ``structured`` (deterministic) or ``unjudged``.
        reason: short explanation for the report.
        residual: residual fields left for human review.
        expected_sha256: digest of the expected intent this verdict was computed against.
    """

    status: str
    method: str
    reason: str = ""
    residual: tuple[dict[str, object], ...] = ()
    #: Digest of the expected intent this verdict was computed against. Review refuses to reuse a
    #: verdict after the case expectation was edited.
    expected_sha256: str = ""

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-friendly representation persisted with the tester item."""
        return {
            "status": self.status,
            "method": self.method,
            "reason": self.reason,
            "expectedSha256": self.expected_sha256,
            "residual": [dict(row) for row in self.residual],
        }


def expected_intent_digest(expected: Mapping[str, object]) -> str:
    """Return the stable digest review uses to check a persisted verdict is still applicable."""
    canonical = json.dumps(expected, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def evaluate_intent(
    expected: Mapping[str, object],
    observed: Mapping[str, object],
) -> IntentEvaluation:
    """Classify two intent documents as exact, normalized or residual.

    Exact means every verbatim leaf matches. Normalized means every leaf agrees after the
    notation-aware normalization of :mod:`console.tester.corpus.compare`. Anything else is residual, and the
    residual rows are exactly the fields a human must review.
    """
    rows = flatten_intent(expected, observed)
    residual = [row for row in rows if row.verdict != INTENT_ROW_SAME]
    if all(row.status == INTENT_ROW_SAME for row in rows):
        kind = KIND_EXACT
    elif not residual:
        kind = KIND_NORMALIZED
    else:
        kind = KIND_RESIDUAL
    return IntentEvaluation(kind=kind, rows=rows, residual=residual)


def _residual_payload(evaluation: IntentEvaluation) -> tuple[dict[str, object], ...]:
    """Return the residual rows as plain dictionaries for the persisted verdict."""
    return tuple(
        {
            "path": row.path,
            "expected": row.expected,
            "observed": row.actual,
        }
        for row in evaluation.residual
    )


def judge_intent(
    expected: Mapping[str, object],
    observed: Mapping[str, object] | None,
    *,
    messages: TesterMessages | None = None,
) -> IntentVerdict:
    """Compare two intent documents without a model.

    Args:
        expected: the corpus intent.
        observed: the downstream's structured reading, or ``None`` when the run collected none.

    Returns:
        The intent verdict. A missing reading is ``no_basis``; a residual is ``unjudged`` for human
        review. This function never invents a pass or a mismatch.
    """
    resolved = messages if messages is not None else TesterMessages()
    digest = expected_intent_digest(expected)
    if observed is None:
        return IntentVerdict(
            status=STATUS_NO_BASIS,
            method=METHOD_UNJUDGED,
            reason=resolved.get("intent_no_downstream_reading"),
            expected_sha256=digest,
        )
    evaluation = evaluate_intent(expected, observed)
    if evaluation.kind in (KIND_EXACT, KIND_NORMALIZED):
        return IntentVerdict(
            status=STATUS_PASS,
            method=METHOD_STRUCTURED,
            expected_sha256=digest,
        )
    return IntentVerdict(
        status=STATUS_UNJUDGED,
        method=METHOD_UNJUDGED,
        residual=_residual_payload(evaluation),
        reason=resolved.get("intent_no_judge_model"),
        expected_sha256=digest,
    )
