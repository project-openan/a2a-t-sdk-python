"""Tests of the run-evidence reduction that feeds the quality appendix."""

from __future__ import annotations

from console.tester.quality import _client_quality_observations
from ossagent.run import RunState


def _run(protocol: str) -> RunState:
    return RunState(
        run_id="run-quality",
        scenario="night",
        mode="auto",
        transport="webhook",
        protocol=protocol,
    )


def test_a_pure_message_answer_is_carried_into_the_observation() -> None:
    """The appendix needs the text the client actually sent, not only the decision action."""
    run = _run("pure")
    run.traces.append(
        {
            "kind": "message_sent",
            "round": 1,
            "detail": {"performative": "MESSAGE", "summary": "The region is A2ATestRegion."},
        }
    )
    run.traces.append({"kind": "counter", "round": 1, "detail": {"action": "counter"}})

    observations = _client_quality_observations(run)

    assert observations[0].answer == "The region is A2ATestRegion."
    assert observations[0].structure_ok is True


def test_the_a2at_negotiation_text_is_preferred_over_the_label() -> None:
    """A2A-T's text part is a short label; the Negotiation-T metadata holds the reply."""
    run = _run("a2a-t")
    run.traces.append(
        {
            "kind": "message_sent",
            "round": 2,
            "detail": {
                "performative": "PROPOSE",
                "summary": "negotiation proposal",
                "negotiationT": "## Target Negotiation\n\nReduce the target to 5Mbps.",
            },
        }
    )
    run.traces.append({"kind": "counter", "round": 2, "detail": {"action": "counter"}})

    observations = _client_quality_observations(run)

    assert observations[0].answer == "## Target Negotiation\n\nReduce the target to 5Mbps."
