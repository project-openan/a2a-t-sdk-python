"""Tests of the demo Task-T precheck seam."""

from __future__ import annotations

from a2a_t.core.validation_pipeline import FilledParamData
from protocol.negotiation_kind import NegotiationKind
from shared.task_schema import TASK_PARAM_SCHEMA
from testing.mock_ran_agent.task_t_precheck import RanDataTaskTPrecheck, _deterministic_negotiation_kind

#: A rendered Task-T prompt repeats the rate target in Task Description and Task Context.
_REPEATED_TARGET_PROMPT = (
    "## Task Description\n"
    "Based on Region A and the time-segmented rate guarantee goal "
    "{00:00~17:30,10Mbps}, {17:30~23:00,20Mbps}, {23:00~24:00,10Mbps}, "
    "output a wireless network energy saving plan.\n\n"
    "## Task Context\n"
    "Time-segmented rate guarantee goal: "
    "{00:00~17:30,10Mbps}, {17:30~23:00,20Mbps}, {23:00~24:00,10Mbps}."
)


def _filled(**data: object) -> FilledParamData:
    """Build the semantic-validation result of one extracted Task-T."""
    return FilledParamData(data=dict(data))


def test_missing_required_fields_open_an_information_negotiation() -> None:
    finding = RanDataTaskTPrecheck()(
        _filled(operationType="Create", region=None),
        TASK_PARAM_SCHEMA,
    )

    assert finding is not None
    assert finding.kind is NegotiationKind.INFORMATION
    assert finding.missing_items == ("region",)


def test_a_missing_rate_is_not_a_missing_required_field() -> None:
    """The vendor treats an empty target list as its default non-disruptive mode."""
    finding = RanDataTaskTPrecheck()(
        _filled(operationType="Create", region="Region A"),
        TASK_PARAM_SCHEMA,
    )

    assert finding is None


def test_the_same_rate_may_cover_an_hour_twice() -> None:
    """Only windows with different rates conflict; a same-rate repeat is harmless."""
    kind = _deterministic_negotiation_kind(
        {
            "guaranteedThroughputTarget": (
                "{00:00~07:00,10Mbps}, {06:00~09:00,10Mbps}"
            )
        }
    )

    assert kind is None


def test_an_outage_at_or_below_four_hours_is_feasible() -> None:
    """The vendor's limit is strict: exactly four hours does not trigger a negotiation."""
    kind = _deterministic_negotiation_kind(
        {
            "guaranteedThroughputTarget": "{03:00~07:00,10Mbps}",
            "backgroundEvent": "power outage from 03:00 to 07:00",
        }
    )

    assert kind is None


def test_an_outage_at_or_below_two_mbps_is_feasible() -> None:
    """The other half of the vendor rule: a long outage at 2 Mbps is acceptable."""
    kind = _deterministic_negotiation_kind(
        {
            "guaranteedThroughputTarget": "{00:00~18:00,2Mbps}",
            "backgroundEvent": "power outage from 00:00 to 18:00",
        }
    )

    assert kind is None


def test_overlapping_target_segments_open_a_target_negotiation() -> None:
    finding = RanDataTaskTPrecheck()(
        _filled(
            operationType="Create",
            region="Region A",
            guaranteedThroughputTarget="{00:00~07:00,2Mbps}, {06:00~17:30,10Mbps}",
        ),
        TASK_PARAM_SCHEMA,
    )

    assert finding is not None
    assert finding.kind is NegotiationKind.TARGET


def test_an_impossible_outage_guarantee_opens_a_feasibility_negotiation() -> None:
    finding = RanDataTaskTPrecheck()(
        _filled(
            operationType="Create",
            region="Region A",
            guaranteedThroughputTarget="{00:00~07:00,10Mbps}",
            backgroundEvent="power outage 00:00~18:00",
        ),
        TASK_PARAM_SCHEMA,
    )

    assert finding is not None
    assert finding.kind is NegotiationKind.FEASIBILITY


def test_an_unknown_area_opens_an_information_negotiation() -> None:
    finding = RanDataTaskTPrecheck()(
        _filled(
            operationType="Create",
            region="Region Z",
            guaranteedThroughputTarget="{00:00~07:00,2Mbps}, {07:00~23:00,20Mbps}",
        ),
        TASK_PARAM_SCHEMA,
    )

    assert finding is not None
    assert finding.kind is NegotiationKind.INFORMATION
    assert finding.missing_items == ("region",)
    assert "Region Z" in finding.proposal_text
    assert "Region A" in finding.proposal_text
    assert "Region B" in finding.proposal_text
    assert finding.options is not None
    options = finding.options["options"]
    assert [option["value"] for option in options] == [
        "Region A",
        "Region B",
    ]


def test_the_precheck_offers_the_configured_region_as_a_candidate() -> None:
    """A served region that is not in the demo catalog is still an option for the client."""
    finding = RanDataTaskTPrecheck(served_region="A2ATestRegion")(
        _filled(
            operationType="Create",
            region="A2ATestRegion3",
            guaranteedThroughputTarget="{00:00~07:00,2Mbps}",
        ),
        TASK_PARAM_SCHEMA,
    )

    assert finding is not None
    assert finding.kind is NegotiationKind.INFORMATION
    assert "Served areas: A2ATestRegion;" in finding.proposal_text
    assert finding.options is not None
    assert [option["value"] for option in finding.options["options"]][0] == "A2ATestRegion"


def test_an_alias_is_not_an_unknown_area() -> None:
    finding = RanDataTaskTPrecheck()(
        _filled(
            operationType="Create",
            region="Region A",
            guaranteedThroughputTarget="{00:00~07:00,2Mbps}",
        ),
        TASK_PARAM_SCHEMA,
    )

    assert finding is None


def test_a_near_miss_area_recommends_one_candidate() -> None:
    finding = RanDataTaskTPrecheck()(
        _filled(
            operationType="Create",
            region="Region A Admin Commitee",
            guaranteedThroughputTarget="{00:00~07:00,2Mbps}",
        ),
        TASK_PARAM_SCHEMA,
    )

    assert finding is not None
    assert "Closest match: Region A" in finding.proposal_text
    assert finding.options is not None
    options = finding.options["options"]
    assert [option["recommended"] for option in options] == [True, False]


def test_a_target_repeated_by_the_rendered_prompt_is_not_an_overlap() -> None:
    """Task Description and Task Context both carry the target; the duplicate is not a conflict."""
    finding = RanDataTaskTPrecheck()(
        _filled(
            operationType="Create",
            region="Region A",
            guaranteedThroughputTarget=(
                "{00:00~17:30,10Mbps}, {17:30~23:00,20Mbps}, {23:00~24:00,10Mbps}"
            ),
        ),
        TASK_PARAM_SCHEMA,
        prompt=_REPEATED_TARGET_PROMPT,
    )

    assert finding is None


def test_a_repeated_segment_is_deduplicated_before_the_overlap_check() -> None:
    """The same segment twice is one segment, not two overlapping ones."""
    kind = _deterministic_negotiation_kind(
        {"guaranteedThroughputTarget": _REPEATED_TARGET_PROMPT}
    )

    assert kind is None


def test_a_valid_task_needs_no_negotiation() -> None:
    finding = RanDataTaskTPrecheck()(
        _filled(
            operationType="Create",
            region="Region A",
            guaranteedThroughputTarget="{00:00~07:00,2Mbps}, {07:00~17:30,10Mbps}",
        ),
        TASK_PARAM_SCHEMA,
    )

    assert finding is None


def test_the_vendor_target_notation_drives_the_conflict_check() -> None:
    """A colon-form target with overlapping windows and different rates is a TARGET conflict."""
    kind = _deterministic_negotiation_kind(
        {"guaranteedThroughputTarget": "{00:00-08:00: 5Mbps}, {07:00~09:00,10Mbps}"}
    )

    assert kind is NegotiationKind.TARGET


def test_an_mbit_s_target_is_still_read_by_the_precheck() -> None:
    """The operator corpus writes Mbit/s; the precheck must not treat that target as absent."""
    kind = _deterministic_negotiation_kind(
        {"guaranteedThroughputTarget": "{08:00~12:00,10Mbit/s}, {11:00~18:00,5Mbit/s}"}
    )

    assert kind is NegotiationKind.TARGET


#: The case 29 shape: two site lists name different rates for the same outage window.
_CROSS_SITE_PROMPT = (
    "## Task Context\n"
    '- Site list 1: ["LTE_RF_1039"], Time-segmented rate guarantee target: '
    "{08:00-18:00, 15Mbps}, Background event: power outage from 08:00 to 18:00.\n"
    '- Site list 2: ["NRDT_Peru_102_63_21_15"], Time-segmented rate guarantee target: '
    "{08:00-18:00, 2Mbps}, Background event: power outage from 08:00 to 18:00.\n"
)


def test_cross_site_overlapping_windows_are_not_a_target_conflict() -> None:
    """Different sites may carry different rates for the same window; the vendor rule is by site."""
    finding = RanDataTaskTPrecheck()(
        _filled(
            operationType="Modify",
            region="A2ATestRegion",
            guaranteedThroughputTarget="{08:00-18:00,15Mbps}, {08:00-18:00,2Mbps}",
            backgroundEvent="power outage from 08:00 to 18:00",
        ),
        TASK_PARAM_SCHEMA,
        prompt=_CROSS_SITE_PROMPT,
    )

    assert finding is not None
    assert finding.kind is NegotiationKind.FEASIBILITY


def test_overlapping_windows_within_one_site_still_open_a_target_negotiation() -> None:
    """The site scope must not hide a real overlap inside one site entry."""
    prompt = (
        "## Task Context\n"
        '- Site list 1: ["LTE_RF_1039"], Time-segmented rate guarantee target: '
        "{08:00-12:00, 10Mbps}, {10:00-18:00, 5Mbps}, "
        "Background event: power outage from 08:00 to 10:00.\n"
    )

    finding = RanDataTaskTPrecheck()(
        _filled(
            operationType="Modify",
            region="Region A",
            guaranteedThroughputTarget="{08:00-12:00,10Mbps}, {10:00-18:00,5Mbps}",
            backgroundEvent="power outage from 08:00 to 10:00",
        ),
        TASK_PARAM_SCHEMA,
        prompt=prompt,
    )

    assert finding is not None
    assert finding.kind is NegotiationKind.TARGET


def test_the_chinese_site_labels_scope_the_overlap_check() -> None:
    prompt = (
        "## 任务上下文\n"
        '- 站点列表 1：["LTE_RF_1039"]，分时段速率保障目标：{08:00-18:00, 15Mbps}，'
        "背景事件：08:00 至 18:00 停电。\n"
        '- 站点列表 2：["NRDT_Peru_102_63_21_15"]，分时段速率保障目标：{08:00-18:00, 2Mbps}，'
        "背景事件：08:00 至 18:00 停电。\n"
    )

    kind = _deterministic_negotiation_kind(
        {
            "guaranteedThroughputTarget": "{08:00-18:00,15Mbps}, {08:00-18:00,2Mbps}",
            "backgroundEvent": "08:00 至 18:00 停电",
        },
        prompt=prompt,
    )

    assert kind is NegotiationKind.FEASIBILITY


def test_the_configured_region_is_accepted_as_served() -> None:
    """A corpus request names A2ATestRegion; the local server must serve its configured region."""
    precheck = RanDataTaskTPrecheck(served_region="A2ATestRegion")

    finding = precheck(_filled(operationType="Create", region="A2ATestRegion"), TASK_PARAM_SCHEMA)

    assert finding is None


def test_an_unserved_region_still_opens_the_area_negotiation() -> None:
    precheck = RanDataTaskTPrecheck(served_region="A2ATestRegion")

    finding = precheck(_filled(operationType="Create", region="SomeOtherRegion"), TASK_PARAM_SCHEMA)

    assert finding is not None
    assert finding.kind is NegotiationKind.INFORMATION
    assert finding.missing_items == ("region",)
