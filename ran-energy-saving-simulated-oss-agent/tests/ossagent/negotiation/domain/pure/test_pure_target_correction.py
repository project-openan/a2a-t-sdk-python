"""Deterministic correction of overlapping time-segmented pure-A2A targets."""

from __future__ import annotations

from ossagent.negotiation.domain.pure.target_correction import plan_overlap_correction

CASE_28_REQUEST = (
    "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone experienced a "
    "power outage from 08:00 to 18:00 on the second day, the guaranteed bandwidth for "
    "LTE_RF_1039 and NRDT_Peru_102_63_21_15 needs to be modified to 10 Mbit/s from 08:00 to "
    "12:00 and 5 Mbit/s from 11:00 to 18:00."
)
CASE_88_REQUEST = CASE_28_REQUEST.replace("from 11:00 to 18:00", "from 10:00 to 18:00")
CASE_89_REQUEST = CASE_28_REQUEST.replace("from 11:00 to 18:00", "from 09:00 to 18:00")


def test_an_overlap_is_split_at_the_earlier_windows_end() -> None:
    correction = plan_overlap_correction(CASE_28_REQUEST)

    assert correction is not None
    assert correction.text == (
        "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps."
    )


def test_the_same_split_rule_covers_case_88_and_case_89() -> None:
    for request in (CASE_88_REQUEST, CASE_89_REQUEST):
        correction = plan_overlap_correction(request)

        assert correction is not None
        assert correction.text == (
            "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps."
        )


def test_non_overlapping_targets_are_not_rewritten() -> None:
    request = (
        "The guaranteed bandwidth needs to be modified to 10 Mbit/s from 08:00 to 12:00 and "
        "5 Mbit/s from 12:00 to 18:00."
    )

    assert plan_overlap_correction(request) is None


def test_a_request_with_no_target_windows_has_no_correction() -> None:
    assert plan_overlap_correction("Create an energy saving task in A2ATestRegion.") is None
