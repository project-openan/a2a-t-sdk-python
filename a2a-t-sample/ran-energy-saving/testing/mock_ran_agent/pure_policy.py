"""Reference-server pure A2A policy backed by the sample dataset.

The client-side pure strategy lives in :mod:`ossagent.decision.pure.policy`; this module only binds
the reference server's target proposal to the sample's corrected target.
"""

from __future__ import annotations

from ossagent.decision.pure.policy import pure_corrected_target
from shared.run_constants import LANGUAGE_EN, LANGUAGE_ZH

from testing.mock_ran_agent.pure_target_policy import RegexPureTargetPolicy


def build_demo_pure_policy(language: str = LANGUAGE_EN) -> RegexPureTargetPolicy:
    """Build the pure target policy backed by the demonstration dataset."""
    del language
    return RegexPureTargetPolicy(
        base_targets={
            LANGUAGE_EN: pure_corrected_target(LANGUAGE_EN),
            LANGUAGE_ZH: pure_corrected_target(LANGUAGE_ZH),
        }
    )
