"""Tests of the proposal-text parser used by the manual-answer preview."""

from __future__ import annotations

from ossagent.negotiation.domain.manual_answer import (
    is_concession_question,
    missing_item_labels,
    ungrounded_answer_fields,
)


def test_inline_missing_items_are_split() -> None:
    content = "Please provide the following missing items: Rate, Region and Site list."

    assert missing_item_labels(content) == ("Rate", "Region", "Site list")


def test_numbered_missing_item_block_is_read() -> None:
    content = "## Required Information Items\n1. Rate guarantee goal\n2. Region\n3. Site list\n"

    assert missing_item_labels(content) == ("Rate guarantee goal", "Region", "Site list")


def test_chinese_missing_items_are_read() -> None:
    content = "需要补充以下信息：保障速率、区域。"

    assert missing_item_labels(content) == ("保障速率", "区域")


def test_a_proposal_without_missing_items_returns_empty() -> None:
    assert missing_item_labels("The target is not feasible.") == ()
    assert missing_item_labels("") == ()


def test_correct_item_name_phrasing_is_canonicalized() -> None:
    content = "Energy saving region is not recognized. Please provide the correct region name."

    assert missing_item_labels(content) == ("Region",)


def test_correct_item_name_phrasing_uses_the_bounded_vocabulary() -> None:
    assert missing_item_labels("Please provide the correct cell name.") == ("Cell",)
    assert missing_item_labels("Please provide the correct colour name.") == ()


def test_required_information_block_wins_over_the_inline_pattern() -> None:
    content = "Required Information Items:\n1. Region\n2. Rate"

    assert missing_item_labels(content) == ("Region", "Rate")


def test_an_invented_region_is_not_grounded_in_the_answer() -> None:
    # The reported run: the operator answered a region question, the model returned a value that
    # never appeared in the answer text.
    assert ungrounded_answer_fields(
        "Please use the region the EMS already rejected.",
        {"region": "Region A"},
    ) == ("region",)


def test_values_named_in_the_answer_are_grounded_case_insensitively() -> None:
    assert (
        ungrounded_answer_fields(
            "the region is a2atestregion and the target is 20 mbps",
            {"region": "A2ATestRegion", "guaranteedThroughputTarget": "20Mbps"},
        )
        == ()
    )


def test_an_explicit_selection_counts_as_an_operator_supplied_value() -> None:
    assert (
        ungrounded_answer_fields(
            "Use the selected area.",
            {"region": "A2ATestRegion"},
            allow=("A2ATestRegion",),
        )
        == ()
    )


def test_every_item_of_a_list_value_must_be_grounded() -> None:
    assert ungrounded_answer_fields(
        "The sites are BTS59005G101_246_11_8.",
        {"siteList": ["BTS59005G101_246_11_8", "LTE_81255_Lampsite"]},
    ) == ("siteList",)


def test_structured_target_notation_matches_its_plain_spelling() -> None:
    assert (
        ungrounded_answer_fields(
            "Set the target to 00:00-06:00 with 2 Mbps and 06:00-24:00 with 10 Mbps.",
            {"guaranteedThroughputTarget": "{00:00~06:00,2Mbps}, {06:00~24:00,10Mbps}"},
        )
        == ()
    )


def test_a_structured_target_spelled_mbit_s_is_grounded_in_the_request() -> None:
    """The corpus writes 10 Mbit/s; the answer's canonical Mbps spelling is the same rate."""
    assert (
        ungrounded_answer_fields(
            "Guarantee 10 Mbit/s from 08:00 to 11:00 during the outage.",
            {"guaranteedThroughputTarget": "{08:00~11:00,10Mbps}"},
        )
        == ()
    )


def test_a_structured_target_filled_above_the_request_is_still_rejected() -> None:
    """Normalizing the unit must not let the answer invent a different rate."""
    assert ungrounded_answer_fields(
        "Guarantee 10 Mbit/s from 08:00 to 11:00 during the outage.",
        {"guaranteedThroughputTarget": "{08:00~11:00,20Mbps}"},
    ) == ("guaranteedThroughputTarget",)


def test_the_vendor_missing_item_sentence_is_recognized() -> None:
    # The reported yellow-zone question: neither "missing items:" nor "provide the correct X name",
    # so the page and the structuring prompt used to show no asked item at all.
    content = (
        "Energy saving region is missing. Please provide the region name for implementing "
        "energy-saving."
    )

    assert missing_item_labels(content) == ("Region",)


def test_provide_the_item_name_without_correct_is_recognized() -> None:
    assert missing_item_labels("Please provide the site name.") == ("Site",)


#: The exact ASK_USER body of the yellow-zone run ``3a5cf691`` (§2.1 of the evidence file): an
#: infeasibility comparison, a recommended alternative and a question in one envelope.
_YELLOW_ASK_USER = (
    '{"messageType": "ASK_USER", "message": [{"text": "Power outage duration 10h > 4h with '
    'rate 10.0Mbps > 2Mbps; recommend 2Mbps or less, or reduce the outage to 4h or less. '
    'What rate and outage duration would you like to use?"}]}'
)


def test_the_hybrid_feasibility_question_is_a_concession_question() -> None:
    """A rejection plus a recommended alternative is a business decision, not missing data."""
    assert is_concession_question(_YELLOW_ASK_USER) is True


def test_a_confirmation_question_is_a_concession_question() -> None:
    assert is_concession_question("Not feasible, please confirm.") is True


def test_a_plain_information_request_is_not_a_concession_question() -> None:
    assert is_concession_question("Which region?") is False
    assert is_concession_question(
        "Energy saving region is missing. Please provide the region name."
    ) is False


def test_a_limit_mention_without_an_alternative_is_not_a_concession_question() -> None:
    assert is_concession_question(
        "Rate 10Mbps exceeds the configured limit. Please provide the correct rate."
    ) is False


def test_the_case_30_confirmation_is_a_concession_question() -> None:
    """The field sentence asks for a rate; it is a feasibility objection, not a target type."""
    assert is_concession_question(
        "The requested power outage scenario (08:00-10:00 and 15:00-18:00) conflicts with the "
        "feasibility constraints. Please confirm the rate you want to use for the power outage "
        "period."
    )


def test_a_plan_less_objection_is_a_concession_question() -> None:
    assert is_concession_question("Not feasible, please confirm")
    assert is_concession_question(
        "The guaranteed throughput of 15 Mbps is not feasible. Please confirm the rate and time "
        "range."
    )


def test_a_target_correction_is_not_a_concession_question() -> None:
    assert is_concession_question(
        "Overlapping time periods in the rate guarantee target prevent determining a unique "
        "target for the overlap."
    ) is False
    assert is_concession_question(
        "Please confirm the corrected non-overlapping time windows for the target."
    ) is False


def test_a_target_correction_with_please_confirm_is_not_a_concession_question() -> None:
    """The overlap sentence mentions a rate target; the overlap still makes it a correction."""
    assert is_concession_question(
        "Overlapping time periods in the rate guarantee target prevent determining a unique "
        "target for the overlap. Please confirm."
    ) is False


def test_a_long_window_for_an_entity_is_a_concession_question() -> None:
    """A window/duration objection is a concession even when the sentence names a cell or site."""
    assert is_concession_question(
        "The requested window is too long for this cell."
    ) is True
    assert is_concession_question(
        "The requested 10h duration is too long for this cell."
    ) is True
    assert is_concession_question(
        "The requested window cannot be supported for this site."
    ) is True


def test_an_entity_confirmation_is_not_a_concession_question() -> None:
    assert is_concession_question("Please confirm the served region for this request.") is False
    assert is_concession_question("Which region?") is False
    assert is_concession_question(
        "The requested area is not available. Please confirm the area."
    ) is False
    assert is_concession_question(
        "The requested region is not served. Which region should the plan use?"
    ) is False
    assert is_concession_question(None) is False


def test_common_vendor_rejection_phrasings_are_concession_questions() -> None:
    """The old operator gate's coverage is preserved by the semantic predicate."""
    for content in (
        "The requested outage window cannot be supported. What would you prefer?",
        "The requested 10h outage is too long for this cell.",
        "Please lower the rate for the 08:00-18:00 window.",
        "Please reduce the outage duration to four hours.",
        "该停电窗口无法支持，请调整速率。",
        "The activation time 00:00~06:00 is not available. Available test window: 00:00~24:00.",
    ):
        assert is_concession_question(content) is True, content


def test_an_information_request_without_a_plan_change_is_not_a_concession_question() -> None:
    for content in (
        "Please provide the region name.",
        "Which cell should the plan apply to?",
        "Energy saving region is missing.",
    ):
        assert is_concession_question(content) is False, content
