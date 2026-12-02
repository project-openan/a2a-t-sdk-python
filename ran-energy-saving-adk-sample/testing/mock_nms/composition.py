"""Composition root helpers of the reference server (testing surround).

The reference server needs the sample's plan evaluator and Task-T precheck. The client
composition root lives in :mod:`ossagent.composition`; this module must not be imported by the
OSS Agent.
"""

from __future__ import annotations

from typing import Any

from testing.mock_nms.pre_task_negotiation import TaskTPrecheck


def build_demo_negotiation_policy() -> Any:
    """Return the negotiation policy bound to the demonstration plan evaluator."""
    from functools import partial

    from testing.mock_nms.negotiation_policy import decide
    from testing.mock_nms.plan_evaluator import RanDataPlanEvaluator

    return partial(decide, evaluator=RanDataPlanEvaluator())


def build_demo_task_t_precheck() -> TaskTPrecheck:
    """Return the demo Task-T precheck injected into the pre-task negotiation handler."""
    from testing.mock_nms.task_t_precheck import RanDataTaskTPrecheck

    return RanDataTaskTPrecheck()
