"""SQLite persistence of the client agent's conversations, runs and negotiations.

The client and the RAN server are two systems with two databases:

* the server owns the A2A ``Task`` history (:mod:`protocol.sqlite_task_store`);
* the client owns the conversation, the run lifecycle and the pre-task negotiation audit
  (this module).

The client database is deliberately small and queryable: full transcripts and trace spans stay in
the ``runs/<runId>/`` files, while this store keeps the rows the Web UI, the A2A gateway and a
production console need to list, resume-by-inspection and audit a run.

The implementation uses the standard library only (WAL + busy timeout + one connection per
operation), matching :class:`protocol.sqlite_task_store.SqliteTaskStore`. Persistence failures are
logged and never break a client run.
"""

from __future__ import annotations

import asyncio
import builtins
import ctypes
import json
import logging
import os
import sqlite3
import uuid
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from shared.run_constants import PROTOCOL_A2A_T
from shared.sqlite import SchemaMigration, apply_migrations, connect

_LOGGER = logging.getLogger("ran_energy_saving.client_store")


#: Longest user request/title shown in list responses.
SUMMARY_LIMIT: Final[int] = 200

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

#: Complete client schema. The sample is developed, not deployed: there is one version and no
#: column-level migration chain.
_SCHEMA: Final[str] = """
CREATE TABLE IF NOT EXISTS conversations (
  conversation_id  TEXT PRIMARY KEY,
  external_id      TEXT NOT NULL DEFAULT '',
  user_id          TEXT NOT NULL DEFAULT '',
  title            TEXT NOT NULL DEFAULT '',
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS turns (
  turn_id          TEXT PRIMARY KEY,
  conversation_id  TEXT NOT NULL,
  seq              INTEGER NOT NULL,
  role             TEXT NOT NULL,
  content          TEXT NOT NULL,
  run_id           TEXT,
  created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turns_conversation ON turns(conversation_id, seq);

CREATE TABLE IF NOT EXISTS runs (
  run_id            TEXT PRIMARY KEY,
  conversation_id   TEXT,
  turn_id           TEXT,
  scenario          TEXT NOT NULL,
  mode              TEXT NOT NULL,
  transport         TEXT NOT NULL,
  discovery         TEXT NOT NULL,
  protocol          TEXT NOT NULL DEFAULT 'a2a-t',
  trace_id          TEXT NOT NULL DEFAULT '',
  user_request      TEXT NOT NULL,
  status            TEXT NOT NULL,
  final_state       TEXT,
  server_context_id TEXT,
  server_task_id    TEXT,
  downstream_task_id TEXT,
  downstream_context_id TEXT,
  downstream_hop    TEXT NOT NULL DEFAULT '',
  error             TEXT,
  owner_pid         INTEGER NOT NULL DEFAULT 0,
  idempotency_key   TEXT NOT NULL DEFAULT '',
  source_kind       TEXT NOT NULL DEFAULT '',
  source_json       TEXT NOT NULL DEFAULT '{}',
  transcript_json   TEXT,
  chain_id          TEXT NOT NULL DEFAULT '',
  parent_run_id     TEXT NOT NULL DEFAULT '',
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  finished_at       TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_conversation ON runs(conversation_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_idempotency
  ON runs(conversation_id, idempotency_key) WHERE idempotency_key <> '';
CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_one_active
  ON runs(conversation_id) WHERE status = 'running';
CREATE INDEX IF NOT EXISTS idx_runs_trace ON runs(trace_id);

CREATE TABLE IF NOT EXISTS negotiation_events (
  event_id          TEXT PRIMARY KEY,
  run_id            TEXT NOT NULL,
  seq               INTEGER NOT NULL,
  negotiation_id    TEXT,
  kind              TEXT,
  round             INTEGER,
  performative      TEXT,
  direction         TEXT NOT NULL,
  actor             TEXT NOT NULL,
  content_json      TEXT NOT NULL DEFAULT '{}',
  decision_action   TEXT,
  rationale         TEXT,
  created_at        TEXT NOT NULL,
  protocol          TEXT NOT NULL DEFAULT 'a2a-t'
);
CREATE INDEX IF NOT EXISTS idx_negotiation_run ON negotiation_events(run_id, seq);

CREATE TABLE IF NOT EXISTS workflow_roots (
  chain_id       TEXT PRIMARY KEY,
  trace_id       TEXT NOT NULL,
  root_span_id   TEXT NOT NULL DEFAULT '',
  scenario       TEXT NOT NULL DEFAULT '',
  protocol       TEXT NOT NULL DEFAULT '',
  root_run_id    TEXT NOT NULL DEFAULT '',
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_workflow_roots_trace
  ON workflow_roots(trace_id);
"""


def _create_schema(connection: sqlite3.Connection) -> None:
    """Create the client schema."""
    connection.executescript(_SCHEMA)


#: Ordered schema migrations; index ``i`` upgrades version ``i`` to ``i + 1``.
_MIGRATIONS: Final[tuple[SchemaMigration, ...]] = (_create_schema,)


#: Fields ``update_run`` may change (keeps the SQL dynamic but closed).
_RUN_UPDATE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "conversation_id",
        "turn_id",
        "status",
        "final_state",
        "trace_id",
        "server_context_id",
        "server_task_id",
        "downstream_task_id",
        "downstream_context_id",
        "downstream_hop",
        "owner_pid",
        "error",
        "transcript_json",
        "chain_id",
        "parent_run_id",
        "finished_at",
    }
)


def now_iso() -> str:
    """Return the current UTC time in ISO 8601 form."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _pid_alive(pid: int) -> bool:
    """Return whether one process is still running (used to sweep stale client runs)."""
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        process_handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # type: ignore[attr-defined]
        if not process_handle:
            return False
        ctypes.windll.kernel32.CloseHandle(process_handle)  # type: ignore[attr-defined]
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _truncate(value: str, limit: int = SUMMARY_LIMIT) -> str:
    """Truncate one display string."""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _dump_json(value: Mapping[str, object] | None) -> str:
    """Serialize one JSON object deterministically."""
    return json.dumps(dict(value or {}), ensure_ascii=False, sort_keys=True)


def _load_json(value: object) -> dict[str, object]:
    """Parse one JSON object column, returning an empty object for malformed values."""
    if not isinstance(value, str) or not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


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


class SqliteClientStore:
    """SQLite implementation of :class:`ClientStore`."""

    def __init__(self, path: str | Path) -> None:
        """Open (or create) the client database at ``path``.

        Args:
            path: Absolute SQLite file path.
        """
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @property
    def path(self) -> Path:
        """Return the backing SQLite file path."""
        return self._path

    @contextmanager
    def _connection(self) -> Generator[sqlite3.Connection]:
        """Yield one connection, commit on success, and always close it."""
        with connect(self._path) as connection:
            yield connection

    def _initialize(self) -> None:
        """Apply the schema migrations (WAL is enabled by the shared connection helper)."""
        with self._connection() as connection:
            apply_migrations(connection, _MIGRATIONS)

    async def ensure_conversation(
        self,
        *,
        conversation_id: str,
        external_id: str = "",
        user_id: str = "",
        title: str = "",
    ) -> ConversationRecord | None:
        """Create or update one conversation and return its current row."""
        try:
            await asyncio.to_thread(
                self._ensure_conversation,
                conversation_id,
                external_id,
                user_id,
                title,
            )
            return await self.get_conversation(conversation_id)
        except sqlite3.Error as exc:
            _LOGGER.warning("conversation persistence failed for %s: %s", conversation_id, exc)
            return None

    async def get_conversation(self, conversation_id: str) -> ConversationRecord | None:
        """Read one conversation."""
        try:
            return await asyncio.to_thread(self._get_conversation, conversation_id)
        except sqlite3.Error as exc:
            _LOGGER.warning("conversation read failed for %s: %s", conversation_id, exc)
            return None

    async def append_turn(
        self,
        *,
        conversation_id: str,
        role: str,
        content: str,
        run_id: str | None = None,
    ) -> TurnRecord | None:
        """Append one turn and return it (``None`` on a persistence error)."""
        try:
            return await asyncio.to_thread(
                self._append_turn,
                conversation_id,
                role,
                content,
                run_id,
            )
        except sqlite3.Error as exc:
            _LOGGER.warning("turn persistence failed for %s: %s", conversation_id, exc)
            return None

    async def list_turns(
        self,
        conversation_id: str,
        limit: int = 100,
    ) -> builtins.list[TurnRecord]:
        """Return the conversation turns in chronological order."""
        try:
            return await asyncio.to_thread(self._list_turns, conversation_id, limit, False)
        except sqlite3.Error as exc:
            _LOGGER.warning("turn list failed for %s: %s", conversation_id, exc)
            return []

    async def list_recent_turns(
        self,
        conversation_id: str,
        limit: int = 6,
    ) -> builtins.list[TurnRecord]:
        """Return the newest ``limit`` turns in chronological order."""
        try:
            rows = await asyncio.to_thread(self._list_turns, conversation_id, limit, True)
        except sqlite3.Error as exc:
            _LOGGER.warning("recent turn list failed for %s: %s", conversation_id, exc)
            return []
        return list(reversed(rows))

    async def create_run(self, record: ClientRunRecord) -> None:
        """Persist one new run."""
        try:
            await asyncio.to_thread(self._create_run, record)
        except sqlite3.Error as exc:
            _LOGGER.warning("run persistence failed for %s: %s", record.run_id, exc)

    async def claim_run(self, record: ClientRunRecord) -> None:
        """Persist one run, raising when the conversation already has an active run.

        The partial unique index ``idx_runs_one_active`` makes the claim atomic across processes.
        Other SQLite failures stay best-effort: the run continues without persistence rather than
        failing a decision.
        """
        try:
            await asyncio.to_thread(self._create_run, record)
        except sqlite3.IntegrityError as exc:
            existing = await asyncio.to_thread(self._find_active_run, record.conversation_id or "")
            if existing is not None:
                raise RunAlreadyActiveError(
                    record.conversation_id or "",
                    existing.run_id,
                    existing.idempotency_key,
                ) from exc
            _LOGGER.warning("run claim failed for %s: %s", record.run_id, exc)
        except sqlite3.Error as exc:
            _LOGGER.warning("run persistence failed for %s: %s", record.run_id, exc)

    async def update_run(self, run_id: str, **fields: object) -> None:
        """Update the allowed mutable fields of one run."""
        unknown = sorted(set(fields) - _RUN_UPDATE_FIELDS)
        if unknown:
            raise ValueError(f"Unsupported run fields: {unknown}")
        try:
            await asyncio.to_thread(self._update_run, run_id, fields)
        except sqlite3.Error as exc:
            _LOGGER.warning("run update failed for %s: %s", run_id, exc)

    async def get_run(self, run_id: str) -> ClientRunRecord | None:
        """Read one run."""
        try:
            return await asyncio.to_thread(self._get_run, run_id)
        except sqlite3.Error as exc:
            _LOGGER.warning("run read failed for %s: %s", run_id, exc)
            return None

    async def find_run_by_idempotency(
        self,
        conversation_id: str,
        idempotency_key: str,
    ) -> ClientRunRecord | None:
        """Return the run created by one idempotency key, when it exists."""
        if not idempotency_key:
            return None
        try:
            return await asyncio.to_thread(self._find_run_by_idempotency, conversation_id, idempotency_key)
        except sqlite3.Error as exc:
            _LOGGER.warning("idempotency lookup failed: %s", exc)
            return None

    async def list_runs(
        self,
        limit: int = 50,
        conversation_id: str | None = None,
    ) -> builtins.list[ClientRunRecord]:
        """Return the newest runs, optionally scoped to one conversation."""
        try:
            return await asyncio.to_thread(self._list_runs, limit, conversation_id)
        except sqlite3.Error as exc:
            _LOGGER.warning("run list failed: %s", exc)
            return []

    async def record_negotiation_event(self, record: NegotiationEventRecord) -> None:
        """Persist one inbound proposal or outbound decision."""
        try:
            await asyncio.to_thread(self._record_negotiation_event, record)
        except sqlite3.Error as exc:
            _LOGGER.warning("negotiation persistence failed for %s: %s", record.run_id, exc)

    async def list_negotiation_events(
        self,
        run_id: str,
    ) -> builtins.list[NegotiationEventRecord]:
        """Return one run's negotiation events in order."""
        try:
            return await asyncio.to_thread(self._list_negotiation_events, run_id)
        except sqlite3.Error as exc:
            _LOGGER.warning("negotiation list failed for %s: %s", run_id, exc)
            return []

    async def get_workflow_root(self, chain_id: str) -> WorkflowRootRecord | None:
        """Read the workflow root of one correction chain."""
        try:
            return await asyncio.to_thread(self._get_workflow_root, chain_id)
        except sqlite3.Error as exc:
            _LOGGER.warning("workflow root read failed for %s: %s", chain_id, exc)
            return None

    async def claim_workflow_root(self, record: WorkflowRootRecord) -> WorkflowRootRecord | None:
        """Create the chain row first-writer-wins, returning the existing row when present."""
        try:
            return await asyncio.to_thread(self._claim_workflow_root, record)
        except sqlite3.Error as exc:
            _LOGGER.warning("workflow root claim failed for %s: %s", record.chain_id, exc)
            return None

    async def reserve_workflow_root_span(self, chain_id: str, span_id: str, run_id: str) -> WorkflowRootRecord | None:
        """Store the anchor span id if the chain row has none yet."""
        try:
            return await asyncio.to_thread(self._reserve_workflow_root_span, chain_id, span_id, run_id)
        except sqlite3.Error as exc:
            _LOGGER.warning("workflow root reserve failed for %s: %s", chain_id, exc)
            return None

    async def list_running_runs(self) -> builtins.list[ClientRunRecord]:
        """Return every run still marked ``running`` (oldest first)."""
        try:
            return await asyncio.to_thread(self._list_running_runs)
        except sqlite3.Error as exc:
            _LOGGER.warning("running-run list failed: %s", exc)
            return []

    async def mark_run_interrupted(self, run_id: str) -> None:
        """Mark one run interrupted (a recovery attempt failed or it has no remote Task)."""
        try:
            await asyncio.to_thread(self._mark_run_interrupted, run_id)
        except sqlite3.Error as exc:
            _LOGGER.warning("interrupted-run update failed for %s: %s", run_id, exc)

    async def mark_running_interrupted(self) -> int:
        """Mark every run left ``running`` by a previous process as ``interrupted``."""
        try:
            return await asyncio.to_thread(self._mark_running_interrupted)
        except sqlite3.Error as exc:
            _LOGGER.warning("interrupted-run sweep failed: %s", exc)
            return 0

    # -- sqlite worker methods -------------------------------------------------

    def _ensure_conversation(
        self,
        conversation_id: str,
        external_id: str,
        user_id: str,
        title: str,
    ) -> None:
        stamp = now_iso()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO conversations
                    (conversation_id, external_id, user_id, title, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(conversation_id) DO UPDATE SET
                    external_id=CASE WHEN excluded.external_id <> '' THEN excluded.external_id
                                     ELSE conversations.external_id END,
                    user_id=CASE WHEN excluded.user_id <> '' THEN excluded.user_id
                                 ELSE conversations.user_id END,
                    title=CASE WHEN excluded.title <> '' THEN excluded.title
                               ELSE conversations.title END,
                    updated_at=excluded.updated_at
                """,
                (
                    conversation_id,
                    external_id,
                    user_id,
                    _truncate(title, 120),
                    stamp,
                    stamp,
                ),
            )

    def _get_conversation(self, conversation_id: str) -> ConversationRecord | None:
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM conversations WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
        if row is None:
            return None
        return ConversationRecord(
            conversation_id=str(row["conversation_id"]),
            external_id=str(row["external_id"]),
            user_id=str(row["user_id"]),
            title=str(row["title"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _append_turn(
        self,
        conversation_id: str,
        role: str,
        content: str,
        run_id: str | None,
    ) -> TurnRecord:
        turn_id = uuid.uuid4().hex
        stamp = now_iso()
        with self._connection() as connection:
            # The sequence read and the insert must form one write transaction; without the
            # immediate lock two concurrent appends can both observe the same MAX(seq).
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 FROM turns WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            seq = int(row[0]) if row is not None else 1
            connection.execute(
                """
                INSERT INTO turns (turn_id, conversation_id, seq, role, content, run_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (turn_id, conversation_id, seq, role, content, run_id, stamp),
            )
            connection.execute(
                "UPDATE conversations SET updated_at=? WHERE conversation_id=?",
                (stamp, conversation_id),
            )
        return TurnRecord(
            turn_id=turn_id,
            conversation_id=conversation_id,
            seq=seq,
            role=role,
            content=content,
            run_id=run_id,
            created_at=stamp,
        )

    def _list_turns(
        self,
        conversation_id: str,
        limit: int,
        newest_first: bool,
    ) -> builtins.list[TurnRecord]:
        resolved_limit = max(1, min(limit, 500))
        order = "DESC" if newest_first else "ASC"
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                f"SELECT * FROM turns WHERE conversation_id=? ORDER BY seq {order} LIMIT ?",
                (conversation_id, resolved_limit),
            ).fetchall()
        return [
            TurnRecord(
                turn_id=str(row["turn_id"]),
                conversation_id=str(row["conversation_id"]),
                seq=int(row["seq"]),
                role=str(row["role"]),
                content=str(row["content"]),
                run_id=str(row["run_id"]) if row["run_id"] else None,
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def _find_active_run(self, conversation_id: str) -> ClientRunRecord | None:
        """Return the running row of one conversation, when it exists."""
        if not conversation_id:
            return None
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM runs WHERE conversation_id=? AND status=? ORDER BY created_at DESC LIMIT 1",
                (conversation_id, RUN_STATUS_RUNNING),
            ).fetchone()
        return self._row_to_run(row) if row is not None else None

    def _create_run(self, record: ClientRunRecord) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO runs
                    (run_id, conversation_id, turn_id, scenario, mode, transport, discovery,
                     protocol, trace_id, user_request, status, final_state, server_context_id,
                     server_task_id, downstream_task_id, downstream_context_id, downstream_hop,
                     error, owner_pid, idempotency_key, source_kind, source_json, transcript_json,
                     chain_id, parent_run_id,
                     created_at, updated_at, finished_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.conversation_id,
                    record.turn_id,
                    record.scenario,
                    record.mode,
                    record.transport,
                    record.discovery,
                    record.protocol,
                    record.trace_id,
                    record.user_request,
                    record.status,
                    record.final_state,
                    record.server_context_id,
                    record.server_task_id,
                    record.downstream_task_id,
                    record.downstream_context_id,
                    record.downstream_hop,
                    record.error,
                    record.owner_pid,
                    record.idempotency_key,
                    record.source_kind,
                    _dump_json(record.source),
                    record.transcript_json,
                    record.chain_id,
                    record.parent_run_id,
                    record.created_at,
                    record.updated_at,
                    record.finished_at,
                ),
            )

    def _update_run(self, run_id: str, fields: Mapping[str, object]) -> None:
        if not fields:
            return
        columns = sorted(fields)
        assignments = ", ".join(f"{column}=?" for column in columns)
        values: builtins.list[object] = [fields[column] for column in columns]
        values.extend([now_iso(), run_id])
        with self._connection() as connection:
            connection.execute(
                f"UPDATE runs SET {assignments}, updated_at=? WHERE run_id=?",
                values,
            )

    def _row_to_run(self, row: sqlite3.Row) -> ClientRunRecord:
        return ClientRunRecord(
            run_id=str(row["run_id"]),
            conversation_id=str(row["conversation_id"]) if row["conversation_id"] else None,
            turn_id=str(row["turn_id"]) if row["turn_id"] else None,
            scenario=str(row["scenario"]),
            mode=str(row["mode"]),
            transport=str(row["transport"]),
            discovery=str(row["discovery"]),
            protocol=str(row["protocol"]),
            trace_id=str(row["trace_id"] or ""),
            user_request=str(row["user_request"]),
            status=str(row["status"]),
            final_state=str(row["final_state"]) if row["final_state"] else None,
            server_context_id=(str(row["server_context_id"]) if row["server_context_id"] else None),
            server_task_id=str(row["server_task_id"]) if row["server_task_id"] else None,
            downstream_task_id=(str(row["downstream_task_id"]) if row["downstream_task_id"] else None),
            downstream_context_id=(str(row["downstream_context_id"]) if row["downstream_context_id"] else None),
            downstream_hop=str(row["downstream_hop"] or ""),
            error=str(row["error"]) if row["error"] else None,
            owner_pid=int(row["owner_pid"] or 0),
            idempotency_key=str(row["idempotency_key"]),
            source_kind=str(row["source_kind"] or ""),
            source=_load_json(row["source_json"]),
            transcript_json=str(row["transcript_json"]) if row["transcript_json"] else None,
            chain_id=str(row["chain_id"] or ""),
            parent_run_id=str(row["parent_run_id"] or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            finished_at=str(row["finished_at"]) if row["finished_at"] else None,
        )

    def _get_run(self, run_id: str) -> ClientRunRecord | None:
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return self._row_to_run(row) if row is not None else None

    def _get_workflow_root(self, chain_id: str) -> WorkflowRootRecord | None:
        if not chain_id:
            return None
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute("SELECT * FROM workflow_roots WHERE chain_id=?", (chain_id,)).fetchone()
        return self._row_to_workflow_root(row) if row is not None else None

    def _claim_workflow_root(self, record: WorkflowRootRecord) -> WorkflowRootRecord | None:
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            existing = connection.execute(
                "SELECT * FROM workflow_roots WHERE chain_id=?", (record.chain_id,)
            ).fetchone()
            if existing is not None:
                return self._row_to_workflow_root(existing)
            by_trace = connection.execute(
                "SELECT * FROM workflow_roots WHERE trace_id=?", (record.trace_id,)
            ).fetchone()
            if by_trace is not None:
                raise WorkflowTraceConflictError(record.trace_id, str(by_trace["chain_id"]))
            stamp = now_iso()
            connection.execute(
                """
                INSERT INTO workflow_roots
                    (chain_id, trace_id, root_span_id, scenario, protocol, root_run_id,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.chain_id,
                    record.trace_id,
                    record.root_span_id,
                    record.scenario,
                    record.protocol,
                    record.root_run_id,
                    record.created_at or stamp,
                    stamp,
                ),
            )
            row = connection.execute("SELECT * FROM workflow_roots WHERE chain_id=?", (record.chain_id,)).fetchone()
        return self._row_to_workflow_root(row) if row is not None else None

    def _reserve_workflow_root_span(self, chain_id: str, span_id: str, run_id: str) -> WorkflowRootRecord | None:
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            connection.execute(
                "UPDATE workflow_roots SET root_span_id=?, root_run_id=?, updated_at=? "
                "WHERE chain_id=? AND root_span_id=''",
                (span_id, run_id, now_iso(), chain_id),
            )
            row = connection.execute("SELECT * FROM workflow_roots WHERE chain_id=?", (chain_id,)).fetchone()
        return self._row_to_workflow_root(row) if row is not None else None

    def _row_to_workflow_root(self, row: sqlite3.Row) -> WorkflowRootRecord:
        return WorkflowRootRecord(
            chain_id=str(row["chain_id"]),
            trace_id=str(row["trace_id"]),
            root_span_id=str(row["root_span_id"] or ""),
            scenario=str(row["scenario"] or ""),
            protocol=str(row["protocol"] or ""),
            root_run_id=str(row["root_run_id"] or ""),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _find_run_by_idempotency(
        self,
        conversation_id: str,
        idempotency_key: str,
    ) -> ClientRunRecord | None:
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                "SELECT * FROM runs WHERE conversation_id=? AND idempotency_key=?",
                (conversation_id, idempotency_key),
            ).fetchone()
        return self._row_to_run(row) if row is not None else None

    def _list_runs(
        self,
        limit: int,
        conversation_id: str | None,
    ) -> builtins.list[ClientRunRecord]:
        resolved_limit = max(1, min(limit, 500))
        query = "SELECT * FROM runs"
        params: builtins.list[object] = []
        if conversation_id:
            query += " WHERE conversation_id=?"
            params.append(conversation_id)
        query += " ORDER BY created_at DESC, run_id DESC LIMIT ?"
        params.append(resolved_limit)
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(query, params).fetchall()
        return [self._row_to_run(row) for row in rows]

    def _record_negotiation_event(self, record: NegotiationEventRecord) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO negotiation_events
                    (event_id, run_id, seq, negotiation_id, kind, round, performative, direction,
                     actor, content_json, decision_action, rationale, created_at, protocol)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.event_id,
                    record.run_id,
                    record.seq,
                    record.negotiation_id,
                    record.kind,
                    record.round,
                    record.performative,
                    record.direction,
                    record.actor,
                    _dump_json(record.content),
                    record.decision_action,
                    record.rationale,
                    record.created_at,
                    record.protocol,
                ),
            )

    def _list_negotiation_events(self, run_id: str) -> builtins.list[NegotiationEventRecord]:
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM negotiation_events WHERE run_id=? ORDER BY seq ASC",
                (run_id,),
            ).fetchall()
        return [
            NegotiationEventRecord(
                event_id=str(row["event_id"]),
                run_id=str(row["run_id"]),
                seq=int(row["seq"]),
                negotiation_id=(str(row["negotiation_id"]) if row["negotiation_id"] else None),
                kind=str(row["kind"]) if row["kind"] else None,
                round=int(row["round"]) if row["round"] is not None else None,
                performative=str(row["performative"]) if row["performative"] else None,
                direction=str(row["direction"]),
                actor=str(row["actor"]),
                content=_load_json(row["content_json"]),
                decision_action=(str(row["decision_action"]) if row["decision_action"] else None),
                rationale=str(row["rationale"]) if row["rationale"] else None,
                created_at=str(row["created_at"]),
                protocol=str(row["protocol"] or PROTOCOL_A2A_T),
            )
            for row in rows
        ]

    def _list_running_runs(self) -> builtins.list[ClientRunRecord]:
        """Synchronous running-run read used by :meth:`list_running_runs`."""
        with self._connection() as connection:
            connection.row_factory = sqlite3.Row
            rows = connection.execute(
                "SELECT * FROM runs WHERE status=? ORDER BY created_at, run_id",
                (RUN_STATUS_RUNNING,),
            ).fetchall()
        return [self._row_to_run(row) for row in rows]

    def _mark_run_interrupted(self, run_id: str) -> None:
        """Synchronous single-run interruption used by :meth:`mark_run_interrupted`."""
        stamp = now_iso()
        with self._connection() as connection:
            connection.execute(
                "UPDATE runs SET status=?, updated_at=?, finished_at=? WHERE run_id=?",
                (RUN_STATUS_INTERRUPTED, stamp, stamp, run_id),
            )

    def _mark_running_interrupted(self) -> int:
        """Mark runs whose owning process is gone as ``interrupted``.

        A live second client process (for example the Web UI while the A2A gateway is running) owns
        its own runs; checking the recorded PID keeps its active runs untouched.
        """
        stamp = now_iso()
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT run_id, owner_pid FROM runs WHERE status=? AND (server_task_id IS NULL OR server_task_id='')",
                (RUN_STATUS_RUNNING,),
            ).fetchall()
            stale = [str(run_id) for run_id, owner_pid in rows if not _pid_alive(int(owner_pid or 0))]
            if not stale:
                return 0
            placeholders = ",".join("?" for _ in stale)
            cursor = connection.execute(
                f"UPDATE runs SET status=?, updated_at=?, finished_at=? WHERE run_id IN ({placeholders})",
                (RUN_STATUS_INTERRUPTED, stamp, stamp, *stale),
            )
            return int(cursor.rowcount)
