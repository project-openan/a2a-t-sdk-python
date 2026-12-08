"""Normalization and grounding annotations of an automatic pure-A2A answer.

The pure A2A hop has no Negotiation-T metadata: the decision agent's structured answer is rendered
back into one plain-text message. The decision model owns the content; this module only:

* normalizes a value's shape (a comma-joined ``siteList`` becomes a list);
* records why a value has no source in the request, the question or the client decision basis;
* applies the explicit client throughput floor in a policy run (a product contract).

It never removes a model-supplied value because of a grounding heuristic: the tester and the
vendor judge whether the reply is right. A guard false negative must never turn into a missing
negotiation reply.

The caller renders the normalized decision with
:func:`ossagent.negotiation.domain.pure.policy.render_pure_answer`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from data_model.target_grammar import parse_rates
from data_model.models import NegotiationDecision, NegotiationProposeView

from ossagent.negotiation.domain.grounding import (
    normalize,
    server_contains,
    server_entity_values,
    server_target_rates,
)
from ossagent.negotiation.domain.manual_answer import ungrounded_answer_fields
from ossagent.negotiation.domain.policy import ClientPolicy


def _rate_values(text: str) -> list[float]:
    """Return every throughput value stated in one text, in order."""
    return parse_rates(text)


def _non_empty_values(raw: Mapping[str, object] | None) -> dict[str, object]:
    """Return the supplied values that carry content."""
    if not isinstance(raw, Mapping):
        return {}
    return {
        name: value
        for name, value in raw.items()
        if value is not None and not (isinstance(value, str) and not value.strip())
    }


def _sequence_value(name: str, value: object) -> object:
    """Split a comma/and-joined site list so each site grounds independently.

    The decision model often writes ``siteList`` as one comma-joined string while the client
    conditions state it with commas and an ``and``. Grounding the whole string treats it as one
    invented value; each site must be checked on its own.
    """
    if name != "siteList" or not isinstance(value, str):
        return value
    parts = [
        part.strip()
        for part in re.split(r"\s*(?:,|，|\band\b)\s*", value)
        if part.strip()
    ]
    return parts if len(parts) > 1 else value


def _note_ungrounded(
    values: Mapping[str, object],
    *,
    request_text: str,
    propose: NegotiationProposeView,
    basis: str,
    notes: list[str],
) -> None:
    """Append a note for every value no allowed source grounds; keep every value.

    The request, the affirmative proposal and the client decision basis are all legitimate
    sources: a case-level client condition is what the corpus supplies for a missing
    rate/region/RAT. The same pass covers every Task-T field, not only a throughput target.
    """
    if not values:
        return
    allow = (basis,) if basis and basis.strip() else ()
    unsupported = set(ungrounded_answer_fields(request_text, values, allow=allow))
    offered = server_entity_values(propose)
    for name in list(unsupported):
        value = values[name]
        if normalize(value) in offered.get(name, set()) or server_contains(propose, value):
            unsupported.discard(name)
    if "guaranteedThroughputTarget" in unsupported:
        # A target may be grounded by its rates even when its exact notation is new: the request
        # or question states the same rates in a different window notation.
        target_rates = set(parse_rates(str(values.get("guaranteedThroughputTarget") or "")))
        known_rates = (
            set(_rate_values(request_text))
            | set(_rate_values(propose.content))
            | set(_rate_values(basis))
        )
        if target_rates and target_rates <= known_rates:
            unsupported.discard("guaranteedThroughputTarget")
    source = (
        "the request, the question or the client conditions"
        if allow
        else "the request or the question"
    )
    for name in sorted(unsupported):
        notes.append(f"ungrounded {name}={values[name]!r}: {source} does not state it")


def _note_prose_rates(
    counter: str,
    *,
    request_text: str,
    propose: NegotiationProposeView,
    basis: str,
    notes: list[str],
) -> None:
    """Append a note for every rate in a counter prose no allowed source states."""
    rates = set(_rate_values(counter))
    if not rates:
        return
    known = (
        set(_rate_values(request_text))
        | set(_rate_values(propose.content))
        | set(_rate_values(basis))
    )
    for rate in sorted(rates - known):
        notes.append(
            f"ungrounded counter rate {rate:g}Mbps: the request, the question or the client "
            "conditions do not state it"
        )


def _apply_floor(
    values: Mapping[str, object], policy: ClientPolicy, notes: list[str]
) -> dict[str, object]:
    """Remove a target below the explicit client floor (a product contract, not a heuristic)."""
    floor = policy.min_throughput_mbps
    target = values.get("guaranteedThroughputTarget")
    if floor is None or not isinstance(target, str):
        return dict(values)
    target_values = parse_rates(target)
    if not target_values or min(target_values) >= floor:
        return dict(values)
    notes.append(
        f"dropped guaranteedThroughputTarget={target!r}: below the client minimum of "
        f"{floor:g} Mbps"
    )
    return {name: value for name, value in values.items() if name != "guaranteedThroughputTarget"}


def normalize_pure_decision(
    decision: NegotiationDecision,
    *,
    request_text: str,
    propose: NegotiationProposeView,
    policy: ClientPolicy,
    basis: str = "",
    apply_client_policy: bool = True,
) -> tuple[NegotiationDecision, list[str]]:
    """Normalize one pure decision and annotate grounding problems; never suppress a reply.

    Args:
        decision: Automatic decision produced by the decision agent.
        request_text: The operator's original request of this run.
        propose: Proposal view built from the vendor's plain question.
        policy: Acceptance limits of this client.
        basis: Shared principles plus case conditions. A tester agent run hands the agent its own
            ground; a value those layers name is answerable even when the request omits it.
        apply_client_policy: Apply the explicit client throughput floor. A tester agent run passes
            ``False`` so the agent alone decides; grounding is advisory in both modes.

    Returns:
        The normalized decision (never ``None``) and the notes for the trace/log. A note explains
        a value with no allowed source; it never removes the value.
    """
    notes: list[str] = []
    filled = {
        name: _sequence_value(name, value)
        for name, value in _non_empty_values(decision.filled_params).items()
    }
    counter_params = {
        name: _sequence_value(name, value)
        for name, value in _non_empty_values(decision.counter_params).items()
    }
    values = {**counter_params, **filled}
    _note_ungrounded(values, request_text=request_text, propose=propose, basis=basis, notes=notes)

    counter = decision.counter_proposal
    if isinstance(counter, str) and counter.strip():
        _note_prose_rates(
            counter, request_text=request_text, propose=propose, basis=basis, notes=notes
        )
    if decision.action == "counter" and propose.kind == "information" and not values:
        notes.append(
            "prose-only information answer: the decision carries no structured value to verify"
        )
    if (
        decision.action == "accept"
        and propose.kind in ("information", "target")
        and not values
        and not (server_target_rates(propose) or server_entity_values(propose))
    ):
        notes.append(
            "bare accept: the decision states no value for an information or target question"
        )

    if apply_client_policy:
        values = _apply_floor(values, policy, notes)
        floor = policy.min_throughput_mbps
        if isinstance(counter, str) and counter.strip() and floor is not None:
            rates = set(_rate_values(counter))
            if rates and min(rates) < floor:
                notes.append(
                    f"dropped the counter proposal: it goes below the client minimum of "
                    f"{floor:g} Mbps"
                )
                counter = None

    if values:
        # The pure renderer has one text channel: keep every normalized value visible to it.
        filled = dict(values)
        counter_params = dict(values) if decision.action == "counter" else {}
    else:
        filled = {}
        counter_params = {}

    return decision.model_copy(
        update={
            "counter_proposal": counter,
            "filled_params": filled or None,
            "counter_params": counter_params or None,
        }
    ), notes


__all__ = ["normalize_pure_decision"]
