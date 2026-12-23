"""Render a pure A2A decision as the plain-text answer the server expects.

The pure hop has no structured ``filledParams`` channel: every value the operator or the decision
model supplies must be rendered into one message. The demo's canned targets are not part of the
client; keeping them here would let protocol code answer with a scenario value and hide a missing
operator value.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from data_model.models import NegotiationDecision

#: Whole-value placeholders a model may copy from a prompt example or emit instead of an answer.
_PLACEHOLDER_TEXTS: Final[frozenset[str]] = frozenset(
    {
        "...",
        "…",
        ". . .",
        "n/a",
        "na",
        "null",
        "none",
        "tbd",
        "placeholder",
    }
)

#: Angle-bracket template text such as ``<short reason>`` is a placeholder too.
_ANGLE_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(r"^<[^<>]+>$")


def is_degenerate_text(value: object) -> bool:
    """Return whether one decision text is empty or only a placeholder.

    A prompt example or a response-format template can leak into a decision field. Such text is
    never a vendor answer: the pure renderer drops it instead of sending ``...`` or turning it into
    a default affirmative. Only the whole value is judged, so a real sentence that mentions a
    placeholder word is kept.
    """
    if not isinstance(value, str):
        return True
    stripped = " ".join(value.split())
    if not stripped:
        return True
    if not any(character.isalnum() for character in stripped):
        return True
    if stripped.casefold() in _PLACEHOLDER_TEXTS:
        return True
    return _ANGLE_PLACEHOLDER.match(stripped) is not None


#: One deterministic sentence per Task-T parameter, in reading order. The wording follows the
#: answers the case corpus records for the vendor's plain-A2A dialogue ("The region is X.",
#: "Set the guaranteed throughput targets: ..."), so the vendor can parse the value it asked for.
_ANSWER_TEMPLATES: Final[tuple[tuple[str, str], ...]] = (
    ("region", "The region is {value}."),
    ("operationType", "The operation type is {value}."),
    ("energySavingGoal", "The energy saving goal is {value}."),
    ("guaranteedThroughputTarget", "Set the guaranteed throughput targets: {value}."),
    ("siteList", "The sites are {value}."),
    ("backgroundEvent", "Background event: {value}."),
)


def _answer_value(value: object) -> str:
    """Render one filled value as text; supported shapes only, empty otherwise."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        items = [
            str(item).strip()
            for item in value
            if isinstance(item, (str, int, float)) and not isinstance(item, bool)
        ]
        return ", ".join(item for item in items if item)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _filled_answer_text(filled: Mapping[str, object] | None) -> str:
    """Render every supplied value as one plain-text answer.

    The pure hop has no structured ``filledParams`` channel: the only way to answer more than one
    required item is a single message, so every non-empty value must be rendered. A first-match
    helper silently dropped the second supplied value -- the reported field bug where the answer
    carried the throughput target but not the region the vendor had asked for.

    Known Task-T parameters get a natural-language sentence (the vendor parses the value it asked
    for); any other parameter is still rendered as ``name: value`` rather than dropped.
    """
    if not filled:
        return ""
    sentences: list[str] = []
    rendered: set[str] = set()
    for key, template in _ANSWER_TEMPLATES:
        value = _answer_value(filled.get(key))
        if value:
            sentences.append(template.format(value=value))
            rendered.add(key)
    for key in sorted(filled):
        if key in rendered:
            continue
        value = _answer_value(filled[key])
        if value:
            sentences.append(f"{key}: {value}.")
    return " ".join(sentences)


def render_pure_answer(decision: NegotiationDecision) -> str:
    """Render one decision as the natural-language answer a pure A2A server expects.

    An accept carries the values the operator supplied; every one of them is rendered, because the
    vendor only sees this one text and cannot recover a dropped value. A counter carries its own
    prose (falling back to its structured target). A reject/abort carries the rationale so the
    vendor still receives a meaningful reply.
    """
    if decision.action == "counter":
        if decision.counter_proposal:
            return decision.counter_proposal
        target = _answer_value((decision.counter_params or {}).get("guaranteedThroughputTarget"))
        if target:
            return target
        filled = _filled_answer_text(decision.filled_params)
        return filled or decision.rationale
    if decision.action == "accept":
        filled = _filled_answer_text(decision.filled_params)
        return filled or decision.rationale or "Accepted. Please proceed."
    return decision.rationale or ("Rejected." if decision.action == "reject" else "Aborted.")


__all__ = ["is_degenerate_text", "render_pure_answer"]
