"""Records, status constants and the persistence protocol of the client store."""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, Protocol

from shared.run_constants import PROTOCOL_A2A_T

from ossagent.runtime.store.common import now_iso

#: Run statuses owned by the client.
RUN_STATUS_RUNNING: Final[str] = "running"
RUN_STATUS_FINISHED: Final[str] = "finished"
RUN_STATUS_FAILED: Final[str] = "failed"
RUN_STATUS_INTERRUPTED: Final[str] = "interrupted"
RUN_STATUSES: Final[tuple[str, ...]] = (
    RUN_STATUS_RUNNING,
    RUN_STATUS_FINISHED,
    RUN_STATUS_FAILED,
    RUN_STATUS_INTERRUPTED,
)

#: Turn roles.
TURN_ROLE_USER: Final[str] = "user"
TURN_ROLE_ASSISTANT: Final[str] = "assistant"
TURN_ROLE_SYSTEM: Final[str] = "system"

#: Negotiation event directions.
NEGOTIATION_DIRECTION_INBOUND: Final[str] = "inbound"
NEGOTIATION_DIRECTION_OUTBOUND: Final[str] = "outbound"


@dataclass(frozen=True)
class ConversationRecord:
    """One client conversation."""

    conversation_id: str
    external_id: str = ""
    user_id: str = ""
    title: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


@dataclass(frozen=True)
class TurnRecord:
    """One conversation turn."""

    turn_id: str
    conversation_id: str
    seq: int
    role: str
    content: str
    run_id: str | None = None
    created_at: str = field(default_factory=now_iso)


@dataclass(frozen=True)
class ClientRunRecord:
    """One client run."""

    run_id: str
    scenario: str
    mode: str
    transport: str
    discovery: str
    user_request: str
    status: str = RUN_STATUS_RUNNING
    conversation_id: str | None = None
    turn_id: str | None = None
    final_state: str | None = None
    server_context_id: str | None = None
    server_task_id: str | None = None
    downstream_task_id: str | None = None
    downstream_context_id: str | None = None
    downstream_hop: str = ""
    error: str | None = None
    owner_pid: int = 0
    idempotency_key: str = ""
    transcript_json: str | None = None
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    finished_at: str | None = None
    protocol: str = PROTOCOL_A2A_T
    source_kind: str = ""
    source: dict[str, object] = field(default_factory=dict)
    chain_id: str = ""
    parent_run_id: str = ""
    #: Vendor-facing trace id of this run; empty on rows written before the column existed.
    trace_id: str = ""


@dataclass(frozen=True)
class WorkflowRootRecord:
    """One correction chain's Langfuse workflow root.

    The root is chain-scoped, not run-scoped: every attempt of the chain (the blocked preflight
    and each corrected retry) attaches its run root under the same 16-hex span id. Keeping it in
    its own row avoids duplicating the id on every run and leaving ``which run owns the chain``
    ambiguous.
    """

    chain_id: str
    trace_id: str
    root_span_id: str = ""
    scenario: str = ""
    protocol: str = ""
    root_run_id: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


@dataclass(frozen=True)
class NegotiationEventRecord:
    """One inbound proposal or outbound decision of a run."""

    event_id: str
    run_id: str
    seq: int
    direction: str
    actor: str
    negotiation_id: str | None = None
    kind: str | None = None
    round: int | None = None
    performative: str | None = None
    content: dict[str, object] = field(default_factory=dict)
    decision_action: str | None = None
    rationale: str | None = None
    created_at: str = field(default_factory=now_iso)
    #: Protocol that produced the event (``a2a-t`` / ``pure``); rows before the column are A2A-T.
    protocol: str = PROTOCOL_A2A_T

    @classmethod
    def new(
        cls,
        *,
        run_id: str,
        seq: int,
        direction: str,
        actor: str,
        negotiation_id: str | None = None,
        kind: str | None = None,
        round: int | None = None,
        performative: str | None = None,
        content: Mapping[str, object] | None = None,
        decision_action: str | None = None,
        rationale: str | None = None,
        protocol: str = PROTOCOL_A2A_T,
    ) -> NegotiationEventRecord:
        """Build one event with a fresh id and timestamp."""
        return cls(
            event_id=uuid.uuid4().hex,
            run_id=run_id,
            seq=seq,
            direction=direction,
            actor=actor,
            negotiation_id=negotiation_id,
            kind=kind,
            round=round,
            performative=performative,
            content=dict(content or {}),
            decision_action=decision_action,
            rationale=rationale,
            protocol=protocol,
        )


class ClientStore(Protocol):
    """Persistence surface used by the client service."""

    async def ensure_conversation(
        self,
        *,
        conversation_id: str,
        external_id: str = "",
        user_id: str = "",
        title: str = "",
    ) -> ConversationRecord | None: ...

    async def get_conversation(self, conversation_id: str) -> ConversationRecord | None: ...

    async def append_turn(
        self,
        *,
        conversation_id: str,
        role: str,
        content: str,
        run_id: str | None = None,
    ) -> TurnRecord | None: ...

    async def list_turns(
        self,
        conversation_id: str,
        limit: int = 100,
    ) -> builtins.list[TurnRecord]: ...

    async def list_recent_turns(
        self,
        conversation_id: str,
        limit: int = 6,
    ) -> builtins.list[TurnRecord]: ...

    async def create_run(self, record: ClientRunRecord) -> None: ...

    async def claim_run(self, record: ClientRunRecord) -> None:
        """Persist one run, raising :class:`RunAlreadyActiveError` on a live conflict."""
        ...

    async def update_run(self, run_id: str, **fields: object) -> None: ...

    async def get_run(self, run_id: str) -> ClientRunRecord | None: ...

    async def find_run_by_idempotency(
        self,
        conversation_id: str,
        idempotency_key: str,
    ) -> ClientRunRecord | None: ...

    async def list_runs(
        self,
        limit: int = 50,
        conversation_id: str | None = None,
    ) -> builtins.list[ClientRunRecord]: ...

    async def record_negotiation_event(self, record: NegotiationEventRecord) -> None: ...

    async def list_negotiation_events(
        self,
        run_id: str,
    ) -> builtins.list[NegotiationEventRecord]: ...

    async def get_workflow_root(self, chain_id: str) -> WorkflowRootRecord | None:
        """Read the workflow root of one correction chain."""
        ...

    async def claim_workflow_root(self, record: WorkflowRootRecord) -> WorkflowRootRecord | None:
        """Create the chain row first-writer-wins, returning the existing row when present."""
        ...

    async def reserve_workflow_root_span(self, chain_id: str, span_id: str, run_id: str) -> WorkflowRootRecord | None:
        """Store the anchor span id if the chain row has none yet."""
        ...

    async def list_running_runs(self) -> builtins.list[ClientRunRecord]: ...

    async def mark_run_interrupted(self, run_id: str) -> None: ...

    async def mark_running_interrupted(self) -> int: ...


class RunAlreadyActiveError(RuntimeError):
    """Raised when a conversation already has an active run owned by another process."""

    def __init__(
        self,
        conversation_id: str,
        run_id: str | None = None,
        idempotency_key: str = "",
    ) -> None:
        self.conversation_id = conversation_id
        self.run_id = run_id
        self.idempotency_key = idempotency_key
        suffix = f" ({run_id})" if run_id else ""
        super().__init__(f"Conversation {conversation_id} already has an active run{suffix}.")


class WorkflowTraceConflictError(ValueError):
    """Raised when one trace id is already owned by a different correction chain."""

    def __init__(self, trace_id: str, chain_id: str) -> None:
        self.trace_id = trace_id
        self.chain_id = chain_id
        super().__init__(f"Trace {trace_id} is already owned by correction chain {chain_id}.")


class WorkflowScopeError(ValueError):
    """Raised when a retry reuses a chain with a different scenario or protocol."""

    def __init__(self, chain_id: str, field: str, expected: str, actual: str) -> None:
        self.chain_id = chain_id
        self.field = field
        self.expected = expected
        self.actual = actual
        super().__init__(f"Correction chain {chain_id} is {expected!r} {field}, not {actual!r}.")

