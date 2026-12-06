"""Client persistence: the SQLite write store and the read-only query helpers.

The records and the ``ClientStore`` protocol live in :mod:`ossagent.store.ports`; this package
holds the implementation and the UI queries.
"""

from __future__ import annotations

from infra.store_support import SUMMARY_LIMIT, now_iso
from ossagent.store.adapters.reader import read_client_run_detail
from ossagent.store.adapters.sqlite import SqliteClientStore
from ossagent.store.ports import (
    NEGOTIATION_DIRECTION_INBOUND,
    NEGOTIATION_DIRECTION_OUTBOUND,
    RUN_STATUS_FAILED,
    RUN_STATUS_FINISHED,
    RUN_STATUS_INTERRUPTED,
    RUN_STATUS_RUNNING,
    RUN_STATUSES,
    TURN_ROLE_ASSISTANT,
    TURN_ROLE_SYSTEM,
    TURN_ROLE_USER,
    ClientRunRecord,
    ClientStore,
    ConversationRecord,
    NegotiationEventRecord,
    RunAlreadyActiveError,
    TurnRecord,
    WorkflowRootRecord,
    WorkflowScopeError,
    WorkflowTraceConflictError,
)

__all__ = [
    "NEGOTIATION_DIRECTION_INBOUND",
    "NEGOTIATION_DIRECTION_OUTBOUND",
    "RUN_STATUSES",
    "RUN_STATUS_FAILED",
    "RUN_STATUS_FINISHED",
    "RUN_STATUS_INTERRUPTED",
    "RUN_STATUS_RUNNING",
    "SUMMARY_LIMIT",
    "TURN_ROLE_ASSISTANT",
    "TURN_ROLE_SYSTEM",
    "TURN_ROLE_USER",
    "ClientRunRecord",
    "ClientStore",
    "ConversationRecord",
    "NegotiationEventRecord",
    "RunAlreadyActiveError",
    "SqliteClientStore",
    "TurnRecord",
    "WorkflowRootRecord",
    "WorkflowScopeError",
    "WorkflowTraceConflictError",
    "now_iso",
    "read_client_run_detail",
]
