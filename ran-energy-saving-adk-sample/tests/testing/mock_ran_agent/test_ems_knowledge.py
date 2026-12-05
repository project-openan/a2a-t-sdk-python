"""Shared simulated-EMS knowledge used by both the A2A-T gate and the pure A2A agent.

The two protocol adapters share the dataset and the business rules, not the Task-T template's
glossary. These tests pin the knowledge layer's facts and findings; the protocol tests then only
check how a conclusion is expressed (Negotiation-T vs standard A2A INPUT_REQUIRED).
"""

from __future__ import annotations

from a2a_t.core.validation_pipeline import FilledParamData
from protocol.negotiation_kind import NegotiationKind
from shared.task_schema import TASK_PARAM_SCHEMA
from testing.mock_ran_agent.ems_knowledge import (
    build_knowledge_catalog,
    check_request_facts,
    parse_request_facts,
)
from testing.mock_ran_agent.task_t_precheck import RanDataTaskTPrecheck

_CASE_1 = (
    "Implement energy-saving in A2ATestRegion region, the time range is from 00:00 to 22:00. "
    "Ensuring user experience for 720p video."
)


def test_case_1_needs_the_rate_the_a2a_t_glossary_would_supply() -> None:
    """The A2A-T Task-T template maps "720p" to 2 Mbps; the pure A2A agent has no glossary, so it
    has to ask the operator for the guaranteed rate."""
    facts = parse_request_facts(_CASE_1)

    assert facts.operation == "Create"
    assert facts.region == "A2ATestRegion"
    assert facts.targets == ()
    assert [
        finding.kind for finding in check_request_facts(facts, served_region="A2ATestRegion")
    ] == ["information"]


def test_a_template_phrase_without_a_rate_is_not_a_target() -> None:
    """Words the A2A-T slot schema understands ("DL rate floor", "guaranteed throughput") do not
    make a target for an agent that has no such schema: the rate itself is still missing."""
    facts = parse_request_facts("Set the DL rate floor to 10.")

    assert facts.targets == ()
    assert [finding.kind for finding in check_request_facts(facts)] == ["information"]


def test_a_past_tense_modify_verb_is_still_modify() -> None:
    facts = parse_request_facts(
        "The guaranteed bandwidth needs to be modified to {08:00-18:00,10Mbps}."
    )

    assert facts.operation == "Modify"


def test_a_numeric_segment_is_extracted_as_is() -> None:
    facts = parse_request_facts(
        "Create an energy saving task for Region A with target {08:00-12:00,10Mbps}."
    )

    assert facts.region == "Region A"
    assert [(target.start, target.end, target.rate_mbps) for target in facts.targets] == [
        ("08:00", "12:00", 10.0)
    ]
    assert check_request_facts(facts) == []


def test_rate_first_prose_does_not_invent_a_segment_from_the_next_rate() -> None:
    """A comma before the next rate must not attach that rate to the preceding window."""
    facts = parse_request_facts(
        "Create an energy saving task for A2ATestRegion: guarantee 2Mbps from 00:00 to 07:00, "
        "10Mbps from 07:00 to 18:00 and 20Mbps from 18:00 to 24:00."
    )

    assert [
        (target.start, target.end, target.rate_mbps) for target in facts.targets
    ] == [
        ("00:00", "07:00", 2.0),
        ("07:00", "18:00", 10.0),
        ("18:00", "24:00", 20.0),
    ]
    assert check_request_facts(facts, served_region="A2ATestRegion") == []


def test_a_request_without_a_target_asks_for_one() -> None:
    findings = check_request_facts(
        parse_request_facts("Create an energy saving task for Region A."),
    )

    assert [finding.kind for finding in findings] == ["information"]


def test_overlapping_numeric_targets_open_a_target_negotiation() -> None:
    findings = check_request_facts(
        parse_request_facts(
            "Create a task for Region A with target {08:00-12:00,10Mbps} and "
            "{10:00-18:00,5Mbps}."
        ),
    )

    assert [finding.kind for finding in findings] == ["target"]


def test_an_outage_beyond_the_feasibility_limit_opens_a_feasibility_negotiation() -> None:
    findings = check_request_facts(
        parse_request_facts(
            "Modify the plan for Site A in Region A. Power outage from 08:00 to 18:00; "
            "keep the guaranteed rate at 10Mbps."
        ),
    )

    assert [finding.kind for finding in findings] == ["feasibility"]


def test_an_unserved_region_opens_a_region_question() -> None:
    findings = check_request_facts(
        parse_request_facts(
            "Create a task for Region Z with target {00:00-06:00,2Mbps}."
        ),
        served_region="A2ATestRegion",
    )

    assert [finding.kind for finding in findings] == ["region"]


def test_an_unserved_region_question_offers_the_configured_region() -> None:
    findings = check_request_facts(
        parse_request_facts(
            "Create a task for A2ATestRegion3 with target {00:00-06:00,2Mbps}."
        ),
        served_region="A2ATestRegion",
    )

    assert [finding.kind for finding in findings] == ["region"]
    assert "Served areas: A2ATestRegion;" in findings[0].question


def test_the_catalog_carries_the_dataset_but_not_the_a2a_t_glossary() -> None:
    """The prompt catalog is the EMS data and rules; the Task-T terminology stays A2A-T-only."""
    catalog = build_knowledge_catalog()

    assert "cell-001" in catalog
    assert "00:00-06:00" in catalog
    assert "4 hours" in catalog or "4h" in catalog
    assert "720p" not in catalog


def _precheck(**data: object):
    """Run the A2A-T precheck over one structured Task-T."""
    return RanDataTaskTPrecheck(served_region="A2ATestRegion")(
        FilledParamData(data=dict(data)),
        TASK_PARAM_SCHEMA,
    )


def test_case_1_differs_between_the_protocol_paths() -> None:
    """The intended difference: the A2A-T template supplies the 720p mapping (no negotiation),
    while the pure A2A agent has to ask for the rate (one round)."""
    assert [
        finding.kind
        for finding in check_request_facts(
            parse_request_facts(_CASE_1), served_region="A2ATestRegion"
        )
    ] == ["information"]
    assert (
        _precheck(
            operationType="Create",
            region="A2ATestRegion",
            guaranteedThroughputTarget="{00:00-22:00, Ensuring user experience for 720p video.}",
        )
        is None
    )


def test_an_overlap_has_the_same_kind_on_both_protocol_paths() -> None:
    raw = (
        "Create a task for Region A with target {08:00-12:00,10Mbps} and "
        "{10:00-18:00,5Mbps}."
    )
    assert [finding.kind for finding in check_request_facts(parse_request_facts(raw))] == [
        "target"
    ]
    finding = _precheck(
        operationType="Create",
        region="Region A",
        guaranteedThroughputTarget="{08:00-12:00,10Mbps}, {10:00-18:00,5Mbps}",
    )
    assert finding is not None
    assert finding.kind is NegotiationKind.TARGET


def test_an_infeasible_outage_has_the_same_kind_on_both_protocol_paths() -> None:
    raw = (
        "Modify the plan for Site A in Region A. Power outage from 08:00 to 18:00; "
        "keep the guaranteed rate at 10Mbps."
    )
    assert [finding.kind for finding in check_request_facts(parse_request_facts(raw))] == [
        "feasibility"
    ]
    finding = _precheck(
        operationType="Modify",
        region="Region A",
        guaranteedThroughputTarget="{08:00-18:00,10Mbps}",
        backgroundEvent="power outage from 08:00 to 18:00",
        siteList="Site A",
    )
    assert finding is not None
    assert finding.kind is NegotiationKind.FEASIBILITY


def test_an_unserved_region_has_the_same_kind_on_both_protocol_paths() -> None:
    raw = "Create a task for Region Z with target {00:00-06:00,2Mbps}."
    assert [
        finding.kind
        for finding in check_request_facts(parse_request_facts(raw), served_region="A2ATestRegion")
    ] == ["region"]
    finding = _precheck(
        operationType="Create",
        region="Region Z",
        guaranteedThroughputTarget="{00:00-06:00,2Mbps}",
    )
    assert finding is not None
    assert finding.kind is NegotiationKind.INFORMATION
    assert finding.missing_items == ("region",)
