"""Deterministic grounding checks of an automatic negotiation decision."""

from __future__ import annotations

from ossagent.negotiation.domain.grounding import (
    find_ungrounded,
    grounding_reask_text,
    server_alternative_rates,
    server_target_rates,
)
from data_model.models import NegotiationAreaOption, NegotiationOptions, NegotiationProposeView

_TARGET = "{00:00~07:00,2Mbps}, {07:00~23:00,20Mbps}, {23:00~24:00,2Mbps}"
_BASELINE = {
    "operationType": "Create",
    "region": "Songshanhu Administration Committee",
    "guaranteedThroughputTarget": _TARGET,
}


def _propose(content: str, *, options: NegotiationOptions | None = None) -> NegotiationProposeView:
    return NegotiationProposeView(
        negotiation_id="negotiation-1",
        kind="information",
        round=1,
        max_rounds=3,
        content=content,
        context_id="context-1",
        options=options,
    )


def _fields(**overrides: object) -> list[str]:
    filled = dict(_BASELINE)
    filled.update(overrides)
    return [
        item.field
        for item in find_ungrounded(
            filled,
            baseline=_BASELINE,
            intent=_BASELINE,
            propose=_propose("Region 'Songshanhu Administration Committee' is not recognized."),
        )
    ]


def test_an_unknown_operator_region_is_not_replaced_by_a_model_value() -> None:
    """The reported run: the server rejected the region and offered no replacement."""
    ungrounded = _fields(region="A2ATestRegion")

    assert ungrounded == ["region"]


def test_a_case_condition_grounds_a_region() -> None:
    """The case's own client conditions are a legitimate decision source."""
    ungrounded = find_ungrounded(
        {**_BASELINE, "region": "A2ATestRegion"},
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=_propose("Region 'Songshanhu Administration Committee' is not recognized."),
        basis="The only valid test region is A2ATestRegion.",
    )

    assert ungrounded == []


def test_a_case_condition_grounds_a_recommended_rate() -> None:
    filled = {**_BASELINE, "guaranteedThroughputTarget": "{00:00~07:00,2Mbps}"}
    ungrounded = find_ungrounded(
        filled,
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=_propose("Reduce the target to 2Mbps for the outage."),
        basis="During the outage 2Mbps is acceptable.",
    )

    assert ungrounded == []


def test_an_unchanged_operator_value_is_grounded() -> None:
    assert _fields() == []


def test_a_server_option_grounds_a_region() -> None:
    propose = _propose(
        "Region 'Songshanhu Administration Committee' is not recognized.",
        options=NegotiationOptions(
            field="region",
            requested="Songshanhu Administration Committee",
            options=[NegotiationAreaOption(value="A2ATestRegion")],
        ),
    )
    ungrounded = find_ungrounded(
        {**_BASELINE, "region": "A2ATestRegion"},
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=propose,
    )

    assert ungrounded == []


def test_affirmative_server_content_grounds_a_region() -> None:
    ungrounded = find_ungrounded(
        {**_BASELINE, "region": "A2ATestRegion"},
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=_propose("Available test region: A2ATestRegion."),
    )

    assert ungrounded == []


def test_a_rejected_value_in_negative_context_is_not_grounding() -> None:
    ungrounded = find_ungrounded(
        {**_BASELINE, "region": "A2ATestRegion"},
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=_propose("Region 'A2ATestRegion' is not recognized."),
    )

    assert [item.field for item in ungrounded] == ["region"]


def test_a_changed_operation_type_is_never_grounded_by_prose() -> None:
    ungrounded = find_ungrounded(
        {**_BASELINE, "operationType": "Modify"},
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=_propose("Create a task for A2ATestRegion."),
    )

    assert [item.field for item in ungrounded] == ["operationType"]


def test_target_segments_are_checked_one_by_one() -> None:
    propose = _propose(
        "Corrected target: {00:00~10:00,5Mbps}, {10:00~24:00,5Mbps}.",
    )
    ungrounded = find_ungrounded(
        {**_BASELINE, "guaranteedThroughputTarget": "{00:00~10:00,5Mbps}, {10:00~24:00,9Mbps}"},
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=propose,
    )

    assert [item.field for item in ungrounded] == ["guaranteedThroughputTarget"]


def test_a_site_level_filled_without_an_entity_change_is_grounded() -> None:
    """The reported failure: siteList/backgroundEvent plus the agreed rate, no region/operationType.

    Those fields were already accepted by the server in the initial Task-T; a negotiation that
    only changes the rate must not re-report them as missing.
    """
    filled = {
        "siteList": '["LTE_RF_1039","NRDT_Peru_102_63_21_15"]',
        "backgroundEvent": "power outage from 08:00 to 18:00",
        "guaranteedThroughputTarget": "{08:00~18:00,2Mbps}",
    }
    ungrounded = find_ungrounded(
        filled,
        baseline=filled,
        intent={},
        propose=_propose("Reduce rate target to 2Mbps or less for the outage period.", options=None),
    )

    assert ungrounded == []


def test_an_area_level_request_may_omit_the_rate_target() -> None:
    """Area-level requests may omit the rate; the server runs the no-disruption default."""
    filled = {"operationType": "Create", "region": "Region A"}
    ungrounded = find_ungrounded(
        filled,
        baseline=filled,
        intent=filled,
        propose=_propose("Region 'Region A' is not recognized."),
    )

    assert ungrounded == []


def test_reask_text_names_the_fields_and_server_options() -> None:
    propose = _propose(
        "Region 'Songshanhu Administration Committee' is not recognized.",
        options=NegotiationOptions(
            field="region",
            options=[NegotiationAreaOption(value="A2ATestRegion")],
        ),
    )
    ungrounded = find_ungrounded(
        {**_BASELINE, "region": "OtherRegion"},
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=propose,
    )

    text = grounding_reask_text(propose, ungrounded)

    assert "region=OtherRegion" in text
    assert "Server options for region: A2ATestRegion." in text
    assert "Do not invent a value" in text


def test_a_rate_the_proposal_declares_infeasible_is_not_offered() -> None:
    """The rejected pre-negotiation rate must not count as the server's alternative."""
    propose = _propose(
        "Infeasible Evaluation: the original request requires a rate guarantee target of 10Mbps "
        "during the 08:00-18:00 period, which is infeasible. Proposal: reduce the power outage "
        "duration to 4 hours or less."
    )

    assert server_target_rates(propose) == set()


def test_a_canonicalized_target_matches_a_vendor_notation_baseline() -> None:
    """The accept normalizes the target; grounding must not read that as a changed value."""
    baseline = {**_BASELINE, "guaranteedThroughputTarget": "{08:00-18:00: 10Mbps}"}
    filled = {**_BASELINE, "guaranteedThroughputTarget": "{08:00~18:00,10Mbps}"}

    ungrounded = find_ungrounded(
        filled,
        baseline=baseline,
        intent=_BASELINE,
        propose=_propose("Reduce rate target to 2Mbps or less."),
    )

    assert ungrounded == []


def test_a_vendor_notation_target_is_grounded() -> None:
    """The Task-T the vendor receives writes ``{08:00-18:00: 10Mbps}``; grounding must read it."""
    propose = _propose("Reduce the throughput target from 10Mbps to 2Mbps for the outage period.")
    filled = {**_BASELINE, "guaranteedThroughputTarget": "{08:00-18:00: 2Mbps}"}

    ungrounded = find_ungrounded(
        filled,
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=propose,
    )

    assert ungrounded == []


def test_a_prose_feasibility_target_grounds_the_accepted_segment() -> None:
    """A feasibility proposal states its revised rate in prose, not in segment notation."""
    propose = _propose("Reduce the throughput target from 10Mbps to 2Mbps for the outage period.")
    filled = {**_BASELINE, "guaranteedThroughputTarget": "{08:00~18:00,2Mbps}"}

    ungrounded = find_ungrounded(
        filled,
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=propose,
    )

    assert ungrounded == []


def test_a_proposal_written_in_mbit_per_second_grounds_a_mbps_target() -> None:
    """The model repeats the request's ``Mbit/s``; it is the same rate as the target's ``Mbps``."""
    propose = _propose(
        "Reduce the throughput target from 10Mbit/s to 2Mbit/s for the outage period."
    )
    filled = {**_BASELINE, "guaranteedThroughputTarget": "{08:00~18:00,2Mbps}"}

    ungrounded = find_ungrounded(
        filled,
        baseline=_BASELINE,
        intent=_BASELINE,
        propose=propose,
    )

    assert ungrounded == []


#: The real EMS reply of blue-zone case 28 R2: it restates the client's corrected target.
_CASE_28_R2 = (
    "Not feasible, please confirm.\n"
    "The task is to modify the guaranteed bandwidth for LTE_RF_1039 and "
    "NRDT_Peru_102_63_21_15 in A2ATestRegion during a power outage scenario (08:00–18:00).\n"
    "Current targets:\n"
    "- 10 Mbps from 08:00 to 11:00\n"
    "- 5 Mbps from 11:00 to 18:00\n"
    "Please confirm whether you still want to proceed with these targets, or provide adjusted "
    "rates/time ranges that are feasible."
)

#: The real EMS reply of blue-zone case 30 R1: it restates the requested rate.
_CASE_30_R1 = (
    "Not feasible, please confirm. The task is to modify the guaranteed bandwidth for "
    "LTE_RF_1039 and NRDT_Peru_102_63_21_15 in A2ATestRegion during a power outage scenario. "
    "The current rate target is 15 Mbps during 08:00-10:00 and 15 Mbps during 15:00-18:00. "
    "Please provide the rate and time range in HH:MM-HH:MM format that you would like to use."
)


def test_a_reply_that_restates_the_current_targets_offers_no_rate() -> None:
    """Blue-zone case 28 R2: ``Current targets`` bullets are the client's own value, not an offer."""
    assert server_target_rates(_propose(_CASE_28_R2)) == set()


def test_a_reply_that_restates_the_current_rate_offers_no_rate() -> None:
    """Blue-zone case 30 R1: ``current rate target is 15 Mbps`` is an echo, not an alternative."""
    assert server_target_rates(_propose(_CASE_30_R1)) == set()


def test_an_echo_followed_by_a_real_offer_keeps_the_offered_rate() -> None:
    """A sentence that states the echo and then offers an alternative must keep the offer."""
    propose = _propose(
        "Your current target is 10Mbps; we can support 2Mbps for the outage period."
    )

    assert server_target_rates(propose) == {2.0}


#: The real EMS reply of yellow-zone case 28 R2 (2026-12-17): it rejects the corrected target
#: and lists the client's own proposed rates under a ``Current setup`` block.
_CASE_28_R2_PROPOSED_RATES = (
    "Not feasible, please confirm. The requested values need a small adjustment before this task "
    "can continue.\n\n"
    "Task: Modify energy-saving settings for LTE_RF_1039 and NRDT_Peru_102_63_21_15 in "
    "A2ATestRegion during a power outage from 08:00 to 18:00.\n\n"
    "Current setup:\n"
    "- Sites: LTE_RF_1039, NRDT_Peru_102_63_21_15\n"
    "- Scenario: Power outage (08:00–18:00)\n"
    "- Proposed rates:\n"
    "  - 10 Mbps from 08:00–12:00\n"
    "  - 5 Mbps from 12:00–18:00\n\n"
    "Please provide the corrected rate and time range in the format:\n"
    "- Rate: <rate in Mbps>\n"
    "- Time range: <HH:MM–HH:MM>\n\n"
    "I will merge your values, re-validate, and submit the task once it passes."
)


def test_a_current_setup_proposed_rates_block_is_an_echo_not_an_offer() -> None:
    """Yellow-zone case 28 R2: ``Current setup / Proposed rates`` restates the client target."""
    assert server_target_rates(_propose(_CASE_28_R2_PROPOSED_RATES)) == set()


def test_alternative_rates_ignore_an_echo_equal_to_the_clients_current_rates() -> None:
    propose = _propose(
        "Not feasible, please confirm. Proposed rates: - 10 Mbps from 08:00–12:00\n"
        "- 5 Mbps from 12:00–18:00"
    )

    assert server_target_rates(propose) == {10.0, 5.0}
    assert server_alternative_rates(propose, client_rates={10.0, 5.0}) == set()


def test_alternative_rates_keep_a_rate_the_client_did_not_propose() -> None:
    propose = _propose("Not feasible, please confirm. Proposed rates: - 2 Mbps from 08:00–18:00")

    assert server_alternative_rates(propose, client_rates={10.0, 5.0}) == {2.0}
