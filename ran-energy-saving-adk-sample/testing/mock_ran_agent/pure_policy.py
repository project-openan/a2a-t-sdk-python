"""Reference-server pure A2A policy backed by the sample dataset.

The client-side pure strategy lives in :mod:`ossagent.decision.pure.policy`; this module only binds
the reference server's target proposal to the sample's corrected target.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ossagent.decision.pure.policy import pure_corrected_target
from shared.config import SampleConfig
from shared.run_constants import LANGUAGE_EN, LANGUAGE_ZH

from testing.mock_ran_agent.pure_target_policy import RegexPureTargetPolicy

if TYPE_CHECKING:
    from testing.mock_ran_agent.pure_agent import PureAgentPolicy


def build_demo_pure_agent(config: SampleConfig, *, model: object | None = None) -> PureAgentPolicy:
    """Build the model-driven pure A2A request-understanding policy.

    Args:
        config: resolved sample configuration (planner endpoint, served region, language).
        model: optional chat-model override for tests; defaults to the planner endpoint.

    Returns:
        A :class:`testing.mock_ran_agent.pure_agent.PureAgentPolicy`.
    """
    from testing.mock_ran_agent.pure_agent import PureAgentPolicy, build_pure_agent_model

    resolved_model = model if model is not None else build_pure_agent_model(config)
    return PureAgentPolicy(
        model=resolved_model,
        served_region=config.ems_region,
        language=config.language,
    )


def build_demo_pure_policy(language: str = LANGUAGE_EN) -> RegexPureTargetPolicy:
    """Build the pure target policy backed by the demonstration dataset."""
    del language
    return RegexPureTargetPolicy(
        base_targets={
            LANGUAGE_EN: pure_corrected_target(LANGUAGE_EN),
            LANGUAGE_ZH: pure_corrected_target(LANGUAGE_ZH),
        }
    )
