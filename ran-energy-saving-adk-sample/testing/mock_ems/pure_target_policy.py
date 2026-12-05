"""Business policy of a pure A2A target negotiation, shared by the client and the server.

The pure A2A hop has no A2A-T extension: a missing or overlapping target is resolved through plain
``INPUT_REQUIRED`` questions. This module owns the target grammar policy; the server's Task
lifecycle lives in :mod:`testing.mock_ems.pure_a2a`.
"""

from __future__ import annotations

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

#: Negotiation phases of the pure mode.
PURE_PHASE_INFORMATION: Final[str] = "information"
PURE_PHASE_TARGET: Final[str] = "target"
#: A region the deployment does not serve. The target policy does not own the network inventory,
#: so the handler opens this question itself (the A2A-T precheck does the same check).
PURE_PHASE_REGION: Final[Literal["region"]] = "region"


@dataclass(frozen=True)
class PureFinding:
    """Initial signal that a pure A2A request needs a negotiation."""

    kind: Literal["information", "target", "region"]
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
        """Return ``information`` for a missing target, ``target`` for overlapping segments."""
        segments = parse_target_segments(text)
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
        return None

    def resolve(
        self, state: PureNegotiationState, answer: str, language: str
    ) -> PureResolution:
        """Accept a non-overlapping target; retry or reject an unusable answer."""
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
    "parse_target_segments",
]
