"""Business policy of a pure A2A target negotiation, shared by the client and the server.

The pure A2A hop has no A2A-T extension: a missing or overlapping target is resolved through plain
``INPUT_REQUIRED`` questions. This module owns the target grammar policy; the server's Task
lifecycle lives in :mod:`testing.mock_ran_agent.pure_a2a`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from protocol.target_grammar import (
    TargetSegment,
    canonical_target,
    find_segments,
    format_segments_for_language,
    has_overlap,
)
from shared import energy_rules

#: A rate followed by its window, the form the corpus writes in prose: "10 Mbit/s from 08:00 to
#: 12:00". The canonical ``{HH:MM-HH:MM,NMbps}`` notation is read by :func:`find_segments`; this
#: pattern is the plain-language variant a real request uses.
_PROSE_RATE_FIRST: Final[re.Pattern[str]] = re.compile(
    r"(?P<rate>\d+(?:\.\d+)?)\s*(?:Mbit/s|Mbits?|Mbps)\b[^.\n]{0,24}?"
    r"(?P<start>\d{1,2}:\d{2})(?::\d{2})?\s*(?:~|～|-|–|—|\bto\b|until|至|到)\s*"
    r"(?P<end>\d{1,2}:\d{2})",
    re.IGNORECASE,
)

#: One rate in a plain answer ("lower it to 5Mbps").
_PROSE_RATE: Final[re.Pattern[str]] = re.compile(r"(\d+(?:\.\d+)?)\s*(?:Mbit/s|Mbits?|Mbps)\b", re.IGNORECASE)

#: One clock range in a plain request ("from 08:00 to 18:00").
_ANY_RANGE: Final[re.Pattern[str]] = re.compile(
    r"(\d{1,2}:\d{2})(?::\d{2})?\s*(?:~|～|-|–|—|\bto\b|until|至|到)\s*(\d{1,2}:\d{2})",
    re.IGNORECASE,
)

#: Negotiation phases of the pure mode.
PURE_PHASE_INFORMATION: Final[str] = "information"
PURE_PHASE_TARGET: Final[str] = "target"
#: The transcript's third negotiation kind: the request breaks the outage/rate feasibility rule.
PURE_PHASE_FEASIBILITY: Final[Literal["feasibility"]] = "feasibility"
#: A region the deployment does not serve. The target policy does not own the network inventory,
#: so the handler opens this question itself (the A2A-T precheck does the same check).
PURE_PHASE_REGION: Final[Literal["region"]] = "region"


@dataclass(frozen=True)
class PureFinding:
    """Initial signal that a pure A2A request needs a negotiation."""

    kind: Literal["information", "target", "region", "feasibility"]
    question: str
    proposal: str | None = None


@dataclass(frozen=True)
class PureResolution:
    """Result of evaluating one client answer."""

    kind: Literal["resolved", "retry", "rejected"]
    target: str | None = None
    question: str | None = None
    proposal: str | None = None
    reason: str | None = None


@dataclass
class PureNegotiationState:
    """In-memory state of one pure A2A negotiation, keyed by Task id."""

    task_id: str
    context_id: str
    original_text: str
    kind: str
    round: int
    max_rounds: int
    proposed_target: str | None = None
    resolved_target: str | None = None


class PureTargetPolicy(Protocol):
    """Business policy of a pure A2A target negotiation."""

    def inspect(self, text: str, language: str) -> PureFinding | None:
        """Return a finding when ``text`` needs a negotiation, else ``None``."""

    def resolve(
        self, state: PureNegotiationState, answer: str, language: str
    ) -> PureResolution:
        """Evaluate one client answer and return the next protocol step."""


def parse_target_segments(text: str) -> tuple[TargetSegment, ...]:
    """Extract every target segment of ``text``, in any notation the repository writes."""
    return tuple(find_segments(text))


def parse_prose_segments(text: str) -> tuple[TargetSegment, ...]:
    """Extract the rate-first prose windows of one request, e.g. "10 Mbit/s from 08:00 to 12:00".

    A real request writes its target as sentences, not in the canonical ``{HH:MM-HH:MM,NMbps}``
    notation the task templates use. The reference policy reads both so an overlap or an
    infeasible outage in a plain request is found.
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
    # A single goal ("modify the guaranteed throughput to 10 Mbps") has no window of its own: the
    # one time range the request states (the outage) is the window it applies to, which is the
    # rule the Task-T slot extraction applies to a single/full-period target.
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


def _clock(value: str) -> str:
    """Normalize ``H:MM`` to the canonical ``HH:MM``."""
    hour, _, minute = value.partition(":")
    return f"{int(hour):02d}:{minute}"


def format_target_segments(segments: tuple[TargetSegment, ...], language: str) -> str:
    """Render target segments in the request format of ``language``."""
    return format_segments_for_language(segments, language)


class RegexPureTargetPolicy:
    """Default policy: detect missing/overlapping target segments and validate answers.

    The policy is intentionally free of demo scenario data. The caller supplies the localized
    baseline target used as the proposal for a conflict (and as the expected answer for a missing
    target). The reference-server composition root injects the RAN dataset's target.
    """

    def __init__(self, *, base_targets: Mapping[str, str] | None = None) -> None:
        """Create one policy.

        Args:
            base_targets: localized baseline target strings, keyed by language.
        """
        self._base_targets = dict(base_targets or {})

    def base_target(self, language: str) -> str:
        """Return the localized baseline target, or an empty string when none is configured."""
        return self._base_targets.get(language) or self._base_targets.get("en-US") or ""

    def inspect(self, text: str, language: str) -> PureFinding | None:
        """Return ``information`` for a missing target, ``target``/``feasibility`` for a conflict."""
        segments = parse_target_segments(text) or parse_prose_segments(text)
        if not segments:
            return PureFinding(
                kind="information",
                question=(
                    "The request does not define the time-segmented guaranteed throughput target. "
                    "Please provide it in the form {HH:MM-HH:MM,NMbps}."
                ),
            )
        if has_overlap(segments):
            proposal = self.base_target(language)
            proposal_text = f" I propose: {proposal}." if proposal else ""
            return PureFinding(
                kind="target",
                question=(
                    "The time-segmented guaranteed throughput target has overlapping segments."
                    f"{proposal_text} Do you accept, or propose a non-overlapping target?"
                ),
                proposal=proposal or None,
            )
        hours = energy_rules.outage_duration_hours(text)
        if energy_rules.is_outage_infeasible(hours, [segment.rate_mbps for segment in segments]):
            rate = max(segment.rate_mbps for segment in segments)
            return PureFinding(
                kind=PURE_PHASE_FEASIBILITY,
                question=(
                    f"The requested outage of {hours:g}h with {rate:g}Mbps exceeds the feasibility "
                    f"limit ({energy_rules.FEASIBILITY_OUTAGE_HOURS}h and "
                    f"{energy_rules.FEASIBILITY_RATE_MBPS:g}Mbps). Please lower the guaranteed rate "
                    f"to {energy_rules.FEASIBILITY_RATE_MBPS:g}Mbps or less, or shorten the outage "
                    f"to {energy_rules.FEASIBILITY_OUTAGE_HOURS}h or less."
                ),
            )
        return None

    def resolve(
        self, state: PureNegotiationState, answer: str, language: str
    ) -> PureResolution:
        """Accept a non-overlapping target; retry or reject an unusable answer."""
        if state.kind == PURE_PHASE_FEASIBILITY:
            return self._resolve_feasibility(state, answer, language)
        segments = parse_target_segments(answer)
        if not segments:
            return self._retry_or_reject(
                state,
                "The answer does not contain a time-segmented target in the form "
                "{HH:MM-HH:MM,NMbps}.",
                language,
            )
        if has_overlap(segments):
            return self._retry_or_reject(
                state,
                "The proposed time-segmented target still has overlapping segments.",
                language,
            )
        target = format_target_segments(segments, language)
        if (
            state.kind == PURE_PHASE_TARGET
            and state.proposed_target
            and canonical_target(state.proposed_target, language) != target
        ):
            # A different valid target is a counter-proposal: the server keeps its own proposal
            # until the client accepts it or the round budget is exhausted.
            return self._retry_or_reject(
                state,
                f"The answer differs from the server's proposal ({state.proposed_target}).",
                language,
            )
        return PureResolution(kind="resolved", target=target)

    def _resolve_feasibility(
        self, state: PureNegotiationState, answer: str, language: str
    ) -> PureResolution:
        """Accept a rate at or below the vendor floor, or shortening the outage below the limit.

        The vendor rule is the one the A2A-T gate applies: an outage longer than four hours with a
        rate above 2 Mbps is infeasible. A concession step that stays above 2 Mbps (5 Mbps in the
        corpus ladder) is still infeasible, so the server asks again; the floor ends the exchange.
        """
        hours = energy_rules.outage_duration_hours(answer)
        rates = [float(match.group(1)) for match in _PROSE_RATE.finditer(answer)]
        floor = energy_rules.FEASIBILITY_RATE_MBPS
        if rates and min(rates) <= floor:
            return PureResolution(
                kind="resolved", target=self._rerated_target(state.original_text, min(rates))
            )
        if hours is not None and hours <= energy_rules.FEASIBILITY_OUTAGE_HOURS:
            rate = min(rates) if rates else floor
            return PureResolution(
                kind="resolved", target=self._rerated_target(state.original_text, rate)
            )
        if rates and hours is not None:
            reason = (
                f"The answer still exceeds the feasibility limit "
                f"({hours:g}h with {min(rates):g}Mbps)."
            )
        elif rates:
            reason = f"The answer still exceeds the feasibility limit ({min(rates):g}Mbps)."
        else:
            reason = "The answer states no usable rate or outage window."
        return self._retry_or_reject(state, reason, language)

    @staticmethod
    def _rerated_target(original_text: str, rate: float) -> str:
        """Return the original windows at one conceded rate, in the canonical form."""
        segments = parse_target_segments(original_text) or parse_prose_segments(original_text)
        if not segments:
            return f"{rate:g}Mbps"
        return ", ".join(
            TargetSegment(segment.start, segment.end, rate, segment.raw).canonical()
            for segment in segments
        )

    def _retry_or_reject(
        self, state: PureNegotiationState, reason: str, language: str
    ) -> PureResolution:
        """Return a retry while the round budget allows it, otherwise a rejection."""
        if state.round >= state.max_rounds:
            return PureResolution(
                kind="rejected",
                reason=f"Negotiation did not converge after {state.max_rounds} rounds: {reason}",
            )
        return PureResolution(
            kind="retry",
            question=f"{reason} Please provide the target again.",
            proposal=self.base_target(language) or None,
        )


__all__ = [
    "PURE_PHASE_FEASIBILITY",
    "PURE_PHASE_INFORMATION",
    "PURE_PHASE_REGION",
    "PURE_PHASE_TARGET",
    "PureFinding",
    "PureNegotiationState",
    "PureResolution",
    "PureTargetPolicy",
    "RegexPureTargetPolicy",
    "TargetSegment",
    "canonical_target",
    "format_target_segments",
    "has_overlap",
    "parse_prose_segments",
    "parse_target_segments",
]
