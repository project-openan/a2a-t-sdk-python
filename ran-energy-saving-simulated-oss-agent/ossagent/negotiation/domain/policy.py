"""Deterministic client acceptance policy of an automatic negotiation decision.

The client owns exactly one kind of fact: what it is willing to concede. It does not own network
facts. Region, site and cell names, and whether a goal is achievable, are the server's authority:
the client passes the operator's values through, uses a value the server itself offers, and never
invents, corrects or rejects one on its own.

This module is the deterministic side of that boundary. It runs only for an automatic (live ADK)
decision; a recorded operator answer and a manual/confirm decision are the operator's own, so
neither is filtered. It never calls a model and never sends a message.

The policy answers three questions:

* may the model change an entity value? only when the server proposal offers that exact value, or
  the operator's own parsed intent states it;
* does the agreed plan meet the client's throughput floor?
* may an automatic ``reject``/``abort`` of a feasible alternative be turned into an ``accept``?
  Yes, unless the throughput floor vetoes it: in automatic mode the client accepts the server's
  feasible alternative by default.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from data_model.target_grammar import TargetSegment, find_segments, find_windows, parse_rates
from data_model.models import NegotiationAreaOption, NegotiationDecision, NegotiationProposeView

from ossagent.negotiation.domain.grounding import normalize, present, server_entity_values, server_target_rates

#: Task-T fields the server owns. The model may only restate a value the server itself offers, or
#: a value the operator's own intent already states.
ENTITY_FIELDS: Final[tuple[str, ...]] = ("operationType", "region", "siteList")

#: Task-T fields the client may agree to change as part of a plan.
MUTABLE_FIELDS: Final[tuple[str, ...]] = ("guaranteedThroughputTarget", "backgroundEvent")

#: One ``HH:MM`` clock value.
_CLOCK: Final[re.Pattern[str]] = re.compile(r"([0-9]{1,2}):([0-9]{2})")


@dataclass(frozen=True)
class PolicyOutcome:
    """What the deterministic policy changed in one automatic decision.

    Attributes:
        notes: Human-readable explanation of every change, for the trace and the log.
        dropped_fields: Entity fields the model supplied without a source; the value was removed.
        forced_accept: Whether a model ``reject``/``abort`` was turned into an ``accept``.
    """

    notes: tuple[str, ...] = ()
    dropped_fields: frozenset[str] = frozenset()
    forced_accept: bool = False


@dataclass(frozen=True)
class ClientPolicy:
    """The client-side acceptance limits of one run.

    Attributes:
        min_throughput_mbps: Lowest guaranteed throughput the client accepts without a human;
            ``None`` means no floor. Configured by ``A2AT_SAMPLE_CLIENT_MIN_THROUGHPUT_MBPS``.
    """

    min_throughput_mbps: float | None = None

    @classmethod
    def from_config(cls, config: object) -> ClientPolicy:
        """Build the policy from a :class:`infra.config.SampleConfig` (or any object with the key)."""
        value = getattr(config, "client_min_throughput_mbps", None)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return cls()
        return cls(min_throughput_mbps=float(value))


def apply_automated_decision(
    decision: NegotiationDecision,
    *,
    kind: str,
    propose: NegotiationProposeView,
    baseline: Mapping[str, object],
    intent_fields: Mapping[str, object] | None,
    policy: ClientPolicy,
) -> tuple[NegotiationDecision, PolicyOutcome]:
    """Return the decision the client is allowed to send, plus what the policy changed.

    The input is the model's automatic decision. The function never invents an entity value: an
    entity field the model supplies is kept only when the server proposal offers that exact value
    or the operator's parsed intent already states it; otherwise it is dropped. When the proposal
    offers a structured entity option and the model did not use one, the recommended (or only)
    option is adopted.

    Args:
        decision: Automatic decision produced by the decision agent.
        kind: Negotiation kind of the proposal (``information`` / ``target`` / ``feasibility``).
        propose: Inbound server proposal.
        baseline: Task-T values already accepted by the server (the extraction of the sent prompt).
        intent_fields: Operator-derived business values, when the intent layer ran.
        policy: Acceptance limits of this client.

    Returns:
        The decision to send and a :class:`PolicyOutcome` describing what changed.
    """
    notes: list[str] = []
    dropped: set[str] = set()
    forced_accept = False
    filled = dict(decision.filled_params or {})
    offered = server_entity_values(propose)
    intent = intent_fields or {}

    for field in ENTITY_FIELDS:
        value = filled.get(field)
        if field not in filled or not present(value):
            continue
        if (
            normalize(value) in offered.get(field, set())
            or normalize(value) == normalize(baseline.get(field, ""))
            or normalize(value) == normalize(intent.get(field, ""))
        ):
            continue
        filled.pop(field, None)
        dropped.add(field)
        notes.append(f"dropped {field}={value!r}: neither the server nor the operator states that value")

    for field, options in _structured_entity_options(propose):
        if field in filled and present(filled.get(field)):
            continue
        chosen = _preferred_option(options)
        if chosen is None:
            continue
        filled[field] = chosen
        notes.append(f"adopted the server's {field}={chosen!r}")

    if kind == "feasibility" and decision.action in ("reject", "abort"):
        violation = throughput_floor_violation(propose, policy)
        if violation is None:
            decision = decision.model_copy(
                update={
                    "action": "accept",
                    "rationale": (
                        "Automatic mode accepts the server's feasible alternative: it changes only "
                        "the rate target or time window and stays within the client policy."
                    ),
                    "filled_params": None,
                    "counter_params": None,
                    "counter_proposal": None,
                    "confirmed_intent": None,
                    "feasibility_summary": None,
                }
            )
            forced_accept = True
            notes.append("turned the model's reject of a feasible alternative into an accept")
        else:
            notes.append(f"kept the model's {decision.action}: {violation}")

    if decision.action == "accept" and kind == "feasibility":
        if _chose_window_alternative(filled, baseline):
            # The proposal can offer a rate or a shorter outage. Taking the window means the
            # proposal's rate is the alternative the client did not choose: the rate floor must
            # not veto the accept, and the agreed target must not gain that rate.
            notes.append("the decision took the window alternative; the rate floor does not veto it")
        else:
            violation = throughput_floor_violation(propose, policy)
            if violation is not None:
                notes.append(f"refused the accept: {violation}")
                decision = decision.model_copy(
                    update={
                        "action": "reject",
                        "rationale": violation,
                        "filled_params": None,
                        "confirmed_intent": None,
                        "feasibility_summary": None,
                    }
                )
                filled = {}
            elif not present(filled.get("guaranteedThroughputTarget")):
                agreed = agreed_target_value(propose, baseline)
                if agreed is not None:
                    filled["guaranteedThroughputTarget"] = agreed
                    notes.append(f"derived the agreed target {agreed!r} from the proposal")

    if decision.action == "counter":
        violation = counter_floor_violation(decision, policy)
        if violation is not None:
            notes.append(f"refused the counter: {violation}")
            decision = decision.model_copy(
                update={
                    "action": "reject",
                    "rationale": violation,
                    "filled_params": filled or None,
                    "counter_params": None,
                    "counter_proposal": None,
                }
            )
            filled = {}

    if decision.action == "accept":
        decision = decision.model_copy(update={"filled_params": filled or None})
    return decision, PolicyOutcome(
        notes=tuple(notes),
        dropped_fields=frozenset(dropped),
        forced_accept=forced_accept,
    )


def _chose_window_alternative(
    filled: Mapping[str, object],
    baseline: Mapping[str, object],
) -> bool:
    """Return whether the decision changed the outage window instead of the rate.

    A feasibility proposal may offer a rate or a shorter outage. When the decision takes the
    window, the proposal's rate is the alternative the client did not choose: the rate floor must
    not veto it, and the agreed target must not silently gain the refused rate. A restated,
    unchanged ``backgroundEvent`` is not a choice of the window alternative.
    """
    chosen = filled.get("backgroundEvent")
    if not present(chosen):
        return False
    return normalize(chosen) != normalize(baseline.get("backgroundEvent", ""))


def throughput_floor_violation(
    propose: NegotiationProposeView,
    policy: ClientPolicy,
) -> str | None:
    """Return the reason the server's alternative is below the client floor, else ``None``."""
    floor = policy.min_throughput_mbps
    if floor is None:
        return None
    rates = sorted(server_target_rates(propose))
    if not rates:
        return None
    lowest = min(rates)
    if lowest >= floor:
        return None
    return (
        f"The server's alternative ({lowest:g} Mbps) is below the client's configured minimum "
        f"throughput of {floor:g} Mbps."
    )


def counter_floor_violation(
    decision: NegotiationDecision,
    policy: ClientPolicy,
) -> str | None:
    """Return the reason the counter proposes a rate below the floor, else ``None``."""
    floor = policy.min_throughput_mbps
    if floor is None:
        return None
    texts = [decision.counter_proposal or ""]
    texts.extend(str(value) for value in (decision.counter_params or {}).values())
    rates = [value for text in texts for value in _rate_values(text)]
    if not rates or min(rates) >= floor:
        return None
    return (
        f"The counter proposal ({min(rates):g} Mbps) is below the client's configured minimum "
        f"throughput of {floor:g} Mbps."
    )


def agreed_target_value(
    propose: NegotiationProposeView,
    baseline: Mapping[str, object],
) -> str | None:
    """Return the agreed target the client should carry on a feasibility accept.

    A feasibility proposal states its alternative in prose ("reduce the rate target to 2Mbps").
    The value is applied to the operator's own window, so the accept names a concrete segment
    instead of leaving the vendor to keep the pre-negotiation rate.

    Args:
        propose: Inbound feasibility proposal.
        baseline: Task-T values already accepted by the server.

    Returns:
        A time-segmented target such as ``{08:00-18:00,2Mbps}``, or ``None`` when no concrete rate
        can be derived.
    """
    rates = sorted(server_target_rates(propose))
    if not rates:
        return None
    lowest = min(rates)
    rate_text = f"{lowest:g}Mbps"
    target = baseline.get("guaranteedThroughputTarget")
    segments = find_segments(target)
    if not segments:
        offered = [segment.canonical() for segment in find_segments(propose.content)]
        return ", ".join(offered) if offered else None
    event_windows = _event_windows(baseline.get("backgroundEvent"))
    agreed: list[str] = []
    for segment in segments:
        agreed.extend(_apply_alternative_rate(segment, event_windows, rate_text, lowest))
    return ", ".join(agreed)


def _apply_alternative_rate(
    segment: TargetSegment,
    event_windows: tuple[tuple[str, str], ...],
    rate_text: str,
    offered_rate: float,
) -> list[str]:
    """Return the canonical segments of one window after applying the alternative rate.

    The proposal's alternative covers the outage only. A baseline window that spans past the outage
    is split, so the agreement never claims a rate change for time outside it. A segmented event
    names several windows, and every one of them takes the alternative rate: reading only the first
    would leave the rest of the outage at the rate the server just rejected.
    """
    unchanged = f"{{{segment.start}-{segment.end},{segment.rate_mbps:g}Mbps}}"
    if segment.rate_mbps <= offered_rate:
        # The cap applies only above it; a segment already at or below the offer keeps its rate.
        return [unchanged]
    start, end = segment.start_minutes, segment.end_minutes
    windows = _minutes_windows(event_windows)
    if not windows:
        return [f"{{{segment.start}-{segment.end},{rate_text}}}"]
    if end <= start:
        # A window crossing midnight is left untouched rather than split on the wrong side.
        return [unchanged]
    if not any(event_start < end and event_end > start for event_start, event_end in windows):
        return [unchanged]
    if any(event_start <= start and event_end >= end for event_start, event_end in windows):
        return [f"{{{segment.start}-{segment.end},{rate_text}}}"]
    cuts = {start, end}
    for event_start, event_end in windows:
        if event_end <= start or event_start >= end:
            continue
        cuts.add(max(start, event_start))
        cuts.add(min(end, event_end))
    ordered = sorted(cuts)
    parts: list[str] = []
    for left, right in zip(ordered, ordered[1:]):
        inside = any(
            event_start < right and event_end > left for event_start, event_end in windows
        )
        rate = rate_text if inside else f"{segment.rate_mbps:g}Mbps"
        parts.append(f"{{{_clock(left)}-{_clock(right)},{rate}}}")
    return parts


def _clock(minutes: int) -> str:
    """Return ``HH:MM`` for one minute offset (``24:00`` for the end of the day)."""
    hours, rest = divmod(minutes, 60)
    return f"{hours:02d}:{rest:02d}"


def _structured_entity_options(
    propose: NegotiationProposeView,
) -> list[tuple[str, Sequence[NegotiationAreaOption]]]:
    """Return the entity fields with structured options the proposal offers."""
    options = propose.options
    if options is None or options.field not in ENTITY_FIELDS:
        return []
    values = [option for option in options.options if option.value]
    if not values:
        return []
    return [(options.field, values)]


def _preferred_option(options: Sequence[NegotiationAreaOption]) -> str | None:
    """Return the recommended option, or the only option, of one structured field."""
    recommended = [option.value for option in options if option.recommended]
    if recommended:
        return recommended[0]
    if len(options) == 1:
        return options[0].value
    return None


def _rate_values(text: str) -> list[float]:
    """Return the numeric throughput values of one text."""
    return parse_rates(text)


def _event_windows(value: object) -> tuple[tuple[str, str], ...]:
    """Return every ``HH:MM-HH:MM`` window named by a background event."""
    return find_windows(value)


def _minutes(clock: str) -> int:
    """Return one ``HH:MM`` clock value in minutes."""
    match = _CLOCK.fullmatch(clock.strip())
    if match is None:  # pragma: no cover - callers only pass regex-extracted clocks
        return 0
    return int(match.group(1)) * 60 + int(match.group(2))


def _minutes_windows(
    windows: tuple[tuple[str, str], ...],
) -> list[tuple[int, int]]:
    """Return the event windows in minutes, dropping the degenerate ones."""
    resolved: list[tuple[int, int]] = []
    for start, end in windows:
        start_minutes, end_minutes = _minutes(start), _minutes(end)
        if end_minutes > start_minutes:
            resolved.append((start_minutes, end_minutes))
    return resolved


__all__ = [
    "ClientPolicy",
    "ENTITY_FIELDS",
    "MUTABLE_FIELDS",
    "PolicyOutcome",
    "agreed_target_value",
    "apply_automated_decision",
    "counter_floor_violation",
    "throughput_floor_violation",
]
