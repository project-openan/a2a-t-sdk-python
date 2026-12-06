"""Budgets of the ADK decision provider.

These values bound one model call, not one run: they say how many tools a decision turn may use
and how many LLM calls that turn may make.
"""

from __future__ import annotations

from typing import Final

#: How many tool responses one decision turn may consume before the model is asked for the answer.
DEFAULT_MAX_TOOL_CALLS: Final[int] = 12

#: LLM calls one decision invocation may make. A tool-less agent answers once; three leaves room
#: for an empty or partial response without letting a pathological model loop to the ADK default
#: of 500. A tool-bearing agent gets one call per tool response plus its final answer.
DECISION_MAX_LLM_CALLS: Final[int] = 3

#: Forced user turn sent after the tool budget: the model must answer instead of calling a tool.
DECISION_TOOL_BUDGET_PROMPT: Final[str] = (
    "You have used the tools enough. Answer now with exactly one NegotiationDecision JSON object "
    "and no tool call. If the available information is insufficient, return reject and say what "
    "was missing."
)

__all__ = ["DECISION_MAX_LLM_CALLS", "DECISION_TOOL_BUDGET_PROMPT", "DEFAULT_MAX_TOOL_CALLS"]
