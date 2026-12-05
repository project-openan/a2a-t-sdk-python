"""Sample Task-T precheck used by the RAN energy-saving demonstration.

Live semantic validation occasionally accepts a Task-T that the sample considers incomplete or
infeasible. This module keeps those deterministic business checks out of the protocol handler:
the composition root injects :class:`RanDataTaskTPrecheck` into the server runtime.

A deployment replaces this class with its own checks over its Task-T schema.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from a2a_t.core.validation_pipeline import FilledParamData
from ossagent.business.served_areas import (
    build_area_options,
    build_area_proposal_text,
    detect_language,
    match_served_areas,
    serves_area,
)
from protocol.negotiation_kind import NegotiationKind
from protocol.target_grammar import find_segments
from shared import energy_rules

from testing.mock_ran_agent.pre_task_negotiation import PrecheckFinding

#: Sentence carrying the background event of a rendered Task-T prompt.
_OUTAGE_SENTENCE_PATTERN: Final[re.Pattern[str]] = re.compile(r"[^\n。；;]*(?:outage|停电)[^\n。；;]*", re.IGNORECASE)

#: Area line of a rendered Task-T prompt (localized).
_REGION_SENTENCE_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:The area is(?: the)?|区域为)\s*([^.\n。]+)", re.IGNORECASE
)

#: Task Context section of a rendered Task-T prompt (localized). The site-scoped target groups
#: are read from here so the Task Description's prose cannot be mistaken for a second site.
_CONTEXT_SECTION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^##\s+(?:Task Context|任务上下文)\s*\n(?P<body>.*?)(?=^##\s|\Z)",
    re.MULTILINE | re.DOTALL,
)

#: Start of one labelled site entry inside the Task Context (localized, numbered or not).
_SITE_ENTRY_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:Site\s*list|站点列表)\s*\d*\s*[:：]", re.IGNORECASE
)


def _minutes(value: str) -> int:
    """Convert one ``HH:MM`` value to minutes from midnight."""
    hours, minutes = value.split(":", 1)
    return int(hours) * 60 + int(minutes)


def _span(start: str, end: str) -> tuple[int, int]:
    """Return one interval in minutes, wrapping midnight for an end at or before the start."""
    start_minutes = _minutes(start)
    end_minutes = _minutes(end)
    if end_minutes <= start_minutes:
        end_minutes += 24 * 60
    return start_minutes, end_minutes


def _target_segments(data: Mapping[str, object]) -> list[tuple[int, int, float]]:
    """Return the distinct target segments of one Task-T parameter map.

    A rendered Task-T prompt repeats the same target in Task Description and Task Context. The
    repeated segment describes the same window, not a second one, so duplicates are collapsed
    before the overlap check.
    """
    target = data.get("guaranteedThroughputTarget")
    if not isinstance(target, str):
        return []
    return _segments_of(target)


def _site_target_groups(prompt: str | None) -> list[list[tuple[int, int, float]]]:
    """Return the target segments of each labelled site entry of one rendered Task-T prompt.

    The vendor model is by-zone/by-site: two sites may carry different rates for the same clock
    window without any conflict. The flattened ``guaranteedThroughputTarget`` parameter loses that
    ownership, so the overlap check reads the template's own ``Site list N: ... target: {...}``
    entries instead. Entries before the first site label (a zone-level target line) form their own
    group. No label, or no parsed segment, yields an empty list and keeps the global check.

    Args:
        prompt: rendered Task-T prompt; ``None`` yields no groups.

    Returns:
        One list of ``(start_minute, end_minute, rate_mbps)`` segments per target group, in
        prompt order.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        return []
    section = _CONTEXT_SECTION_PATTERN.search(prompt)
    context = section.group("body") if section is not None else prompt
    starts = list(_SITE_ENTRY_PATTERN.finditer(context))
    if not starts:
        return []
    groups: list[list[tuple[int, int, float]]] = []
    prelude = context[: starts[0].start()]
    leading = _segments_of(prelude)
    if leading:
        groups.append(leading)
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(context)
        segments = _segments_of(context[match.end() : end])
        if segments:
            groups.append(segments)
    return groups


def _segments_of(text: str) -> list[tuple[int, int, float]]:
    """Return the distinct target segments of one prompt fragment."""
    segments = [(*_span(segment.start, segment.end), segment.rate_mbps) for segment in find_segments(text)]
    return list(dict.fromkeys(segments))


def _overlaps(first: tuple[int, int], second: tuple[int, int]) -> bool:
    """Return whether two half-open minute intervals overlap."""
    return first[0] < second[1] and second[0] < first[1]


def _deterministic_negotiation_kind(
    data: Mapping[str, object], *, prompt: str | None = None
) -> NegotiationKind | None:
    """Detect the sample's target/feasibility triggers without relying on a model verdict.

    Overlapping segments conflict only when their rates differ and they belong to the same target
    owner (one site entry); the same rate covering an hour twice is harmless and the vendor does
    not open a negotiation for it. Two site lists may name different rates for the same window --
    the request targets different sites, not one ambiguous rate. The feasibility rule is the
    vendor's and stays global: an outage strictly longer than four hours with a rate strictly
    above 2 Mbps.

    Args:
        data: validated caller parameters of the Task-T.
        prompt: rendered Task-T prompt; when it carries labelled site entries, the overlap check
            is scoped to each entry. ``None`` keeps the historical global check.
    """
    segments = _target_segments(data)
    groups = _site_target_groups(prompt) if prompt else []
    for group in groups or [segments]:
        for index, first in enumerate(group):
            for second in group[index + 1 :]:
                if first[2] != second[2] and _overlaps(first[:2], second[:2]):
                    return NegotiationKind.TARGET

    background = data.get("backgroundEvent")
    if isinstance(background, str):
        hours = energy_rules.outage_duration_hours(background)
        rates = [segment[2] for segment in segments]
        if groups:
            rates.extend(segment[2] for group in groups for segment in group)
        if energy_rules.is_outage_infeasible(hours, rates):
            return NegotiationKind.FEASIBILITY
    return None


def _conflict_data(
    data: Mapping[str, object],
    prompt: str | None,
) -> Mapping[str, object]:
    """Merge the values a rendered Task-T prompt still carries into one parameter map.

    A failed semantic validation nulls the slot it rejected in its extracted parameters, so the
    conflict check reads the target segments and the background-event sentence from the prompt.
    """
    if not prompt:
        return data
    merged = dict(data)
    # The target is the one field whose prose repeats: Task Description and Task Context both
    # carry it, so replacing the structured value with the whole prompt makes the regex read the
    # same segment twice and report a conflict the request does not have. Only fall back to the
    # prompt when the validator nulled the slot (a failed validation does that).
    target = merged.get("guaranteedThroughputTarget")
    if (not isinstance(target, str) or not target.strip()) and find_segments(prompt):
        merged["guaranteedThroughputTarget"] = prompt
    # Region and background event are single lines of the rendered prompt and are the deterministic
    # source when the semantic pass filled them from somewhere else (or nulled them).
    region = _REGION_SENTENCE_PATTERN.search(prompt)
    if region is not None:
        merged["region"] = region.group(1).strip()
    sentence = _OUTAGE_SENTENCE_PATTERN.search(prompt)
    if sentence is not None:
        merged["backgroundEvent"] = _outage_clause(sentence.group(0))
    return merged


def _outage_clause(text: str) -> str:
    """Return the clause of one sentence that names the outage.

    A Task-T context line may list the target segments and the background event together; the
    outage interval must come from the clause after the marker, not from the first interval of
    the line (which is a target segment).
    """
    for part in re.split(r"[，,；;。.!！?？]", text):
        if re.search(r"outage|停电", part, re.IGNORECASE):
            return part
    return text


def _missing_required_params(
    filled: FilledParamData,
    schema: Mapping[str, object],
) -> tuple[str, ...]:
    """Return required caller-schema fields that the semantic pass left empty."""
    required = schema.get("required")
    if not isinstance(required, list):
        return ()
    data = filled.data if isinstance(filled.data, Mapping) else {}
    missing: list[str] = []
    for name in required:
        if not isinstance(name, str):
            continue
        value = data.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(name)
    return tuple(missing)


class RanDataTaskTPrecheck:
    """Demo precheck: required caller fields, overlapping targets, impossible outage guarantees."""

    def __init__(self, served_region: str = "") -> None:
        """Create one precheck.

        Args:
            served_region: the region this deployment serves (``A2AT_SAMPLE_EMS_REGION``). It is
                accepted in addition to the neutral demo areas, so a corpus request naming the
                configured region does not open an area negotiation against the local server.
        """
        self._served_region = served_region.strip()

    def __call__(
        self,
        filled: FilledParamData,
        schema: Mapping[str, object],
        *,
        prompt: str | None = None,
    ) -> PrecheckFinding | None:
        """Return the negotiation the sample opens for one Task-T."""
        data = filled.data if isinstance(filled.data, Mapping) else {}
        # With the prompt at hand, check the conflict first: a failed validation nulls the
        # rejected slot, so the parameters alone would look incomplete even when the prompt
        # carries a target that genuinely overlaps.
        checked = _conflict_data(data, prompt) if prompt else data
        if prompt:
            kind = _deterministic_negotiation_kind(checked, prompt=prompt)
            if kind is not None:
                return PrecheckFinding(
                    kind=kind,
                    detail=f"the sample detected a {kind.value} conflict",
                )
        missing = _missing_required_params(filled, schema)
        if missing:
            return PrecheckFinding(
                kind=NegotiationKind.INFORMATION,
                missing_items=missing,
                detail=f"required fields are missing: {', '.join(missing)}",
            )
        region = checked.get("region")
        if (
            isinstance(region, str)
            and region.strip()
            and not serves_area(region, configured_region=self._served_region)
        ):
            matches = match_served_areas(region, configured_region=self._served_region)
            language = detect_language(f"{region} {prompt or ''}")
            return PrecheckFinding(
                kind=NegotiationKind.INFORMATION,
                missing_items=("region",),
                detail=f"the sample does not serve area '{region}'",
                proposal_text=build_area_proposal_text(region, matches, language),
                options=build_area_options(region, matches),
            )
        if prompt:
            return None
        kind = _deterministic_negotiation_kind(data)
        if kind is None:
            return None
        return PrecheckFinding(
            kind=kind,
            detail=f"the sample detected a {kind.value} conflict",
        )


__all__ = ["RanDataTaskTPrecheck"]
