"""Shared negotiation-kind vocabulary of the A2A-T sample.

The client and the server both need to name a negotiation kind and recover it from a template
URI, a vendor ``negotiationType`` or a propose heading. This module carries that vocabulary only;
the server's deterministic decision policy lives in :mod:`testing.mock_ran_agent.negotiation_policy`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from enum import StrEnum
from typing import Final

from a2a_t.core.errors.exceptions import SlotValidationError
from a2a_t.core.standard_templates import (
    FEASIBILITY_NEGOTIATION_PROPOSE_URI,
    INFORMATION_NEGOTIATION_PROPOSE_URI,
    NEGOTIATION_ABORT_URI,
    TARGET_NEGOTIATION_PROPOSE_URI,
)


class NegotiationKind(StrEnum):
    """Negotiation type family."""

    INFORMATION = "information"
    TARGET = "target"
    FEASIBILITY = "feasibility"


#: Sample convention mapping the first Task-T validation error code to the negotiation kind.
NEGOTIATION_KIND_BY_ERROR_CODE: Final[dict[str, NegotiationKind]] = {
    "content.param_missing": NegotiationKind.INFORMATION,
    # A missing field inside one entry is still missing information: the operator can supply it,
    # so it must reach the server instead of being blocked client-side.
    "content.entry_field_missing": NegotiationKind.INFORMATION,
    "content.value_not_allowed": NegotiationKind.TARGET,
    # A conflict in the time-segmented target is the target-negotiation case (overlapping
    # windows). Feasibility conflicts are distinguished by their facts in
    # :func:`negotiation_kind_for_errors`.
    "content.semantic_conflict": NegotiationKind.TARGET,
    "content.rule_violation": NegotiationKind.FEASIBILITY,
}

#: Facts that identify a semantic conflict as the feasibility/outage case rather than an
#: overlapping target. Reasons are model-generated in the process language, so both languages
#: are matched.
_FEASIBILITY_CONFLICT_MARKERS: Final[tuple[str, ...]] = (
    "outage",
    "power",
    "background event",
    "停电",
    "背景事件",
    "site",
    "站点",
)

#: Negotiation-T propose template URI per kind.
PROPOSE_TEMPLATE_URI_BY_KIND: Final[dict[NegotiationKind, str]] = {
    NegotiationKind.INFORMATION: INFORMATION_NEGOTIATION_PROPOSE_URI,
    NegotiationKind.TARGET: TARGET_NEGOTIATION_PROPOSE_URI,
    NegotiationKind.FEASIBILITY: FEASIBILITY_NEGOTIATION_PROPOSE_URI,
}

#: Common abort template URI.
ABORT_TEMPLATE_URI: Final[str] = NEGOTIATION_ABORT_URI

#: Template URI segment per negotiation kind, used to recover the kind from an inbound propose.
_KIND_BY_URI_SEGMENT: Final[dict[str, NegotiationKind]] = {
    "information-negotiation": NegotiationKind.INFORMATION,
    "target-negotiation": NegotiationKind.TARGET,
    "feasibility-negotiation": NegotiationKind.FEASIBILITY,
    # The vendor EMS abbreviates the information kind. Both spellings name the same negotiation,
    # so an EMS proposal must not be rejected as "not a sample negotiation template".
    "info-negotiation": NegotiationKind.INFORMATION,
}


def negotiation_kind_for_errors(
    errors: Sequence[SlotValidationError] | None,
) -> NegotiationKind | None:
    """Map a failed Task-T validation to the negotiation kind its errors call for.

    ``content.semantic_conflict`` is the only model-judged entry: it covers both overlapping target
    windows and feasibility conflicts, and its facts decide which negotiation applies. The other
    codes state a concrete fact about the Task-T (a required value is absent, a value is not
    allowed, a rule is violated), so they outrank a conflict regardless of the order the model
    lists them in. A live model can report "the target overlaps" before "the target is missing";
    the missing value must still open the information negotiation. Errors without a mapping are
    skipped, so a leading format/unknown entry never hides a negotiable failure.
    """
    if not errors:
        return None
    conflict: SlotValidationError | None = None
    for error in errors:
        code = str(error.code)
        if code == "content.semantic_conflict":
            conflict = conflict or error
            continue
        kind = NEGOTIATION_KIND_BY_ERROR_CODE.get(code)
        if kind is not None:
            return kind
    if conflict is not None:
        return _semantic_conflict_kind(conflict)
    return None


def _semantic_conflict_kind(error: SlotValidationError) -> NegotiationKind:
    """Classify one ``content.semantic_conflict`` as target or feasibility from its facts."""
    slot_name = error.slot_name.strip().lower()
    facts = error.facts or {}
    reason = str(facts.get("reason", "")).lower()
    if slot_name in {"backgroundevent", "sitelist"}:
        return NegotiationKind.FEASIBILITY
    if any(marker in reason for marker in _FEASIBILITY_CONFLICT_MARKERS):
        return NegotiationKind.FEASIBILITY
    return NegotiationKind.TARGET


def negotiation_kind_for_template_uri(template_uri: str | None) -> NegotiationKind | None:
    """Recover the negotiation kind from a Negotiation-T template URI.

    Returns:
        The kind for a typed propose/accept-reject URI, or ``None`` for the common abort template
        and for URIs outside the sample's negotiation templates.
    """
    if not isinstance(template_uri, str):
        return None
    parts = template_uri.split("/")
    if len(parts) < 3 or parts[0] != "Negotiation-T":
        return None
    return _KIND_BY_URI_SEGMENT.get(parts[1])


#: Wire spelling of the type in a vendor ``responseMetadata.negotiationType``.
#: The vendor's negotiation generator spells the target kind ``CLARIFICATION`` internally and
#: resolves it to the target-negotiation template URI; accept both spellings as the same kind.
_KIND_BY_NEGOTIATION_TYPE: Final[dict[str, NegotiationKind]] = {
    "information": NegotiationKind.INFORMATION,
    "target": NegotiationKind.TARGET,
    "clarification": NegotiationKind.TARGET,
    "feasibility": NegotiationKind.FEASIBILITY,
}


def negotiation_kind_for_negotiation_type(value: object) -> NegotiationKind | None:
    """Return the kind named by a vendor ``responseMetadata.negotiationType``.

    The vendor EMS renders its Negotiation-T body as a JSON string whose nested
    ``responseMetadata`` names the negotiation type directly. That field outranks any inference
    from a body heading or from a template path the client does not share.

    Args:
        value: the raw ``negotiationType`` field of the vendor metadata.

    Returns:
        The kind it names, or ``None`` when the field is absent or unknown. ``None`` means
        "do not guess"; the caller keeps failing loudly.
    """
    if not isinstance(value, str):
        return None
    return _KIND_BY_NEGOTIATION_TYPE.get(value.strip().lower())


#: Heading title of each propose template, in both languages the sample renders. The vendor EMS
#: omits ``templateUri`` on the proposal that continues a negotiation, so the body heading is the
#: only typed signal left.
_PROPOSE_HEADING_KIND_BY_MARKER: Final[tuple[tuple[str, NegotiationKind], ...]] = (
    ("information negotiation", NegotiationKind.INFORMATION),
    ("信息协商", NegotiationKind.INFORMATION),
    ("target negotiation", NegotiationKind.TARGET),
    ("目标协商", NegotiationKind.TARGET),
    ("feasibility negotiation", NegotiationKind.FEASIBILITY),
    ("可行性协商", NegotiationKind.FEASIBILITY),
)

#: The markdown heading that opens one propose body.
_PROPOSE_HEADING_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^\s{0,3}#{1,6}\s*(?P<title>[^\n#]+?)\s*$", re.MULTILINE
)


def negotiation_kind_for_propose_content(content: str | None) -> NegotiationKind | None:
    """Recover the negotiation kind from the heading that opens one propose body.

    A conformant A2A-T propose carries ``templateUri``; the vendor EMS omits it on the proposal
    that continues a negotiation, leaving the rendered body as the only kind signal. Every propose
    template opens with one typed heading (``## Information Negotiation`` / ``## 信息协商``, ...).

    Args:
        content: rendered Negotiation-T body of an inbound propose, or ``None``.

    Returns:
        The kind named by the opening heading, or ``None`` when the body carries no heading of a
        known negotiation type. ``None`` means "do not guess": the caller keeps failing loudly.
    """
    if not isinstance(content, str):
        return None
    heading = _PROPOSE_HEADING_PATTERN.search(content)
    if heading is None:
        return None
    title = heading.group("title").strip().lower()
    for marker, kind in _PROPOSE_HEADING_KIND_BY_MARKER:
        if marker in title:
            return kind
    return None


__all__ = [
    "ABORT_TEMPLATE_URI",
    "NEGOTIATION_KIND_BY_ERROR_CODE",
    "NegotiationKind",
    "PROPOSE_TEMPLATE_URI_BY_KIND",
    "negotiation_kind_for_errors",
    "negotiation_kind_for_negotiation_type",
    "negotiation_kind_for_propose_content",
    "negotiation_kind_for_template_uri",
]
