"""Decision providers of the OSS Agent.

The ADK provider, the operator-confirmation providers and their prompt construction. The
interfaces they satisfy live in :mod:`ossagent.negotiation.ports`, the session storage and retention
in :mod:`infra.adk_sessions`, and the per-task context in
:mod:`ossagent.negotiation.domain.context`.

This package re-exports the port, session and context symbols so callers that need one import
surface (the composition root, tests) do not have to know the split.
"""

from __future__ import annotations

from infra.adk_sessions import (
    CLIENT_APP_NAME,
    CLIENT_USER_ID,
    DEFAULT_SESSION_RETENTION_DAYS,
    SECONDS_PER_DAY,
    DecisionSessionStore,
    DecisionSessions,
    build_session_service,
    decision_session_prefix,
    sweep_stale_sessions,
)
from ossagent.negotiation.adapters.adk import AdkDecisionProvider
from ossagent.negotiation.adapters.constants import (
    DECISION_MAX_LLM_CALLS,
    DECISION_TOOL_BUDGET_PROMPT,
    DEFAULT_MAX_TOOL_CALLS,
)
from ossagent.negotiation.adapters.manual import ConfirmingDecisionProvider, ManualDecisionProvider
from ossagent.negotiation.adapters.prompts import (
    DECISION_CONSISTENCY_PROMPT,
    DECISION_RETRY_PROMPT,
    _decision_retry_prompt,
    build_decision_instruction,
    build_decision_prompt,
    build_manual_answer_prompt,
)
from ossagent.negotiation.domain.context import current_decision_basis
from ossagent.negotiation.ports import (
    DEFAULT_MANUAL_TIMEOUT_SECONDS,
    DecisionProviderError,
    DecisionTimeoutError,
    NegotiationDecisionProvider,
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
