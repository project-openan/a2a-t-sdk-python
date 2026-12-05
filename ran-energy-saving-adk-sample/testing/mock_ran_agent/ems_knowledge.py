"""Shared simulated-EMS knowledge of the mock RAN Agent.

Both protocol adapters must reach the same business conclusion from the same dataset:

* the A2A-T gate receives a structured Task-T and validates it;
* the pure A2A agent receives the operator's plain text and must understand it itself.

This module owns the facts and the deterministic checks that are common to both: the mock cells
(regions, windows, capacity), the target grammar, the served-area rule and the outage feasibility
rule. It deliberately does **not** import the A2A-T SDK: the pure A2A agent is an independent
implementation, so a comparison between the two protocols stays meaningful.

The Task-T template's terminology (for example the video-bitrate mapping) is **not** here: it is
knowledge the A2A-T extension hands its slot extractor, and giving it to the pure A2A agent would
erase the difference the two paths exist to compare.

The layer returns protocol-neutral findings. The adapters decide how to express them:
Negotiation-T messages on the A2A-T side, standard A2A ``INPUT_REQUIRED`` questions on the pure
side.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, Literal

from ossagent.business.served_areas import (
    build_area_proposal_text,
    match_served_areas,
    serves_area,
)
from protocol.target_grammar import TargetSegment, find_segments, find_windows, has_overlap
from shared import energy_rules

from testing.mock_ran_agent import ran_data

#: Canonical operation names.
OPERATION_CREATE: Final[str] = "Create"
OPERATION_MODIFY: Final[str] = "Modify"

#: Finding kinds, aligned with the pure A2A negotiation vocabulary.
FINDING_INFORMATION: Final[str] = "information"
FINDING_TARGET: Final[str] = "target"
FINDING_REGION: Final[str] = "region"
FINDING_FEASIBILITY: Final[str] = "feasibility"

FindingKind = Literal["information", "target", "region", "feasibility"]

#: Default window when the request states neither an energy-saving range nor a target window.
FULL_DAY: Final[tuple[str, str]] = ("00:00", "24:00")

#: Non-overlapping baseline the EMS offers when a request's target windows conflict.
DEFAULT_TARGET_PROPOSAL: Final[str] = (
    "{00:00-17:30,10Mbps}, {17:30-23:00,20Mbps}, {23:00-24:00,10Mbps}"
)

#: One rate followed by the prose window the corpus and the vendor write, e.g.
#: "10 Mbit/s from 08:00 to 12:00".
_PROSE_RATE_FIRST: Final[re.Pattern[str]] = re.compile(
    r"(?P<rate>\d+(?:\.\d+)?)\s*(?:Mbit/s|Mbits?|Mbps)\b[^.\n]{0,24}?"
    r"(?P<start>\d{1,2}:\d{2})(?::\d{2})?\s*(?:~|～|-|–|—|\bto\b|until|至|到)\s*"
    r"(?P<end>\d{1,2}:\d{2})",
    re.IGNORECASE,
)

#: One rate in a plain answer ("lower it to 5Mbps").
_PROSE_RATE: Final[re.Pattern[str]] = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:Mbit/s|Mbits?|Mbps)\b", re.IGNORECASE
)

#: One clock range in a plain request ("from 08:00 to 18:00").
_ANY_RANGE: Final[re.Pattern[str]] = re.compile(
    r"(\d{1,2}:\d{2})(?::\d{2})?\s*(?:~|～|-|–|—|\bto\b|until|至|到)\s*(\d{1,2}:\d{2})",
    re.IGNORECASE,
)

#: A region mentioned with its keyword ("region A", "区域A").
_REGION_MENTION: Final[re.Pattern[str]] = re.compile(
    r"(?:\b(?:region|area|zone)\b|区域|地区|片区)\s*([A-Za-z0-9][A-Za-z0-9_-]*)",
    re.IGNORECASE,
)

#: A one-word region identifier such as ``A2ATestRegion`` or ``Region-Z``.
_REGION_CAMEL: Final[re.Pattern[str]] = re.compile(
    r"\b[A-Za-z][A-Za-z0-9_-]*[Rr]egion[A-Za-z0-9_-]*\b"
)

#: A title-case region name with a space (``Region A``).
_REGION_TITLE: Final[re.Pattern[str]] = re.compile(
    r"\bRegion\s+[A-Za-z0-9][A-Za-z0-9_-]*\b", re.IGNORECASE
)

#: Words that follow "region" in prose but are not the region's name.
_REGION_STOPWORDS: Final[frozenset[str]] = frozenset(
    {"a", "an", "and", "for", "in", "is", "of", "that", "the", "this", "to", "with"}
)

#: Operation verbs that mean Modify. The slot schema normalizes the same synonym sets; the
#: inflections matter because a request often says "needs to be modified" rather than "modify".
_MODIFY_VERB: Final[re.Pattern[str]] = re.compile(
    r"\b(?:modif(?:y|ied|ies|ying|ication)|updat(?:e|ed|es|ing)|adjust(?:ed|ing|s)?|"
    r"chang(?:e|ed|es|ing)|revis(?:e|ed|es|ing)|edit(?:ed|ing|s)?)\b",
    re.IGNORECASE,
)

@dataclass(frozen=True, slots=True)
class KnowledgeTarget:
    """One guaranteed-throughput target understood from a request.

    Attributes:
        start: target start clock, ``HH:MM``.
        end: target end clock, ``HH:MM``.
        text: the operator's target content (a canonical segment or the model's phrase).
        rate_mbps: numeric rate used by the business checks.
    """

    start: str
    end: str
    text: str
    rate_mbps: float | None


@dataclass(frozen=True, slots=True)
class RequestFacts:
    """Business facts of one plain A2A request.

    Attributes:
        operation: ``Create`` or ``Modify``.
        region: the last region the request names, or ``None``.
        targets: guaranteed-throughput targets in source order.
        outage_hours: duration of the outage the request names, or ``None``.
    """

    operation: str
    region: str | None
    targets: tuple[KnowledgeTarget, ...]
    outage_hours: float | None


@dataclass(frozen=True, slots=True)
class KnowledgeFinding:
    """One protocol-neutral reason the request cannot create or modify a Task yet.

    Attributes:
        kind: ``information``, ``target``, ``region`` or ``feasibility``.
        detail: short machine-readable explanation for logs.
        question: question the adapter can publish to the client.
        proposal: proposed target, when the finding is a target conflict.
    """

    kind: FindingKind
    detail: str
    question: str
    proposal: str | None = None


def _clock(value: str) -> str:
    """Normalize ``H:MM`` to the canonical ``HH:MM``."""
    hour, _, minute = value.partition(":")
    return f"{int(hour):02d}:{minute}"


def _first_window(text: str) -> tuple[str, str]:
    """Return the first clock window of the text, or the full day when it states none."""
    windows = find_windows(text)
    return windows[0] if windows else FULL_DAY


def parse_prose_segments(text: str) -> tuple[TargetSegment, ...]:
    """Extract the rate-first prose windows of one request.

    A real request writes its target as sentences, not in the canonical ``{HH:MM-HH:MM,NMbps}``
    notation. A single goal without its own window inherits the one range the request states.

    Args:
        text: operator request.

    Returns:
        The parsed segments in source order.
    """
    if not isinstance(text, str) or not text.strip():
        return ()
    paired = tuple(
        TargetSegment(
            _clock(match.group("start")),
            _clock(match.group("end")),
            float(match.group("rate")),
            match.group(0),
        )
        for match in _PROSE_RATE_FIRST.finditer(text)
    )
    if paired:
        return paired
    ranges = list(_ANY_RANGE.finditer(text))
    rates = [float(match.group(1)) for match in _PROSE_RATE.finditer(text)]
    if len(ranges) == 1 and len(rates) == 1:
        return (
            TargetSegment(
                _clock(ranges[0].group(1)),
                _clock(ranges[0].group(2)),
                rates[0],
                text.strip(),
            ),
        )
    return ()


def numeric_targets(text: str) -> tuple[KnowledgeTarget, ...]:
    """Return the numeric targets a request states, in source order.

    ``find_segments`` reads the canonical ``{window,rate}`` form but also matches an unbraced
    ``window, rate``. In rate-first prose ("2Mbps from 00:00 to 07:00, 10Mbps from ...") that
    unbraced form attaches the *next* rate to the preceding window and invents an overlapping
    target. When the prose parser finds a rate-first segment, keep only braced canonical segments
    from ``find_segments`` and take the rest from the prose parser.
    """
    prose = parse_prose_segments(text)
    segments = find_segments(text)
    if prose:
        segments = [
            segment for segment in segments if segment.raw.strip().startswith("{")
        ] + list(prose)
    targets: list[KnowledgeTarget] = [
        KnowledgeTarget(
            start=segment.start,
            end=segment.end,
            text=segment.canonical(),
            rate_mbps=segment.rate_mbps,
        )
        for segment in segments
    ]
    if targets:
        return _dedupe_targets(targets)
    # A single stated rate with no window inherits the request's energy-saving range (or the full
    # day), matching the Task-T slot rule for a full-period goal.
    start, end = _first_window(text)
    for rate in _PROSE_RATE.finditer(text):
        targets.append(
            KnowledgeTarget(
                start=start,
                end=end,
                text=f"{float(rate.group(1)):g}Mbps",
                rate_mbps=float(rate.group(1)),
            )
        )
    return _dedupe_targets(targets)


def _dedupe_targets(targets: Iterable[KnowledgeTarget]) -> tuple[KnowledgeTarget, ...]:
    """Drop duplicate targets with the same window and rate (different notations)."""
    unique: dict[tuple[str, str, float | None], KnowledgeTarget] = {}
    for target in targets:
        unique.setdefault((target.start, target.end, target.rate_mbps), target)
    return tuple(unique.values())


def find_region(text: str, *, configured_region: str = "") -> str | None:
    """Return the last region the request names, or ``None``.

    A named region is an opaque identifier. The configured deployment region seeds the second
    form (``A2ATestRegion`` appears as one word), and the last mention wins because it is the
    region the caller means to act on.
    """
    candidates: list[str] = []
    for match in _REGION_MENTION.finditer(text):
        name = match.group(1).strip()
        if name.casefold() not in _REGION_STOPWORDS:
            candidates.append(match.group(0).strip())
    candidates.extend(match.group(0).strip() for match in _REGION_CAMEL.finditer(text))
    candidates.extend(match.group(0).strip() for match in _REGION_TITLE.finditer(text))
    configured = configured_region.strip()
    if configured:
        pattern = re.compile(
            rf"(?<![A-Za-z0-9_-]){re.escape(configured)}[A-Za-z0-9_-]*",
            re.IGNORECASE,
        )
        candidates.extend(match.group(0) for match in pattern.finditer(text))
    for name in reversed(candidates):
        if name.strip():
            return name.strip()
    return None


def parse_request_facts(text: str, *, configured_region: str = "") -> RequestFacts:
    """Extract the business facts the EMS needs from one plain request.

    Args:
        text: operator request.
        configured_region: region this deployment serves; it seeds the one-word region form.

    Returns:
        The request facts. Only a target the request states numerically is a target; a phrase
        without a rate is not one (the agent must ask for the rate).
    """
    operation = (
        OPERATION_MODIFY
        if _MODIFY_VERB.search(text)
        else OPERATION_CREATE
    )
    targets = numeric_targets(text)
    return RequestFacts(
        operation=operation,
        region=find_region(text, configured_region=configured_region),
        targets=targets,
        outage_hours=energy_rules.outage_duration_hours(text),
    )


def _target_segments(targets: Iterable[KnowledgeTarget]) -> list[TargetSegment]:
    """Adapt knowledge targets to the shared overlap grammar."""
    return [
        TargetSegment(target.start, target.end, target.rate_mbps or 0.0, target.text)
        for target in targets
    ]


def _information_finding() -> KnowledgeFinding:
    return KnowledgeFinding(
        kind=FINDING_INFORMATION,
        detail="the request defines no guaranteed-throughput target",
        question=(
            "The request does not define the time-segmented guaranteed throughput target. "
            "Please provide it in the form {HH:MM-HH:MM,NMbps}."
        ),
    )


def _target_finding(proposal: str | None) -> KnowledgeFinding:
    proposal_text = f" I propose: {proposal}." if proposal else ""
    return KnowledgeFinding(
        kind=FINDING_TARGET,
        detail="the request's target segments overlap",
        question=(
            "The time-segmented guaranteed throughput target has overlapping segments."
            f"{proposal_text} Do you accept, or propose a non-overlapping target?"
        ),
        proposal=proposal,
    )


def _feasibility_finding(outage_hours: float, rate_mbps: float) -> KnowledgeFinding:
    return KnowledgeFinding(
        kind=FINDING_FEASIBILITY,
        detail=f"an outage of {outage_hours:g}h at {rate_mbps:g}Mbps is infeasible",
        question=(
            f"The requested outage of {outage_hours:g}h with {rate_mbps:g}Mbps exceeds the "
            f"feasibility limit ({energy_rules.FEASIBILITY_OUTAGE_HOURS}h and "
            f"{energy_rules.FEASIBILITY_RATE_MBPS:g}Mbps). Please lower the guaranteed rate "
            f"to {energy_rules.FEASIBILITY_RATE_MBPS:g}Mbps or less, or shorten the outage "
            f"to {energy_rules.FEASIBILITY_OUTAGE_HOURS}h or less."
        ),
    )


def _region_finding(region: str, language: str, served_region: str = "") -> KnowledgeFinding:
    matches = match_served_areas(region, configured_region=served_region)
    return KnowledgeFinding(
        kind=FINDING_REGION,
        detail=f"the deployment does not serve area '{region}'",
        question=build_area_proposal_text(region, matches, language),
    )


def check_request_facts(
    facts: RequestFacts,
    *,
    served_region: str = "",
    language: str = "en-US",
    proposal: str | None = None,
) -> list[KnowledgeFinding]:
    """Return the negotiations this request needs, in protocol-neutral form.

    The order follows the A2A-T precheck: a missing target first, then a target/feasibility
    conflict, then the served-area question.

    Args:
        facts: extracted request facts.
        served_region: region the deployment serves.
        language: language of the generated question.
        proposal: baseline target offered for a target conflict.

    Returns:
        The findings; an empty list means the request can create or modify the Task.
    """
    if not facts.targets:
        return [_information_finding()]
    segments = _target_segments(facts.targets)
    if has_overlap(segments):
        return [_target_finding(proposal)]
    rates = [target.rate_mbps for target in facts.targets]
    if energy_rules.is_outage_infeasible(facts.outage_hours, rates):
        strongest = max(rate for rate in rates if rate is not None)
        return [_feasibility_finding(facts.outage_hours or 0.0, strongest)]
    if facts.region and not serves_area(facts.region, configured_region=served_region):
        return [_region_finding(facts.region, language, served_region)]
    return []


def render_target(facts: RequestFacts) -> str | None:
    """Render the facts' targets in the canonical form the executor prompt expects."""
    if not facts.targets:
        return None
    return ", ".join(
        target.text
        if find_segments(target.text)
        else f"{{{target.start}-{target.end},{target.text}}}"
        for target in facts.targets
    )


def build_knowledge_catalog() -> str:
    """Render the mock dataset and feasibility rule for the A2A agent prompt."""
    lines = ["Deployment regions:", *sorted({cell.region for cell in ran_data.load_cells()})]
    lines.append("Cells:")
    for cell in ran_data.load_cells():
        windows = ", ".join(cell.available_windows)
        lines.append(
            f"- {cell.cell_id} ({cell.name}, {cell.region}): max_saving_rate="
            f"{cell.max_saving_rate:g}%, windows=[{windows}], "
            f"SLA floor={cell.capacity.sla_min_throughput_mbps:g} Mbps"
        )
    lines.extend(
        [
            "Feasibility rule:",
            f"- an outage longer than {energy_rules.FEASIBILITY_OUTAGE_HOURS} hours at a rate "
            f"above {energy_rules.FEASIBILITY_RATE_MBPS:g} Mbps is infeasible",
        ]
    )
    return "\n".join(lines)


__all__ = [
    "DEFAULT_TARGET_PROPOSAL",
    "FINDING_FEASIBILITY",
    "FINDING_INFORMATION",
    "FINDING_REGION",
    "FINDING_TARGET",
    "OPERATION_CREATE",
    "OPERATION_MODIFY",
    "KnowledgeFinding",
    "KnowledgeTarget",
    "RequestFacts",
    "build_knowledge_catalog",
    "check_request_facts",
    "find_region",
    "numeric_targets",
    "parse_prose_segments",
    "parse_request_facts",
    "render_target",
]
