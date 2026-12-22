"""Deterministic free-text plan for a terse pure-A2A confirmation question."""

from __future__ import annotations

from ossagent.a2a.a2at_client.protocol.pure_view import KIND_UNTAGGED
from ossagent.negotiation.domain.policy import ClientPolicy
from ossagent.negotiation.domain.pure.concession import plan_followup_answer, plan_pure_answer
from data_model.models import NegotiationProposeView

#: The yellow-zone case 28 request: overlapping windows, ten-hour outage, rates 10 and 5 Mbps.
CASE_28_REQUEST = (
    "Because LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion zone experienced a "
    "power outage from 08:00 to 18:00 on the second day, the guaranteed bandwidth for "
    "LTE_RF_1039 and NRDT_Peru_102_63_21_15 needs to be modified to 10 Mbit/s from 08:00 to "
    "12:00 and 5 Mbit/s from 11:00 to 18:00."
)


def _question(content: str = "Not feasible, please confirm") -> NegotiationProposeView:
    return NegotiationProposeView(
        negotiation_id="pure-question",
        kind=KIND_UNTAGGED,
        round=1,
        max_rounds=3,
        content=content,
        context_id="pure-question",
    )


def test_a_bitrate_quality_supplies_the_documented_rate() -> None:
    request = (
        "Implement energy-saving in A2ATestRegion region, the time range is from 00:00 to 22:00. "
        "ensuring user experience for 720p video."
    )

    plan = plan_pure_answer(request, _question(), ClientPolicy())

    assert plan is not None
    assert plan.text == "Set the guaranteed throughput targets: 00:00-22:00→2Mbps."


def test_a_bare_rate_in_a_rate_quality_sentence_is_read_as_mbps() -> None:
    request = (
        "Implement energy-saving in A2ATestRegion region, the time range is from 00:00 to 22:00. "
        "Ensure the UX target is at least 10."
    )

    plan = plan_pure_answer(request, _question(), ClientPolicy())

    assert plan is not None
    assert plan.text == "Set the guaranteed throughput targets: 00:00-22:00→10Mbps."


def test_a_long_outage_concedes_one_step_down() -> None:
    request = (
        "Due to a power outage from 08:00 to 18:00, modify their guaranteed throughput to 10 Mbps."
    )

    plan = plan_pure_answer(request, _question(), ClientPolicy())

    assert plan is not None
    assert plan.text == "Lower the guaranteed throughput target to 5Mbps during the outage."


def test_a_request_above_the_ladder_steps_to_its_top_rung() -> None:
    """15Mbps is not on the 10→5→2 ladder; the first step is still one rung, not a jump to 5."""
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 15Mbps."

    plan = plan_pure_answer(request, _question(), ClientPolicy())

    assert plan is not None
    assert plan.text == "Lower the guaranteed throughput target to 10Mbps during the outage."


def test_the_ladder_reaches_the_vendor_floor() -> None:
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 5Mbps."

    plan = plan_pure_answer(request, _question(), ClientPolicy())

    assert plan is not None
    assert plan.text == "Lower the guaranteed throughput target to 2Mbps during the outage."


def test_a_concession_below_the_client_floor_is_not_offered() -> None:
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 10Mbps."

    assert plan_pure_answer(request, _question(), ClientPolicy(min_throughput_mbps=8)) is None


def test_a_complete_request_is_left_to_the_decision_agent() -> None:
    """A RAT/mode/gain question must not be answered by restating the unchanged rate."""
    request = (
        "Implement energy-saving in A2ATestRegion region, during 19:00-22:00 guarantee 10 Mbps "
        "throughput. Cell RAT for energy saving: LNR."
    )

    assert plan_pure_answer(request, _question(), ClientPolicy()) is None


def test_a_question_that_states_an_alternative_is_left_alone() -> None:
    question = _question(
        "Reduce the throughput target from 10Mbps to 2Mbps for the outage period; confirm it."
    )
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 10Mbps."

    assert plan_pure_answer(request, question, ClientPolicy()) is None


def test_a_target_question_does_not_use_the_rate_plan() -> None:
    """An overlap needs a corrected target, not a rate from the concession ladder."""
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 10Mbps."
    question = _question(
        "Overlapping time periods in the rate guarantee target prevent determining a unique "
        "target for the overlap.",
    )

    assert plan_pure_answer(request, question, ClientPolicy()) is None


def test_an_information_question_does_not_use_the_rate_plan() -> None:
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 10Mbps."

    assert (
        plan_pure_answer(request, _question("Which region?"), ClientPolicy())
        is None
    )


def test_the_case_30_confirmation_uses_the_rate_plan() -> None:
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 15Mbps."
    question = _question(
        "The scenario conflicts with the feasibility constraints. Please confirm the rate you "
        "want to use."
    )

    plan = plan_pure_answer(request, question, ClientPolicy())

    assert plan is not None
    assert "10Mbps" in plan.text


def test_a_followup_step_moves_down_from_the_previous_answer() -> None:
    """The stateless plan would repeat 5Mbps; the follow-up must walk the ladder."""
    first_answer = (
        "Correct the overlapping windows to non-overlapping segments: guarantee 10 Mbit/s from "
        "08:00 to 12:00 and 5 Mbit/s from 12:00 to 18:00."
    )
    conceded_once = "Lower the guaranteed throughput target to 5Mbps during the outage."
    conceded_twice = "Lower the guaranteed throughput target to 2Mbps during the outage."

    first = plan_followup_answer(CASE_28_REQUEST, _question(), ClientPolicy(), first_answer)
    second = plan_followup_answer(CASE_28_REQUEST, _question(), ClientPolicy(), conceded_once)

    assert first is not None
    assert first.text == conceded_once
    assert second is not None
    assert second.text == conceded_twice
    assert (
        plan_followup_answer(CASE_28_REQUEST, _question(), ClientPolicy(), conceded_twice) is None
    )


def test_a_followup_without_a_previous_rate_falls_back_to_the_request_plan() -> None:
    """A window-only first answer still grounds the first rate step in the request."""
    question = _question()

    assert plan_followup_answer(
        CASE_28_REQUEST, question, ClientPolicy(), None
    ) == plan_pure_answer(CASE_28_REQUEST, question, ClientPolicy())


def test_a_followup_ignores_a_target_question() -> None:
    question = _question("Overlapping time periods ...")

    assert plan_followup_answer(CASE_28_REQUEST, question, ClientPolicy(), None) is None


def test_a_followup_ignores_a_question_that_states_an_alternative() -> None:
    question = _question("Reduce the rate to 2Mbps; confirm it.")

    assert plan_followup_answer(CASE_28_REQUEST, question, ClientPolicy(), None) is None


CASE_29_REQUEST = (
    "Due to a power outage at LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion area "
    "from 08:00 to 18:00 on the second day, the guaranteed bandwidth of LTE_RF_1039 needs to be "
    "changed to 15 Mbit/s from 08:00 to 18:00, and the guaranteed bandwidth of "
    "NRDT_Peru_102_63_21_15 needs to be changed to 2 Mbit/s from 08:00 to 18:00."
)
CASE_30_REQUEST = (
    "Due to power outages at LTE_RF_1039 and NRDT_Peru_102_63_21_15 in the A2ATestRegion area "
    "from 08:00 to 10:00 and from 15:00 to 18:00 on the second day, the guaranteed bandwidth for "
    "LTE_RF_1039 and NRDT_Peru_102_63_21_15 during the power outage period needs to be modified "
    "to 15 Mbps."
)


def test_a_multi_site_step_names_only_the_site_above_the_next_rung() -> None:
    """Case 29: LTE is 15Mbps and NRDT is 2Mbps; a flat cap would raise NRDT to 10Mbps."""
    first = plan_pure_answer(CASE_29_REQUEST, _question(), ClientPolicy())

    assert first is not None
    assert first.text == (
        "Lower the guaranteed throughput target for LTE_RF_1039 to 10Mbps during the outage."
    )
    second = plan_followup_answer(CASE_29_REQUEST, _question(), ClientPolicy(), first.text)
    assert second is not None
    assert second.text == (
        "Lower the guaranteed throughput target for LTE_RF_1039 to 5Mbps during the outage."
    )
    third = plan_followup_answer(CASE_29_REQUEST, _question(), ClientPolicy(), second.text)
    assert third is not None
    assert third.text == (
        "Lower the guaranteed throughput target for LTE_RF_1039 to 2Mbps during the outage."
    )
    assert (
        plan_followup_answer(CASE_29_REQUEST, _question(), ClientPolicy(), third.text)
        is None
    )


def test_a_segmented_outage_names_both_windows_in_the_step() -> None:
    """Case 30: the deterministic step must not hide the two outage windows."""
    plan = plan_pure_answer(CASE_30_REQUEST, _question(), ClientPolicy())

    assert plan is not None
    assert "10Mbps" in plan.text
    assert "08:00-10:00" in plan.text
    assert "15:00-18:00" in plan.text


def test_a_client_condition_floor_limits_the_deterministic_step() -> None:
    """Case conditions take precedence: a floor above the next rung stops the plan."""
    conditions = "The client's minimum guaranteed throughput for this outage is 8Mbps."
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 10Mbps."

    assert (
        plan_pure_answer(
            request, _question(), ClientPolicy(), client_conditions=conditions
        )
        is None
    )
    assert (
        plan_followup_answer(
            request,
            _question(),
            ClientPolicy(),
            "Lower the guaranteed throughput target to 10Mbps during the outage.",
            client_conditions=conditions,
        )
        is None
    )


def test_a_lower_condition_floor_allows_the_step_above_it() -> None:
    conditions = "Do not go below 4 Mbps for the guaranteed throughput."
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 10Mbps."

    first = plan_pure_answer(
        request, _question(), ClientPolicy(), client_conditions=conditions
    )
    assert first is not None
    assert first.text == "Lower the guaranteed throughput target to 5Mbps during the outage."
    assert (
        plan_followup_answer(request, _question(), ClientPolicy(), first.text, client_conditions=conditions)
        is None
    )


def test_case_conditions_with_a_custom_ladder_leave_the_step_to_the_model() -> None:
    conditions = "The concession ladder for this case is 8Mbps then 4Mbps."
    request = "A power outage from 08:00 to 18:00; the guaranteed rate is 10Mbps."

    assert (
        plan_pure_answer(
            request, _question(), ClientPolicy(), client_conditions=conditions
        )
        is None
    )


#: The real EMS reply of yellow-zone case 28 R2 (2026-12-17).
CASE_28_R2_PROPOSED_RATES = (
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


def test_the_proposed_rates_echo_still_takes_the_next_ladder_step() -> None:
    """The repeated 10/5 rates are the client's own; the deterministic plan must not step aside."""
    question = _question(CASE_28_R2_PROPOSED_RATES)

    plan = plan_pure_answer(CASE_28_REQUEST, question, ClientPolicy())
    assert plan is not None
    assert plan.text == "Lower the guaranteed throughput target to 5Mbps during the outage."

    followup = plan_followup_answer(
        CASE_28_REQUEST,
        question,
        ClientPolicy(),
        "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps.",
    )
    assert followup is not None
    assert followup.text == "Lower the guaranteed throughput target to 5Mbps during the outage."


def test_a_server_alternative_outside_the_client_rates_still_leaves_the_plan_alone() -> None:
    question = _question(
        "Not feasible, please confirm. Proposed rates: - 2 Mbps from 08:00–18:00"
    )

    assert plan_pure_answer(CASE_28_REQUEST, question, ClientPolicy()) is None


def test_a_followup_without_a_previous_answer_plans_a_multi_site_step() -> None:
    """Case 29's first feasibility round has no prior answer; the request plan still applies."""
    first = plan_followup_answer(CASE_29_REQUEST, _question(), ClientPolicy(), None)

    assert first is not None
    assert first.text == (
        "Lower the guaranteed throughput target for LTE_RF_1039 to 10Mbps during the outage."
    )
