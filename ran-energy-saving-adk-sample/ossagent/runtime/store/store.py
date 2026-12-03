"""SQLite persistence surface of the OSS Agent (compatibility facade).

The implementation is split into :mod:`ossagent.runtime.store.records` (records, status
constants, persistence protocol and errors), :mod:`ossagent.runtime.store.sqlite` (the SQLite
store) and :mod:`ossagent.runtime.store.common` (shared value helpers). This module keeps the
historical import surface unchanged.
"""

from __future__ import annotations

from ossagent.runtime.store import common as _common
from ossagent.runtime.store.common import SUMMARY_LIMIT, now_iso
from ossagent.runtime.store.records import (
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
from ossagent.runtime.store.sqlite import SqliteClientStore

# Historical private helpers used by the run manager and the read-only query module.
_dump_json = _common._dump_json
_load_json = _common._load_json
_pid_alive = _common._pid_alive
_truncate = _common._truncate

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
]
