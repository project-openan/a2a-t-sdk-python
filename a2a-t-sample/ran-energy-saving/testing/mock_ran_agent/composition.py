"""Composition root helpers of the reference server (testing surround).

The reference server needs the sample's plan evaluator and Task-T precheck. The client
composition root lives in :mod:`ossagent.composition`; this module must not be imported by the
OSS Agent.
"""

from __future__ import annotations

from typing import Any

from testing.mock_ran_agent.pre_task_negotiation import TaskTPrecheck


def build_demo_negotiation_policy() -> Any:
    """Return the negotiation policy bound to the demonstration plan evaluator."""
    from functools import partial

    from testing.mock_ran_agent.negotiation_policy import decide
    from testing.mock_ran_agent.plan_evaluator import RanDataPlanEvaluator

    return partial(decide, evaluator=RanDataPlanEvaluator())


def build_demo_task_t_precheck(served_region: str = "") -> TaskTPrecheck:
    """Return the demo Task-T precheck injected into the pre-task negotiation handler.

    ``served_region`` is the region this deployment serves (``A2AT_SAMPLE_EMS_REGION``); the
    precheck accepts it in addition to the neutral demo areas.
    """
    from testing.mock_ran_agent.task_t_precheck import RanDataTaskTPrecheck

    return RanDataTaskTPrecheck(served_region=served_region)
