"""Negotiation decision providers of the OSS Agent.

The deterministic client flow never decides a negotiation answer itself: it hands the inbound
``Propose`` to a :class:`NegotiationDecisionProvider` and turns the returned
:class:`~shared.models.NegotiationDecision` into protocol content. Three providers cover the three
integration modes of the design:

* :class:`AdkDecisionProvider` runs the ``ossagent.decision.decision_model`` model call (the
  default, automatic mode);
* :class:`ManualDecisionProvider` waits for a decision submitted by the Web UI.

Every provider is asynchronous. The flow calls ``respond`` once per inbound proposal and uses the
negotiation session for round/performative context; providers never advance rounds themselves.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Collection, Mapping
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Protocol, runtime_checkable

from a2a_t.core.metadata import NegotiationContext
from google.adk.agents import RunConfig
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.apps import App
from google.adk.events import Event as AdkEvent
from google.adk.models.base_llm import BaseLlm
from google.adk.runners import Runner
from google.adk.sessions.base_session_service import BaseSessionService
from google.adk.sessions.in_memory_session_service import InMemorySessionService
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import ValidationError
from shared.adk_tracing import TracePlugin
from shared.json_text import iter_json_objects
from shared.model_factory import build_traced_adk_model
from shared.models import (
    DecisionBasis,
    NegotiationDecision,
    NegotiationProposeView,
    decision_consistency_problem,
)
from shared.trace import trace_scope

from ossagent.decision.manual_answer import asks_for_confirmation, missing_item_labels
from ossagent.decision.policy import MUTABLE_FIELDS, ClientPolicy

_LOGGER = logging.getLogger("ran_energy_saving.decision_provider")

#: Sentinel distinguishing "this task never set a value" from an explicit ``None``.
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

#: Corrective user turn sent once when a live model answers with prose instead of a decision.
DECISION_RETRY_PROMPT = (
    "Your previous message did not contain a valid NegotiationDecision JSON object. "
    "Return exactly one JSON object with the decision fields and nothing else: no reasoning, "
    "markdown fences, or prose outside the JSON."
)

#: String fields of a decision. A model sometimes copies ``filled_params`` into one of them; the
#: parser unwraps a single-value object instead of discarding an otherwise valid decision.
_STRING_DECISION_FIELDS: Final[tuple[str, ...]] = (
    "confirmed_intent",
    "feasibility_summary",
)


def _decision_retry_prompt(problem: str = "") -> str:
    """Build the corrective turn, naming the invalid field when the parser knows it.

    A generic "no valid JSON" retry is useless for a model that did return JSON but put an object
    in a string field: the model believes it is correct and repeats the same message. Naming the
    field and its expected type is what makes the retry actionable.
    """
    detail = f" The invalid part was: {problem}." if problem else ""
    return (
        f"{DECISION_RETRY_PROMPT}{detail} confirmed_intent, feasibility_summary and "
        "counter_proposal are JSON strings; filled_params and counter_params are JSON objects "
        "mapping exact Task-T parameter names to strings."
    )


#: Corrective user turn sent once when a decision contradicts itself (for example ``reject`` with
#: a filled plan). The model must choose one action; the provider never guesses which field it meant.
DECISION_CONSISTENCY_PROMPT: Final[str] = (
    "Your previous decision is self-contradictory: it returned action reject or abort together "
    "with fields that state an agreed plan (filled_params, counter_proposal, counter_params, "
    "confirmed_intent or feasibility_summary). Return one consistent NegotiationDecision JSON "
    "object and nothing else. Either use accept/counter and keep the fields that state the plan, "
    "or use reject/abort and omit every field that states a plan."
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


def _original_request_block(user_request: str | None) -> str:
    """Render the original operator request, or nothing."""
    return f"Original user request:\n{user_request}\n\n" if user_request else ""


def _current_task_t_block(current_task_t: str | None) -> str:
    """Render the Task-T this run actually dispatched, or nothing."""
    if not (current_task_t and current_task_t.strip()):
        return ""
    return (
        "Current dispatched Task-T (the Task-T this run actually sent; for a Modify it is the "
        "corrected form of the request):\n"
        f"{current_task_t.strip()}\n\n"
        "Keep the current Task-T's time-window boundaries and entity values when answering "
        "this proposal unless the proposal explicitly changes them. Do not rebuild the target "
        "from the original user request when the current Task-T corrected it.\n\n"
    )


def _conversation_context_block(conversation_context: str | None) -> str:
    """Render the earlier turns of this client conversation, or nothing."""
    if not (conversation_context and conversation_context.strip()):
        return ""
    return f"Conversation context (earlier turns):\n{conversation_context.strip()}\n\n"


def build_decision_instruction(
    base: str,
    *,
    user_request: str | None = None,
    current_task_t: str | None = None,
    conversation_context: str | None = None,
    decision_basis: DecisionBasis | None = None,
    policy: ClientPolicy | None = None,
) -> str:
    """Build the agent instruction: the fixed output contract plus the per-run facts.

    These blocks are constant for a run. Putting them in the instruction keeps them out of the
    session event log, so a multi-round negotiation does not replay the shared principles once per
    earlier round. The per-turn proposal facts stay in the user prompt.
    """
    blocks = (
        base.strip(),
        _original_request_block(user_request).rstrip(),
        _current_task_t_block(current_task_t).rstrip(),
        _conversation_context_block(conversation_context).rstrip(),
        _decision_basis_block(decision_basis).rstrip(),
        _policy_block(policy).rstrip(),
    )
    return "\n\n".join(block for block in blocks if block)


def build_decision_prompt(
    propose: NegotiationProposeView,
    session: NegotiationContext,
    *,
    user_request: str | None = None,
    current_task_t: str | None = None,
    conversation_context: str | None = None,
    decision_basis: DecisionBasis | None = None,
    policy: ClientPolicy | None = None,
    include_static_blocks: bool = True,
) -> str:
    """Build the user message handed to the ADK decision agent for one proposal.

    The prompt carries facts only: the proposal and the server options, plus the per-run facts
    when ``include_static_blocks`` is true. Negotiation rules live in the decision basis
    (:mod:`ossagent.decision.principles`) and the output contract lives in the instruction, so a
    rule is never restated per turn. Dynamic instruction mode moves the per-run facts to the
    instruction and passes ``include_static_blocks=False``; the legacy prompt mode keeps them here.

    The original user request matters for target/feasibility proposals: their rendered content
    states the conflict but not the concrete throughput target, so a model without the request
    cannot propose a corrected, non-overlapping target and tends to loop through the tools. The
    conversation context carries earlier turns so a follow-up keeps the same intent. The decision
    basis (shared principles plus optional case conditions) is the client's own acceptance ground.
    """
    static = (
        f"{_original_request_block(user_request)}"
        f"{_current_task_t_block(current_task_t)}"
        f"{_conversation_context_block(conversation_context)}"
        f"{_decision_basis_block(decision_basis)}"
        f"{_policy_block(policy)}"
        if include_static_blocks
        else ""
    )
    options = ""
    if propose.options is not None and propose.options.options:
        values = "; ".join(option.value for option in propose.options.options if option.value)
        options = f"Server options for {propose.options.field}: {values}\n\n"
    pure_confirmation = _pure_confirmation(propose)
    pure_fact = (
        "Standard-A2A confirmation question: yes. It names no alternative plan.\n"
        if pure_confirmation
        else ""
    )
    return (
        "Answer the following A2A-T negotiation proposal.\n"
        f"Negotiation type: {propose.kind}\n"
        f"Round: {session.round} of {session.max_rounds}\n"
        f"Proposal template: {propose.template_uri or 'unknown'}\n"
        f"{static}"
        "Proposal content:\n"
        f"{propose.content}\n\n"
        f"{options}"
        f"{pure_fact}"
    )


def _decision_basis_block(basis: DecisionBasis | None) -> str:
    """Render the optional client decision basis of one tester run, or nothing.

    A run without a basis must keep the historical prompt byte for byte, so the whole section is
    omitted rather than rendered empty.
    """
    if basis is None:
        return ""
    principles = basis.principles.strip() or "(none)"
    conditions = basis.client_conditions.strip() or "(none)"
    version = basis.principles_version.strip()
    heading = "Client decision basis (shared negotiation principles"
    heading += f", version {version})" if version else ")"
    return (
        f"{heading}:\n"
        f"{principles}\n\n"
        "Case-specific client conditions:\n"
        f"{conditions}\n\n"
        "Case-specific client conditions take precedence over the shared negotiation "
        "principles.\n\n"
    )


def _policy_block(policy: ClientPolicy | None) -> str:
    """Render the static client acceptance policy of one run.

    The policy never changes during a run. A tool that returns it makes a non-converging model
    call it again and again, so the values live in the prompt instead.
    """
    floor = policy.min_throughput_mbps if policy is not None else None
    floor_text = f"{floor:g} Mbps" if floor is not None else "none configured"
    return (
        "Client acceptance policy:\n"
        f"- Hard floor on guaranteed throughput: {floor_text}.\n"
        "- Task-T fields a negotiation may change: "
        f"{', '.join(MUTABLE_FIELDS)}.\n\n"
    )


def _pure_confirmation(propose: NegotiationProposeView) -> bool:
    """Return whether the proposal is a plan-less pure-A2A confirmation question."""
    parameters = propose.parameters
    return isinstance(parameters, Mapping) and parameters.get("pureConfirmation") is True


def build_manual_answer_prompt(
    propose: NegotiationProposeView,
    session: NegotiationContext,
    answer: str,
    *,
    user_request: str | None = None,
    conversation_context: str | None = None,
    include_static_blocks: bool = True,
) -> str:
    """Build the prompt that structures one engineer's manual answer into a decision.

    The engineer's words are the source of truth; the model only maps them onto the proposal's
    negotiation shape. For an information proposal it must put every supplied value into
    ``filled_params`` under the exact Task-T parameter name (the client flow merges them into the
    agreed Task-T on Accept). For target/feasibility it uses an Accept whose
    ``confirmed_intent`` / ``feasibility_summary`` carries the engineer's wording and whose
    ``filled_params`` carries any new target. A2A-T has no counter performative.

    ``include_static_blocks`` mirrors :func:`build_decision_prompt`: dynamic instruction mode
    passes ``False`` because the instruction already carries the request and earlier turns.
    """
    original = _original_request_block(user_request) if include_static_blocks else ""
    history = _conversation_context_block(conversation_context) if include_static_blocks else ""
    required_items = missing_item_labels(propose.content)
    items_block = (
        "Parsed required items:\n" + "\n".join(f"- {item}" for item in required_items) + "\n\n"
        if required_items
        else ""
    )
    if propose.kind == "information":
        action_rule = (
            "The engineer is supplying missing information: use action=accept and put every value "
            "the engineer supplied into filled_params, keyed by the exact Task-T parameter name "
            "(for example guaranteedThroughputTarget). Write guaranteedThroughputTarget in the "
            "Task-T form {HH:MM-HH:MM,NMbps}; a full-period rate becomes {00:00-24:00,NMbps}. If "
            "the engineer explicitly refuses, use action=reject. Do not use action=counter for an "
            "information proposal."
        )
    else:
        action_rule = (
            "The engineer is answering a target/feasibility proposal. Use action=accept with the "
            "engineer's wording in confirmed_intent for a target proposal or feasibility_summary for "
            "a feasibility proposal. Put any new guaranteedThroughputTarget in filled_params. There "
            "is no counter action in A2A-T: a revised plan is still an accept. If the engineer "
            "refuses, use action=reject."
        )
    return (
        "Structure the engineer's manual answer to an A2A-T negotiation proposal.\n"
        f"Negotiation type: {propose.kind}\n"
        f"Round: {session.round} of {session.max_rounds}\n"
        f"Proposal template: {propose.template_uri or 'unknown'}\n"
        f"{original}"
        f"{history}"
        "Proposal content:\n"
        f"{propose.content}\n\n"
        f"{items_block}"
        "Engineer's manual answer:\n"
        f"{answer.strip()}\n\n"
        f"{action_rule}\n"
        "Use only values the engineer actually supplied; never invent a missing value. "
        "The Original user request is context only: never copy a value from it into "
        "filled_params unless the engineer's manual answer above also states that value."
    )


class AdkDecisionProvider:
    """Decision provider backed by the ``ossagent.decision.decision_model`` model call.

    The provider keeps one ADK session per (run, negotiation) pair, so the model sees the previous
    proposals and decisions of the same negotiation without inheriting another run's history.
    Sessions live in the client database when one is configured and in memory otherwise; a durable
    session stays as an audit record for the configured retention window (see
    :func:`sweep_stale_sessions`). The structured
    ``NegotiationDecision`` is read from the final event's ``output`` when ADK parsed it and from the
    final text content otherwise.
    """

    def __init__(
        self,
        agent: Any | None = None,
        *,
        model: Any | None = None,
        app_name: str = CLIENT_APP_NAME,
        user_id: str = CLIENT_USER_ID,
        fallback_decision: NegotiationDecision | None = None,
        user_request: str | None = None,
        conversation_context: str | None = None,
        session_db_path: str | None = None,
        agent_factory: Callable[[BaseLlm], Any] | None = None,
        policy: ClientPolicy | None = None,
        max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
        run_id: str = "",
        sessions: DecisionSessions | None = None,
        static_blocks_in_instruction: bool = True,
    ) -> None:
        """Create one ADK-backed provider.

        Args:
            agent: Pre-built ADK model object; defaults to
                ``ossagent.decision.decision_model.build_decision_model`` with the configured model.
            model: Model override used when ``agent`` is not supplied (the fake model in tests).
            app_name: ADK application name.
            user_id: ADK user id of every decision session.
            fallback_decision: Decision returned when the model output cannot be parsed; ``None``
                raises :class:`DecisionProviderError` instead.
            user_request: Original natural-language request of the run; included in every decision
                prompt so target/feasibility proposals can be resolved without guessing.
            conversation_context: Recent turns of the same client conversation; included in every
                decision prompt so a follow-up keeps the earlier intent.
            session_db_path: Absolute SQLite path of the client database holding the decision
                sessions; ``None`` keeps them in memory. An unopenable path degrades to memory
                with a logged warning (see :func:`build_session_service`).
            agent_factory: builder of the decision model from the configured model, supplied by
                the composition root.
            policy: Static client acceptance policy stated in every decision prompt.
            max_tool_calls: Tool responses one decision turn may consume before the provider asks
                the model for its answer instead of another call.
            run_id: Client run id. It scopes the ADK session id, so two runs that reuse the same
                wire negotiation id never share model history. An empty id gives this provider
                instance a private scope instead of falling back to a process constant.
            sessions: process-level decision session holder. When supplied, every run of the
                process shares one session service; when omitted, this provider builds its own
                (direct construction and unit tests).
            static_blocks_in_instruction: put the per-run facts (original request, dispatched
                Task-T, earlier turns, decision basis, policy) in a dynamic ADK instruction
                instead of every turn's prompt. The instruction is not part of the session event
                log, so a multi-round negotiation does not replay it. Ignored when ``agent`` is
                supplied: the provider does not rewrite a caller's agent.

        Raises:
            ValueError: when neither ``agent`` nor ``agent_factory`` is supplied.
        """
        built_by_factory = agent is None
        if built_by_factory:
            if agent_factory is None:
                raise ValueError(
                    "AdkDecisionProvider needs an agent or an agent_factory; the OSS Agent "
                    "decision model is part of ossagent.decision."
                )
            agent = agent_factory(build_traced_adk_model(model=model))
        # A caller-supplied agent keeps its own instruction, and an agent that already uses an
        # InstructionProvider cannot be composed safely: both fall back to the legacy prompt.
        # Production builds a plain-string agent here and gets the dynamic one.
        current_instruction = getattr(agent, "instruction", None)
        can_compose = built_by_factory and isinstance(current_instruction, str)
        self._static_blocks_in_instruction = static_blocks_in_instruction and can_compose
        self._base_instruction = current_instruction if can_compose else ""
        if self._static_blocks_in_instruction:
            agent.instruction = self._render_instruction
        # The trace plugin is attached through the ``App`` (the ``plugins=`` runner argument is
        # deprecated). Nothing in the decision path depends on it.
        app = App(name=app_name, root_agent=agent, plugins=[TracePlugin()])
        if sessions is not None:
            store = sessions.get()
        else:
            service, durable = build_session_service(session_db_path)
            store = DecisionSessionStore(service=service, durable=durable)
        # ``auto_create_session`` replaces the previous "remember which ids I created" set: a
        # durable store may already hold the session (a restarted process), and creating it again
        # raises ``AlreadyExistsError``.
        self._runner = Runner(
            app=app,
            app_name=app_name,
            session_service=store.service,
            auto_create_session=True,
        )
        self._user_id = user_id
        # A run is the conversation boundary: the same vendor negotiation id may repeat in another
        # run, so the ADK session id carries the run scope. Without one, this provider instance is
        # the scope; it must never collapse to a process constant.
        self._session_scope = run_id.strip() or uuid.uuid4().hex
        self._fallback = fallback_decision
        self._user_request = user_request
        self._current_task_t: str | None = None
        self._conversation_context = conversation_context
        self._decision_basis: DecisionBasis | None = None
        self._durable_sessions = store.durable
        self._policy = policy
        self._max_tool_calls = max(1, max_tool_calls)
        # The invocation-level bound covers the no-tool case the tool budget cannot see: a model
        # that keeps producing non-final events without ever answering.
        has_tools = bool(getattr(agent, "tools", None))
        self._max_llm_calls = (
            max(DECISION_MAX_LLM_CALLS, self._max_tool_calls + 2) if has_tools else DECISION_MAX_LLM_CALLS
        )
        self._tool_calls_this_turn = 0

    @property
    def tool_calls_this_turn(self) -> int:
        """Return how many tool responses the most recent decision turn consumed."""
        return self._tool_calls_this_turn

    def set_conversation_context(self, conversation_context: str | None) -> None:
        """Set the recent-turn block used by the next decision prompts in this task."""
        self._conversation_context = conversation_context
        _CONVERSATION_CONTEXT.set(conversation_context)

    def set_user_request(self, user_request: str | None) -> None:
        """Set the natural-language request used by the next decision prompts in this task."""
        self._user_request = user_request
        _USER_REQUEST.set(user_request)

    def set_current_task_t(self, task_t: str | None) -> None:
        """Set the Task-T this task actually dispatched; ``None`` clears it.

        A Modify run may correct the operator text before sending (for example overlapping time
        windows). The decision model must keep that corrected form, so the flow hands the rendered
        Task-T to the provider before any proposal can arrive.
        """
        self._current_task_t = task_t
        _CURRENT_TASK_T.set(task_t)

    def _current_user_request(self) -> str | None:
        """Return this task's request, falling back to the construction-time value."""
        value = _USER_REQUEST.get()
        if value is _UNSET:
            return self._user_request
        return value if isinstance(value, str) else None

    def _current_dispatched_task_t(self) -> str | None:
        """Return this task's dispatched Task-T, falling back to the instance value."""
        value = _CURRENT_TASK_T.get()
        if value is _UNSET:
            return self._current_task_t
        return value if isinstance(value, str) else None

    def _current_conversation_context(self) -> str | None:
        """Return this task's recent-turn block, falling back to the instance value."""
        value = _CONVERSATION_CONTEXT.get()
        if value is _UNSET:
            return self._conversation_context
        return value if isinstance(value, str) else None

    def set_decision_basis(self, basis: DecisionBasis | None) -> None:
        """Set the client decision basis used by the next prompts in this task."""
        self._decision_basis = basis
        _DECISION_BASIS.set(basis)

    def _current_decision_basis(self) -> DecisionBasis | None:
        """Return this task's decision basis, falling back to the instance value."""
        value = _DECISION_BASIS.get()
        if value is _UNSET:
            return self._decision_basis
        return value if isinstance(value, DecisionBasis) else None

    def _render_instruction(self, _context: ReadonlyContext) -> str:
        """Render the dynamic instruction with this run's constant facts.

        ADK resolves an ``InstructionProvider`` on every model call and does not append it to the
        session events, so the blocks are sent once per call instead of accumulating in history.
        """
        return build_decision_instruction(
            self._base_instruction,
            user_request=self._current_user_request(),
            current_task_t=self._current_dispatched_task_t(),
            conversation_context=self._current_conversation_context(),
            decision_basis=self._current_decision_basis(),
            policy=self._policy,
        )

    def grounding_text(self) -> str:
        """Return the operator text a pure A2A answer may use as a grounding source.

        The pure hop has no structured baseline: the answer is sanitized against the operator's
        original request and the vendor's question only.
        """
        request = self._current_user_request() or ""
        context = self._current_conversation_context() or ""
        return "\n".join(part for part in (request, context) if part.strip())

    @property
    def runner(self) -> Runner:
        """The ADK runner serving the decision agent (test hook)."""
        return self._runner

    @property
    def durable_sessions(self) -> bool:
        """Whether decision sessions are persisted in the client database."""
        return self._durable_sessions

    async def respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Run the ADK agent over one proposal and return its structured decision.

        The run is executed under ``trace_scope`` (``client`` role, negotiation context, decision
        agent stage) so its LLM/tool spans are tagged with the negotiation they belong to.
        """
        with trace_scope(
            role="client",
            context_id=propose.context_id or propose.negotiation_id,
            stage="client_decision_agent",
        ):
            return await self._respond(propose, session)

    async def _respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Run the decision agent and parse its structured decision."""
        session_id = self._session_id(propose.negotiation_id)
        # The runner creates the session on first use (``auto_create_session``) and reuses it on
        # later rounds, so the agent still sees the previous proposals of this negotiation.

        final_event = await self._run_turn(
            session_id,
            build_decision_prompt(
                propose,
                session,
                user_request=self._current_user_request(),
                current_task_t=self._current_dispatched_task_t(),
                conversation_context=self._current_conversation_context(),
                decision_basis=self._current_decision_basis(),
                policy=self._policy,
                include_static_blocks=not self._static_blocks_in_instruction,
            ),
        )
        if final_event is None:
            # An empty generation can arrive as no event at all. Give the model the same single
            # corrective turn an unparseable answer gets before failing the decision.
            final_event = await self._run_turn(
                session_id,
                _decision_retry_prompt("the model returned no response"),
            )
            if final_event is None:
                return self._fallback_or_raise("The ADK agent produced no final response.")

        parsed = _decision_from_event(final_event)
        decision = parsed.decision
        problem = (
            decision_consistency_problem(decision) if decision is not None else None
        )
        if decision is not None and problem is None:
            return decision
        if decision is None:
            _log_unparseable_decision("decision model", final_event, parsed.problem)
            retry_prompt = _decision_retry_prompt(parsed.problem)
        else:
            _LOGGER.warning("decision model returned a self-contradictory decision: %s", problem)
            retry_prompt = DECISION_CONSISTENCY_PROMPT

        # One corrective turn in the same ADK session is much cheaper than failing the run: a live
        # gateway may drop ``response_format``, and a model can slip between action and fields after
        # reasoning correctly. If the retry is still unusable, the caller gets the error.
        retry_event = await self._run_turn(session_id, retry_prompt)
        retried_parsed = _DecisionParse(None)
        if retry_event is not None:
            retried_parsed = _decision_from_event(retry_event)
            retried = retried_parsed.decision
            retried_problem = (
                decision_consistency_problem(retried) if retried is not None else None
            )
            if retried is not None and retried_problem is None:
                return retried
            if retried is None:
                _log_unparseable_decision(
                    "decision retry", retry_event, retried_parsed.problem
                )
            else:
                _LOGGER.warning(
                    "decision retry stayed self-contradictory: %s", retried_problem
                )
        if problem is not None:
            return self._fallback_or_raise(
                "The ADK agent produced a self-contradictory NegotiationDecision "
                f"({problem})."
            )
        detail = retried_parsed.problem or parsed.problem
        suffix = f" ({detail})" if detail else ""
        return self._fallback_or_raise(
            f"The ADK agent produced no parseable NegotiationDecision{suffix}."
        )

    async def structure_answer(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
        answer: str,
    ) -> NegotiationDecision | None:
        """Structure one engineer's manual answer into a ``NegotiationDecision``.

        Returns ``None`` when the model cannot produce a usable decision. The caller shows the
        result as a preview; this method never submits anything on its own.
        """
        if not isinstance(answer, str) or not answer.strip():
            return None
        with trace_scope(
            role="client",
            context_id=propose.context_id or propose.negotiation_id,
            stage="client_manual_answer",
        ):
            return await self._structure_answer(propose, session, answer)

    async def _structure_answer(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
        answer: str,
    ) -> NegotiationDecision | None:
        """Run the decision agent over the proposal plus the engineer's manual answer."""
        # A separate session keeps the manual-answer turn from being replayed as an automatic
        # decision turn on the next proposal; the negotiation id still scopes the audit trace.
        session_id = f"{self._session_id(propose.negotiation_id)}-manual-answer-{session.round}"
        try:
            final_event = await self._run_turn(
                session_id,
                build_manual_answer_prompt(
                    propose,
                    session,
                    answer,
                    user_request=self._current_user_request(),
                    conversation_context=self._current_conversation_context(),
                    include_static_blocks=not self._static_blocks_in_instruction,
                ),
            )
            if final_event is None:
                return None
            parsed = _decision_from_event(final_event)
            decision = parsed.decision
            if decision is None:
                retry_event = await self._run_turn(
                    session_id, _decision_retry_prompt(parsed.problem)
                )
                if retry_event is not None:
                    decision = _decision_from_event(retry_event).decision
        except DecisionProviderError as exc:
            # Structuring a manual answer is a best-effort preview; the engineer's own text is
            # still submitted. A model error must not turn the preview into a failed request.
            _LOGGER.warning("manual answer could not be structured: %s", exc)
            return None
        return _validated_manual_decision(propose, decision)

    async def _run_turn(self, session_id: str, text: str) -> AdkEvent | None:
        """Run one user turn in an existing session and return its final event."""
        self._tool_calls_this_turn = 0
        final_event: AdkEvent | None = None
        exhausted = False
        async with aclosing(self._run_turn_events(session_id, text)) as events:
            async for event in events:
                if _is_tool_response(event):
                    self._tool_calls_this_turn += 1
                    if self._tool_calls_this_turn >= self._max_tool_calls:
                        exhausted = True
                        break
                if event.is_final_response():
                    final_event = event
        if not exhausted:
            _raise_on_model_error(final_event)
            return final_event
        _LOGGER.warning(
            "decision agent consumed %d tool responses without answering; forcing a final answer",
            self._tool_calls_this_turn,
        )
        # One forced turn in the same session: the model already has every tool result it asked
        # for, so the only remaining move is the decision itself. A tool response here is ignored
        # rather than looped on; the caller's fallback handles a model that still refuses.
        async with aclosing(self._run_turn_events(session_id, DECISION_TOOL_BUDGET_PROMPT)) as events:
            async for event in events:
                if _is_tool_response(event):
                    break
                if event.is_final_response():
                    final_event = event
        _raise_on_model_error(final_event)
        return final_event

    def _run_turn_events(self, session_id: str, text: str) -> AsyncGenerator[AdkEvent, None]:
        """Return the raw ADK event stream of one user turn."""
        return self._runner.run_async(
            user_id=self._user_id,
            session_id=session_id,
            new_message=types.Content(role="user", parts=[types.Part(text=text)]),
            run_config=RunConfig(max_llm_calls=self._max_llm_calls),
        )

    def _session_id(self, negotiation_id: str) -> str:
        """Return the ADK session id of one negotiation session of this run."""
        return f"{decision_session_prefix(self._session_scope)}{negotiation_id}"

    def _fallback_or_raise(self, message: str) -> NegotiationDecision:
        """Return the configured fallback decision or raise a provider error."""
        if self._fallback is not None:
            return self._fallback
        raise DecisionProviderError(message)


def _raise_on_model_error(event: AdkEvent | None) -> None:
    """Raise named model error carried by a final event, if any.

    ADK treats an error response as a normal final event (``is_final_response()`` is true for a
    non-partial event with ``error_code``). Such an event is not a formatting mistake: a corrective
    turn cannot fix a token limit or an empty generation, and reporting it as "no decision"
    hides the real cause from the run error.
    """
    if event is None or not event.error_code:
        return
    detail = f": {event.error_message}" if event.error_message else ""
    raise DecisionProviderError(f"The ADK model failed ({event.error_code}){detail}")


def _is_tool_response(event: AdkEvent) -> bool:
    """Return whether one ADK event carries the result of a tool call."""
    content = event.content
    if content is None:
        return False
    return any(part.function_response is not None for part in content.parts or ())


def _log_unparseable_decision(label: str, event: AdkEvent, problem: str = "") -> None:
    """Log why a model turn yielded no decision, plus its raw text (truncated).

    The validation detail is the actionable part and must not be truncated: in the live run it
    named ``confirmed_intent`` while the first 300 raw characters stopped before that field. Only
    the raw copy is capped.
    """
    reason = f" ({problem})" if problem else ""
    raw = _event_text(event)
    if raw:
        _LOGGER.warning("%s returned no usable NegotiationDecision%s: %s", label, reason, raw[:300])
    else:
        _LOGGER.warning("%s returned no usable NegotiationDecision%s", label, reason)


def _event_text(event: AdkEvent) -> str:
    """Return the text content of one ADK final event."""
    content = event.content
    if content is None:
        return ""
    return " ".join(
        part.text for part in content.parts or () if part.text and not part.thought
    ).strip()


def _validated_manual_decision(
    propose: NegotiationProposeView,
    decision: NegotiationDecision | None,
) -> NegotiationDecision | None:
    """Return the structured decision only when it can actually answer the proposal kind.

    An information answer must become an Accept carrying the supplied values; a counter text is
    not merged by the sample server, so returning it would loop the negotiation. A question that
    only asks the client to confirm a plan is the exception: the answer is the agreement itself and
    carries no Task-T value. A target or feasibility counter must carry a concrete plan (or at
    least the engineer's proposal text).
    """
    if decision is None:
        return None
    kind = propose.kind
    if kind == "information":
        if decision.action == "counter":
            return None
        if (
            decision.action == "accept"
            and not decision.filled_params
            and not asks_for_confirmation(propose.content)
        ):
            return None
    elif kind in {"target", "feasibility"}:
        if decision.action == "counter" and not (decision.counter_params or decision.counter_proposal):
            return None
    return decision


@dataclass(frozen=True)
class _DecisionParse:
    """One model turn read as a decision, or the reason it could not be read."""

    decision: NegotiationDecision | None
    problem: str = ""


def _decision_from_event(event: AdkEvent) -> _DecisionParse:
    """Read a ``NegotiationDecision`` from one ADK final event's declared content.

    ADK only hands back a parsed object when the agent sets ``output_key``; this agent does not,
    so the response is read from the final text. Thought parts are reasoning, not the answer, and
    are never scanned.

    ``problem`` explains a turn that carried a decision-shaped object the schema rejected (for
    example a ``confirmed_intent`` object). It is kept so the retry prompt and the final error can
    name the actual field instead of reporting a generic "no JSON".
    """
    content = event.content
    if content is None:
        return _DecisionParse(None, "the final response carried no content")
    problem = ""
    for part in content.parts or ():
        if not part.text or part.thought:
            continue
        parsed = _parse_decision_json(part.text)
        if parsed.decision is not None:
            return parsed
        problem = parsed.problem or problem
    return _DecisionParse(None, problem)


def _parse_decision_json(text: str) -> _DecisionParse:
    """Parse one JSON decision text, tolerating code fences and surrounding prose."""
    problem = ""
    for payload, _raw in iter_json_objects(text):
        parsed = _parse_decision_payload(payload)
        if parsed.decision is not None:
            return parsed
        problem = parsed.problem or problem
    return _DecisionParse(None, problem)


def _parse_decision_payload(payload: Mapping[str, object]) -> _DecisionParse:
    """Validate one object after the narrow shape tolerance of :func:`_normalized_payload`."""
    try:
        return _DecisionParse(
            NegotiationDecision.model_validate(_normalized_payload(payload))
        )
    except ValidationError as exc:
        return _DecisionParse(None, _validation_problem(exc))


def _normalized_payload(payload: Mapping[str, object]) -> dict[str, object]:
    """Unwrap a single-value object in a string field, when doing so is unambiguous.

    A live model sometimes copies ``filled_params`` into ``confirmed_intent`` /
    ``feasibility_summary``. When the object has exactly one string value, that value *is* the
    string the schema asked for. If ``filled_params`` carries the same key with a different value,
    the turn states two different plans; it is left invalid so the error names the field instead of
    silently choosing one.
    """
    normalized = dict(payload)
    filled = payload.get("filled_params")
    filled_map = filled if isinstance(filled, Mapping) else {}
    for field in _STRING_DECISION_FIELDS:
        value = normalized.get(field)
        if not isinstance(value, Mapping) or len(value) != 1:
            continue
        key, only = next(iter(value.items()))
        if not isinstance(only, str) or not only.strip():
            continue
        if key in filled_map:
            existing = filled_map[key]
            if not isinstance(existing, str) or existing.strip() != only.strip():
                continue
        normalized[field] = only.strip()
    return normalized


def _validation_problem(exc: ValidationError) -> str:
    """Render the first few validation errors as field + message + actual type."""
    errors = exc.errors()
    if not errors:
        return str(exc)
    parts: list[str] = []
    for error in errors[:3]:
        location = ".".join(str(part) for part in error.get("loc", ())) or "<root>"
        message = str(error.get("msg") or "invalid value")
        value = error.get("input")
        parts.append(f"field '{location}': {message} (got {type(value).__name__})")
    return "; ".join(parts)


class ConfirmingDecisionProvider:
    """Wrap a decision provider with a human confirmation step.

    The inner provider (the ADK decision agent) produces the recommendation. The flow waits for it
    before opening the page's confirmation card, so the engineer always sees the analysis and the
    concrete answer together. The recommendation is published through the sink; the decision that
    finally leaves the client is always the submitted one.

    There is no separate recommendation budget: the model call is bounded by the configured LLM
    transport timeout. A failed or timed-out recommendation is published as ``None`` and the page
    still opens the manual card, so an agent failure never takes the decision away.

    Attributes:
        timeout_seconds: Human wait budget, forwarded to the manual provider.
        pending: Whether a confirmation is expected or already submitted.
        last_recommendation_error: Reason the last recommendation failed, ``None`` when it worked.
    """

    def __init__(
        self,
        inner: NegotiationDecisionProvider,
        *,
        timeout_seconds: float = DEFAULT_MANUAL_TIMEOUT_SECONDS,
        keep_waiting: bool = True,
    ) -> None:
        """Create one confirming provider around the agent provider.

        ``keep_waiting`` controls the human window only: the local window is an observation budget
        and never ends the negotiation. It defaults to the A2A-T behaviour.
        """
        self._inner = inner
        self._manual = ManualDecisionProvider(
            timeout_seconds=timeout_seconds,
            keep_waiting=keep_waiting,
        )
        self._sink: Callable[[NegotiationDecision | None, NegotiationProposeView, Any], None] | None = None
        self._last_recommendation_error: str | None = None

    @property
    def last_recommendation_error(self) -> str | None:
        """Reason the last recommendation failed, ``None`` when it produced a decision."""
        return self._last_recommendation_error

    @property
    def timeout_seconds(self) -> float:
        """Human wait budget in seconds."""
        return self._manual.timeout_seconds

    @property
    def pending(self) -> bool:
        """Whether a confirmation is expected or already submitted."""
        return self._manual.pending

    @property
    def structurer(self) -> AdkDecisionProvider | None:
        """The inner ADK provider when this confirmation wraps one, else ``None``."""
        return self._inner if isinstance(self._inner, AdkDecisionProvider) else None

    def set_recommendation_sink(
        self,
        sink: Callable[[NegotiationDecision | None, NegotiationProposeView, Any], None] | None,
    ) -> None:
        """Install the callback invoked before the human wait.

        The callback receives the agent recommendation, or ``None`` when the recommendation failed;
        :attr:`last_recommendation_error` carries the reason in that case.
        """
        self._sink = sink

    def set_wait_sink(self, sink: Callable[[DecisionTimeoutError], None] | None) -> None:
        """Install the callback invoked when a local wait window expires (advisory only)."""
        self._manual.set_wait_sink(sink)

    def set_conversation_context(self, conversation_context: str | None) -> None:
        """Forward the conversation context to the inner decision provider."""
        setter = getattr(self._inner, "set_conversation_context", None)
        if callable(setter):
            setter(conversation_context)

    def set_user_request(self, user_request: str | None) -> None:
        """Forward the natural-language request to the inner decision provider."""
        setter = getattr(self._inner, "set_user_request", None)
        if callable(setter):
            setter(user_request)

    def set_current_task_t(self, task_t: str | None) -> None:
        """Forward the dispatched Task-T to the inner decision provider."""
        setter = getattr(self._inner, "set_current_task_t", None)
        if callable(setter):
            setter(task_t)

    def set_decision_basis(self, basis: DecisionBasis | None) -> None:
        """Forward the client decision basis to the inner decision provider."""
        setter = getattr(self._inner, "set_decision_basis", None)
        if callable(setter):
            setter(basis)

    def submit(self, decision: NegotiationDecision) -> None:
        """Hand the engineer's decision to the waiting flow."""
        self._manual.submit(decision)

    async def respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Publish the recommendation, then wait for the engineer's decision.

        The card opens only after the recommendation attempt completes. A successful
        recommendation is published as-is; a failed one is published as ``None`` with
        :attr:`last_recommendation_error` set. The engineer can then confirm, override or refuse.
        """
        self._last_recommendation_error = None
        recommendation = await self._recommend(propose, session)
        if self._sink is not None:
            self._sink(recommendation, propose, session)
        return await self._manual.wait_for_operator(propose, session)

    async def _recommend(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision | None:
        """Run one advisory recommendation turn; failures become ``None`` with the reason."""
        try:
            return await self._inner.respond(propose, session)
        except Exception as exc:  # noqa: BLE001 - the engineer is the authority, not the model
            _LOGGER.warning(
                "decision recommendation unavailable: %s: %s",
                type(exc).__name__,
                exc,
            )
            self._last_recommendation_error = f"{type(exc).__name__}: {exc}"
            return None

class ManualDecisionProvider:
    """Decision provider waiting for a decision submitted by a human (Web UI).

    ``submit`` may be called before or while ``respond`` waits. ``keep_waiting`` separates the two
    policies: A2A-T keeps waiting after a window expires and only notifies the page, while the pure
    hop keeps its legacy single-window abort (which it maps to an empty answer and never sends).
    """

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_MANUAL_TIMEOUT_SECONDS,
        keep_waiting: bool = False,
    ) -> None:
        """Create one manual provider with the given decision budget."""
        self._timeout_seconds = timeout_seconds
        self._keep_waiting = keep_waiting
        self._queue: asyncio.Queue[NegotiationDecision] = asyncio.Queue()
        self._waiting = False
        self._on_window_expired: Callable[[DecisionTimeoutError], None] | None = None

    @property
    def timeout_seconds(self) -> float:
        """Decision budget in seconds."""
        return self._timeout_seconds

    @property
    def keep_waiting(self) -> bool:
        """Whether an expired window only notifies the page instead of producing a decision."""
        return self._keep_waiting

    @property
    def pending(self) -> bool:
        """Whether a decision is submitted and not consumed yet, or a decision is expected."""
        return self._waiting or not self._queue.empty()

    def set_wait_sink(self, sink: Callable[[DecisionTimeoutError], None] | None) -> None:
        """Install the callback invoked when a local wait window expires.

        The callback is advisory: a failing observer must not change the wait, so callers catch
        everything it raises.
        """
        self._on_window_expired = sink

    def submit(self, decision: NegotiationDecision) -> None:
        """Hand one decision to the waiting flow."""
        self._queue.put_nowait(decision)

    async def respond(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Wait for the next submitted decision, following the configured timeout policy."""
        if self._keep_waiting:
            return await self.wait_for_operator(propose, session)
        del propose
        self._waiting = True
        try:
            return await asyncio.wait_for(self._queue.get(), timeout=self._timeout_seconds)
        except TimeoutError:
            return NegotiationDecision(
                action="abort",
                rationale=(
                    f"The manual decision for negotiation round {session.round} timed out after "
                    f"{self._timeout_seconds:g}s; the negotiation is aborted."
                ),
            )
        finally:
            self._waiting = False

    async def wait_for_operator(
        self,
        propose: NegotiationProposeView,
        session: NegotiationContext,
    ) -> NegotiationDecision:
        """Wait for a decision, notifying the page after each expired window.

        The wait never ends the run and never produces a protocol decision. With no sink the first
        expired window raises :class:`DecisionTimeoutError`, because silently waiting forever would hide
        a wiring error; the flow turns that into a failed run with nothing sent.
        """
        del propose
        expired_windows = 0
        self._waiting = True
        try:
            while True:
                try:
                    return await asyncio.wait_for(self._queue.get(), timeout=self._timeout_seconds)
                except TimeoutError:
                    expired_windows += 1
                    timeout = DecisionTimeoutError(
                        round_number=session.round,
                        window_seconds=self._timeout_seconds,
                        expired_windows=expired_windows,
                    )
                    if self._on_window_expired is None:
                        raise timeout from None
                    try:
                        self._on_window_expired(timeout)
                    except Exception:  # noqa: BLE001 - observation must not change the wait
                        _LOGGER.warning(
                            "decision wait notification failed",
                            exc_info=True,
                        )
        finally:
            self._waiting = False
