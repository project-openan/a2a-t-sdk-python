"""Errors, protocol and session ownership of the negotiation decision providers."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections.abc import Collection
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol, runtime_checkable

from a2a_t.core.metadata import NegotiationContext
from google.adk.sessions.base_session_service import BaseSessionService
from google.adk.sessions.in_memory_session_service import InMemorySessionService
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from shared.models import DecisionBasis, NegotiationDecision, NegotiationProposeView

_LOGGER = logging.getLogger("ran_energy_saving.decision_provider")

_UNSET: Final[object] = object()

#: Per-task prompt inputs of the decision provider. A provider instance lives for one run but is
#: used from several async tasks; ``set_user_request`` and its siblings used to be plain instance
#: state, so one task could overwrite the prompt of another. Context variables give every asyncio
#: task its own value; the instance attributes remain the fallback for callers that set them once.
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

#: ADK application name of the decision model.
CLIENT_APP_NAME = "ran_energy_client"

#: ADK user id used for every client decision session.
CLIENT_USER_ID = "ran-energy-client"

#: Default budget of one manual decision (design §12: five minutes).
DEFAULT_MANUAL_TIMEOUT_SECONDS = 300.0

class DecisionTimeoutError(Exception):
    """The local wait window expired without an operator decision.

    This is not a protocol decision. A provider that keeps waiting uses this exception only to
    notify the UI that another window expired; the flow must never turn it into a message. If it
    escapes to the flow, the wait sink was never installed, which is a wiring error: fail the run
    loudly instead of sending an abort the operator never chose.
    """

    def __init__(
        self,
        *,
        round_number: int,
        window_seconds: float,
        expired_windows: int,
    ) -> None:
        """Describe one expired local window."""
        self.round_number = round_number
        self.window_seconds = window_seconds
        self.expired_windows = expired_windows
        super().__init__(
            f"no operator decision within {window_seconds:g}s (round {round_number}); "
            f"window {expired_windows} expired"
        )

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

#: Default retention of a decision session. Sessions are kept as an audit record of what the
#: decision agent saw and answered; the sweep removes the ones older than this.
DEFAULT_SESSION_RETENTION_DAYS = 7

#: Seconds in one day (retention is configured in days, the sweep compares timestamps).
SECONDS_PER_DAY = 24 * 60 * 60


def build_session_service(db_path: str | None) -> tuple[BaseSessionService, bool]:
    """Return the ADK session service of the decision model.

    A configured database makes decision sessions durable across a restart; an unset path (unit
    tests, an ephemeral run) keeps them in memory, matching the "no client database" behavior of
    the rest of the sample. When the configured database cannot be opened, the provider degrades to
    an in-memory service instead of failing the run: a decision must not depend on the audit store.

    Args:
        db_path: Absolute SQLite path of the client database, or ``None``.

    Returns:
        The session service and whether it is durable.
    """
    if not db_path:
        return InMemorySessionService(), False
    try:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as connection:
            connection.execute("PRAGMA user_version")
        return SqliteSessionService(str(path)), True
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        _LOGGER.warning("decision sessions fall back to in-memory storage: cannot open %s: %s", db_path, exc)
        return InMemorySessionService(), False


@dataclass(frozen=True)
class DecisionSessionStore:
    """One built decision session service and whether it survives a restart."""

    service: BaseSessionService
    durable: bool


class DecisionSessions:
    """Process-level holder of the decision session service.

    Every run used to build its own ``SqliteSessionService``. Construction opens the database
    synchronously and every instance runs the ``CREATE TABLE IF NOT EXISTS`` script on its first
    operation, so a tester batch paid that cost once per run against the same file. The holder
    builds the service once and hands the same instance to every run of the process; sessions stay
    isolated because their ids carry the run scope. Direct provider construction keeps the old
    per-instance behavior, which is what unit tests want.
    """

    def __init__(self, db_path: str | None) -> None:
        """Create one holder; the service is built on first use."""
        self._db_path = db_path
        self._lock = threading.Lock()
        self._store: DecisionSessionStore | None = None

    def get(self) -> DecisionSessionStore:
        """Return the shared store, building it on first use."""
        with self._lock:
            if self._store is None:
                service, durable = build_session_service(self._db_path)
                self._store = DecisionSessionStore(service=service, durable=durable)
            return self._store


def decision_session_prefix(run_id: str) -> str:
    """Return the session-id prefix that belongs to one run."""
    return f"ran-client-{run_id}-"


def _has_session_tables(db_path: str) -> bool:
    """Whether the client database already holds ADK session tables.

    Starting the UI must not create the ADK schema when no decision session was ever stored;
    the tables appear on the first run that persists one.
    """
    try:
        with sqlite3.connect(db_path) as connection:
            row = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sessions'"
            ).fetchone()
    except sqlite3.Error as exc:
        _LOGGER.warning("decision session sweep skipped: %s", exc)
        return False
    return row is not None


async def sweep_stale_sessions(
    db_path: str | None,
    *,
    app_name: str = CLIENT_APP_NAME,
    retention_days: float = DEFAULT_SESSION_RETENTION_DAYS,
    active_run_ids: Collection[str] = (),
) -> int:
    """Delete decision sessions older than the retention window.

    A session is the audit record of one negotiation: the prompts the decision agent received, what
    it answered, and the tool results it saw. The client keeps them for ``retention_days`` and then
    removes them, so the database grows with recent runs only. The age guard also matters because
    two client processes may share one client database: one process must never delete the live
    sessions of the other.

    A long task can stay silent for longer than the retention window, so age alone does not mean
    abandoned: the sessions of every run still present in the run store are kept.

    Args:
        db_path: Absolute SQLite path of the client database, or ``None``.
        app_name: ADK application name owning the sessions.
        retention_days: How long a session is kept after its last update.
        active_run_ids: Runs that are still running; their sessions are never deleted.

    Returns:
        Number of deleted sessions.
    """
    if not db_path or not Path(db_path).is_file():
        return 0
    if not await asyncio.to_thread(_has_session_tables, db_path):
        return 0
    cutoff = time.time() - retention_days * SECONDS_PER_DAY
    try:
        service = SqliteSessionService(str(db_path))
        listing = await service.list_sessions(app_name=app_name)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        _LOGGER.warning("decision session sweep skipped: %s", exc)
        return 0
    active_prefixes = tuple(decision_session_prefix(run_id) for run_id in active_run_ids if run_id)
    deleted = 0
    for session in listing.sessions:
        if session.last_update_time >= cutoff:
            continue
        if active_prefixes and session.id.startswith(active_prefixes):
            continue
        try:
            await service.delete_session(app_name=app_name, user_id=session.user_id, session_id=session.id)
        except Exception as exc:  # noqa: BLE001 - a stale row must not break the startup
            _LOGGER.warning("decision session %s could not be deleted: %s", session.id, exc)
            continue
        deleted += 1
    if deleted:
        _LOGGER.info("deleted %d stale decision session(s) from %s", deleted, db_path)
    return deleted


class DecisionProviderError(RuntimeError):
    """Raised when a provider cannot produce a decision."""


@runtime_checkable
class NegotiationDecisionProvider(Protocol):
    """Decide how the client answers one inbound negotiation proposal.

    Implementations may call an LLM, read a script, or wait for a human. They must return a
    :class:`NegotiationDecision` and must not send protocol messages or change the round.
    """

    async def respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision: ...

