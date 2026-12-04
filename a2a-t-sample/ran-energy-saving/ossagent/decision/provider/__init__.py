"""Negotiation decision providers of the OSS Agent.

The implementation is split into :mod:`types` (errors, protocol and sessions),
:mod:`prompts` (prompt construction), :mod:`adk` (the ADK provider) and :mod:`manual` (the
operator-confirmation providers). This package keeps the historical
``ossagent.decision.provider`` import surface unchanged.
"""

from __future__ import annotations

from ossagent.decision.provider.adk import AdkDecisionProvider
from ossagent.decision.provider.manual import ConfirmingDecisionProvider, ManualDecisionProvider
from ossagent.decision.provider.prompts import (
    DECISION_CONSISTENCY_PROMPT,
    DECISION_RETRY_PROMPT,
    _decision_retry_prompt,
    build_decision_instruction,
    build_decision_prompt,
    build_manual_answer_prompt,
)
from ossagent.decision.provider.types import (
    CLIENT_APP_NAME,
    CLIENT_USER_ID,
    DECISION_MAX_LLM_CALLS,
    DECISION_TOOL_BUDGET_PROMPT,
    DEFAULT_MANUAL_TIMEOUT_SECONDS,
    DEFAULT_MAX_TOOL_CALLS,
    DEFAULT_SESSION_RETENTION_DAYS,
    SECONDS_PER_DAY,
    DecisionProviderError,
    DecisionSessions,
    DecisionSessionStore,
    DecisionTimeoutError,
    NegotiationDecisionProvider,
    build_session_service,
    current_decision_basis,
    decision_session_prefix,
    sweep_stale_sessions,
)

__all__ = [
    "CLIENT_APP_NAME",
    "CLIENT_USER_ID",
    "DECISION_CONSISTENCY_PROMPT",
    "DECISION_MAX_LLM_CALLS",
    "DECISION_RETRY_PROMPT",
    "DECISION_TOOL_BUDGET_PROMPT",
    "DEFAULT_MANUAL_TIMEOUT_SECONDS",
    "DEFAULT_MAX_TOOL_CALLS",
    "DEFAULT_SESSION_RETENTION_DAYS",
    "SECONDS_PER_DAY",
    "AdkDecisionProvider",
    "ConfirmingDecisionProvider",
    "DecisionProviderError",
    "DecisionSessionStore",
    "DecisionSessions",
    "DecisionTimeoutError",
    "ManualDecisionProvider",
    "NegotiationDecisionProvider",
    "build_decision_instruction",
    "build_decision_prompt",
    "build_manual_answer_prompt",
    "build_session_service",
    "current_decision_basis",
    "decision_session_prefix",
    "sweep_stale_sessions",
    "_decision_retry_prompt",
]
