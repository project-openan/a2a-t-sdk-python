"""Per-task context of one negotiation decision.

A provider instance lives for one run but is used from several async tasks; plain instance state
would let one task overwrite the prompt of another. Context variables give every asyncio task its
own value, and the instance attributes remain the fallback for callers that set them once.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Final

from data_model.models import DecisionBasis

_UNSET: Final[object] = object()

_USER_REQUEST: ContextVar[object] = ContextVar("a2at_decision_user_request", default=_UNSET)
_CONVERSATION_CONTEXT: ContextVar[object] = ContextVar("a2at_decision_conversation_context", default=_UNSET)
_DECISION_BASIS: ContextVar[object] = ContextVar("a2at_decision_basis", default=_UNSET)
#: The Task-T actually dispatched by this run. A Modify run may have corrected the operator text
#: (overlapping windows, written numbers) before sending; the decision must keep that correction
#: instead of rebuilding the target from the original request.
_CURRENT_TASK_T: ContextVar[object] = ContextVar("a2at_decision_current_task_t", default=_UNSET)


def current_decision_basis() -> DecisionBasis | None:
    """Return the decision basis of the current task, or ``None`` when none was set.

    A decision tool runs inside the provider's turn, so it sees the same context variable the
    prompt builder reads. This keeps the tool's answer consistent with the prompt.
    """
    value = _DECISION_BASIS.get()
    return value if isinstance(value, DecisionBasis) else None


__all__ = ["current_decision_basis"]
