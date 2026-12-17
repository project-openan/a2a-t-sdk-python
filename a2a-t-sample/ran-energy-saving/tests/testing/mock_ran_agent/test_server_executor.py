"""Tests for the deterministic server executor and the negotiation wrapper."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.context import ServerCallContext, UnauthenticatedUser
from a2a.server.events import Event as A2AEvent
from a2a.server.events.event_queue import EventQueue
from a2a.types import (
    Message,
    Role,
    SendMessageRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a_t.core.errors.catalog import ErrorCatalog
from a2a_t.core.errors.exceptions import ContentValidationError, SlotValidationError
from a2a_t.core.metadata import (
    NEGOTIATION_CONTEXT_METADATA_KEY,
    NEGOTIATION_T_EXTENSION_URI,
    TASK_T_EXTENSION_URI,
    TEMPLATE_URI_METADATA_KEY,
)
from dotenv import dotenv_values
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct
from protocol.messages import SAMPLE_PROPOSAL_METADATA_KEY, TASK_TEMPLATE_URI
from shared.config import MODEL_MODE_LIVE, SampleConfig
from shared.metrics import render_prometheus, reset_metrics
from shared.trace import set_global_sink
from shared.trace_propagation import propagated_trace
from testing.mock_ran_agent import ran_data
from testing.mock_ran_agent.agent.factory import build_server_agent, server_agent_factory
from testing.mock_ran_agent.composition import build_demo_negotiation_policy
from testing.mock_ran_agent.pre_task_negotiation import (
    NegotiationContentServer,
    NegotiationOutcome,
    PreTaskNegotiationHandler,
)
from testing.mock_ran_agent.pure_a2a import is_standard_a2a_request
from testing.mock_ran_agent.server_app import (
    build_agent_card,
    build_server_runtime,
    prepare_sdk_env_path,
)
from testing.mock_ran_agent.server_executor import (
    REPORT_ARTIFACT_NAME,
    TOOL_ARTIFACT_NAME,
    LangGraphTaskExecutor,
    NegotiationAgentExecutor,
    build_negotiation_executor,
)

from tests.support.scripted_planner import ScriptedChatModel

CONTEXT_ID = "ctx-executor"
TASK_PROMPT = "Create a RAN energy saving task in Region A."


def _metadata(metadata: Struct) -> dict[str, Any]:
    """Decode a protobuf Struct into a plain dict (the stubs model no dynamic keys)."""
    return MessageToDict(metadata)


class RecordingEventQueue(EventQueue):
    """Collect events enqueued by an executor."""

    def __init__(self) -> None:
        self.events: list[object] = []

    async def enqueue_event(self, event: A2AEvent) -> None:
        self.events.append(event)


class RecordingExecutor(AgentExecutor):
    """Inner executor test double recording delegation."""

    def __init__(self) -> None:
        self.contexts: list[RequestContext] = []
        self.cancelled: list[RequestContext] = []

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        del event_queue
        self.contexts.append(context)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        del event_queue
        self.cancelled.append(context)


class FixedGate:
    """Gate test double returning one fixed outcome."""

    def __init__(self, outcome: NegotiationOutcome) -> None:
        self.outcome = outcome
        self.contexts: list[RequestContext] = []

    async def handle(self, context: RequestContext) -> NegotiationOutcome:
        self.contexts.append(context)
        return self.outcome


class RejectingPromptServer:
    """Prompt-server double whose Task-T validation fails with an unmapped error code."""

    def validate_task_prompt_and_data_filling(
        self, prompt: str, schema: object, template_uri: str
    ) -> object:
        del prompt, schema, template_uri
        raise ContentValidationError(
            ErrorCatalog.CONTENT_SEMANTIC_CONFLICT,
            {"section_label": "task_context", "reason": "rejected"},
            errors=[SlotValidationError(slot_name="region", code="content.format_error", message="bad")],
        )


def _make_context(
    *,
    task_prompt: str = TASK_PROMPT,
    negotiation: dict[str, object] | None = None,
    sample: dict[str, object] | None = None,
    context_id: str = CONTEXT_ID,
    add_label_part: bool = True,
    headers: Mapping[str, str] | None = None,
    current_task: Task | None = None,
) -> RequestContext:
    message = Message(message_id="message-1", role=Role.ROLE_USER, context_id=context_id)
    if add_label_part:
        message.parts.add(text="short label")
    message.metadata[TASK_T_EXTENSION_URI] = task_prompt
    message.metadata[TEMPLATE_URI_METADATA_KEY] = TASK_TEMPLATE_URI
    if negotiation is not None:
        message.metadata[NEGOTIATION_CONTEXT_METADATA_KEY] = negotiation  # ty: ignore[invalid-assignment]
    if sample is not None:
        message.metadata[SAMPLE_PROPOSAL_METADATA_KEY] = sample  # ty: ignore[invalid-assignment]
    request = SendMessageRequest(message=message)
    call_context = ServerCallContext(
        state={"headers": dict(headers or {})},
        user=UnauthenticatedUser(),
        requested_extensions={TASK_T_EXTENSION_URI},
    )
    return RequestContext(call_context=call_context, request=request, task=current_task)


def test_the_executor_resolves_standard_a2a_per_request() -> None:
    """One server serves both request forms; the executor must not bake the mode at build time."""
    executor = LangGraphTaskExecutor(
        agent_factory=server_agent_factory,
        pure=is_standard_a2a_request,
    )
    message = Message(message_id="message-2", role=Role.ROLE_USER, context_id=CONTEXT_ID)
    message.parts.add(text=TASK_PROMPT)
    untagged = RequestContext(
        call_context=ServerCallContext(
            state={}, user=UnauthenticatedUser(), requested_extensions=set()
        ),
        request=SendMessageRequest(message=message),
    )

    assert executor._is_pure(_make_context()) is False
    assert executor._is_pure(untagged) is True


def test_the_server_resolves_the_run_id_from_the_request_header() -> None:
    """The current request's header is authoritative; a stale ambient value never overrides it."""
    executor = NegotiationAgentExecutor(
        handler=cast(Any, object()),
        inner=RecordingExecutor(),
    )
    context = _make_context(headers={"x-a2at-run-id": "header-run"})

    # The server executes follow-ups inside the A2A task created by the first request; that
    # task's ContextVar still names the first run. It must not win over this request's header.
    with propagated_trace(run_id="stale-run"):
        assert executor._resolve_run_id(context) == "header-run"

    # A request without the header keeps the last resolved run through the sticky context map.
    assert executor._resolve_run_id(_make_context()) == "header-run"


async def test_executor_short_circuits_without_calling_the_inner_executor() -> None:
    message = Message(message_id="propose", role=Role.ROLE_AGENT, context_id=CONTEXT_ID)
    message.parts.add(text="propose")
    gate = FixedGate(NegotiationOutcome.short(message))
    inner = RecordingExecutor()
    executor = NegotiationAgentExecutor(handler=cast(PreTaskNegotiationHandler, gate), inner=inner)
    queue = RecordingEventQueue()

    await executor.execute(_make_context(), queue)

    assert queue.events == [message]
    assert inner.contexts == []


class _ResumeExecutor(RecordingExecutor):
    """Inner executor recording resumed prompts."""

    def __init__(self) -> None:
        super().__init__()
        self.resumed: list[str] = []

    async def execute_resumed(
        self,
        context: RequestContext,
        event_queue: EventQueue,
        *,
        prompt: str,
    ) -> None:
        del event_queue
        self.resumed.append(prompt)


class _EchoGate:
    """Gate test double returning an execution outcome for the request it receives."""

    async def handle(self, context: RequestContext) -> NegotiationOutcome:
        return NegotiationOutcome.execution(context)


class _SlowExecutor(AgentExecutor):
    """Inner executor that stays running until the test releases it."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.order: list[str] = []

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        del event_queue
        self.order.append(f"start:{context.context_id}")
        self.started.set()
        await self.release.wait()
        self.order.append(f"end:{context.context_id}")

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        del context, event_queue


async def test_a_resume_outcome_runs_the_existing_task() -> None:
    """A pure Modify is a resume: it must execute, not return the Task's current snapshot."""
    task = Task(
        id="task-1",
        context_id=CONTEXT_ID,
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    context = _make_context(current_task=task)
    gate = FixedGate(NegotiationOutcome.resume(context, "Modify Region A: lower the rate."))
    inner = _ResumeExecutor()
    executor = NegotiationAgentExecutor(handler=cast(PreTaskNegotiationHandler, gate), inner=inner)

    await executor.execute(context, RecordingEventQueue())

    assert inner.resumed == ["Modify Region A: lower the rate."]


async def test_a_follow_up_waits_for_the_running_execution_of_its_task() -> None:
    """Two messages of one Task never run their executions concurrently."""
    task = Task(
        id="task-1",
        context_id=CONTEXT_ID,
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    inner = _SlowExecutor()
    executor = NegotiationAgentExecutor(
        handler=cast(PreTaskNegotiationHandler, _EchoGate()),
        inner=inner,
    )

    first = asyncio.create_task(executor.execute(_make_context(current_task=task), RecordingEventQueue()))
    await asyncio.wait_for(inner.started.wait(), timeout=2)
    second = asyncio.create_task(
        executor.execute(_make_context(current_task=task), RecordingEventQueue())
    )
    await asyncio.sleep(0.05)

    assert inner.order == [f"start:{CONTEXT_ID}"]

    inner.release.set()
    await asyncio.gather(first, second)

    assert inner.order == [
        f"start:{CONTEXT_ID}",
        f"end:{CONTEXT_ID}",
        f"start:{CONTEXT_ID}",
        f"end:{CONTEXT_ID}",
    ]


class _SequenceGate:
    """Gate test double returning one prepared outcome per call, in order."""

    def __init__(self, outcomes: list[NegotiationOutcome]) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    async def handle(self, context: RequestContext) -> NegotiationOutcome:
        del context
        self.calls += 1
        return self._outcomes[min(self.calls, len(self._outcomes)) - 1]


async def test_a_follow_up_question_is_published_while_the_baseline_runs() -> None:
    """The handler is not serialized: a question must publish even during a running execution."""
    task = Task(
        id="task-1",
        context_id=CONTEXT_ID,
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    message = Message(message_id="question", role=Role.ROLE_AGENT, context_id=CONTEXT_ID)
    message.parts.add(text="The requested outage is infeasible.")
    inner = _SlowExecutor()
    gate = _SequenceGate(
        [
            NegotiationOutcome.execution(_make_context(current_task=task)),
            NegotiationOutcome.task_input_required(message),
        ]
    )
    executor = NegotiationAgentExecutor(handler=cast(PreTaskNegotiationHandler, gate), inner=inner)
    first_queue = RecordingEventQueue()
    second_queue = RecordingEventQueue()

    first = asyncio.create_task(executor.execute(_make_context(current_task=task), first_queue))
    await asyncio.wait_for(inner.started.wait(), timeout=2)
    second = asyncio.create_task(executor.execute(_make_context(current_task=task), second_queue))
    await asyncio.sleep(0.05)

    assert gate.calls == 2
    assert len(second_queue.events) == 1
    assert isinstance(second_queue.events[0], TaskStatusUpdateEvent)
    assert second_queue.events[0].status.state == TaskState.TASK_STATE_INPUT_REQUIRED

    inner.release.set()
    await asyncio.gather(first, second)


async def test_a_task_scoped_outcome_updates_the_existing_task() -> None:
    """A follow-up must answer with a Task event; a bare Message would fail the whole Task."""
    message = Message(message_id="question", role=Role.ROLE_AGENT, context_id=CONTEXT_ID)
    message.parts.add(text="The requested outage is infeasible.")
    task = Task(
        id="task-1",
        context_id=CONTEXT_ID,
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    gate = FixedGate(NegotiationOutcome.task_input_required(message))
    inner = RecordingExecutor()
    executor = NegotiationAgentExecutor(handler=cast(PreTaskNegotiationHandler, gate), inner=inner)
    queue = RecordingEventQueue()

    await executor.execute(_make_context(current_task=task), queue)

    assert len(queue.events) == 1
    event = queue.events[0]
    assert isinstance(event, TaskStatusUpdateEvent)
    assert event.task_id == task.id
    assert event.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
    assert event.status.message.parts[0].text == "The requested outage is infeasible."
    assert inner.contexts == []


async def test_a_plain_short_message_on_an_existing_task_becomes_a_working_status() -> None:
    """Defense in depth: no short-circuit path may enqueue a Message in task mode."""
    message = Message(message_id="error", role=Role.ROLE_AGENT, context_id=CONTEXT_ID)
    message.parts.add(text="The Task is not modifiable.")
    task = Task(
        id="task-2",
        context_id=CONTEXT_ID,
        status=TaskStatus(state=TaskState.TASK_STATE_WORKING),
    )
    gate = FixedGate(NegotiationOutcome.short(message))
    executor = NegotiationAgentExecutor(
        handler=cast(PreTaskNegotiationHandler, gate),
        inner=RecordingExecutor(),
    )
    queue = RecordingEventQueue()

    await executor.execute(_make_context(current_task=task), queue)

    assert len(queue.events) == 1
    event = queue.events[0]
    assert isinstance(event, TaskStatusUpdateEvent)
    assert event.status.state == TaskState.TASK_STATE_WORKING
    assert event.status.message.parts[0].text == "The Task is not modifiable."


async def test_executor_delegates_the_gate_approved_request() -> None:
    context = _make_context()
    gate = FixedGate(NegotiationOutcome.execution(context))
    inner = RecordingExecutor()
    executor = NegotiationAgentExecutor(handler=cast(PreTaskNegotiationHandler, gate), inner=inner)
    queue = RecordingEventQueue()

    await executor.execute(context, queue)

    assert queue.events == []
    assert inner.contexts == [context]


async def test_executor_enqueues_a_rejected_task_for_an_unmapped_validation_failure() -> None:
    server = cast(NegotiationContentServer, RejectingPromptServer())
    gate = PreTaskNegotiationHandler(server)
    inner = RecordingExecutor()
    executor = NegotiationAgentExecutor(handler=gate, inner=inner)
    context = _make_context()
    queue = RecordingEventQueue()

    await executor.execute(context, queue)

    assert len(queue.events) == 1
    task = queue.events[0]
    assert isinstance(task, Task)
    assert task.status.state == TaskState.TASK_STATE_REJECTED
    assert task.context_id == CONTEXT_ID
    assert task.status.message.parts[0].text
    assert inner.contexts == []


async def test_executor_cancel_delegates_to_the_inner_executor() -> None:
    context = _make_context()
    gate = FixedGate(NegotiationOutcome.execution(context))
    inner = RecordingExecutor()
    executor = NegotiationAgentExecutor(handler=cast(PreTaskNegotiationHandler, gate), inner=inner)

    await executor.cancel(context, RecordingEventQueue())

    assert inner.cancelled == [context]


def test_build_server_agent_restores_the_existing_plan(
    offline_config: SampleConfig,
) -> None:
    """A Modify execution can rebuild the process-local plan from the Task artifact."""
    plan = ran_data.apply_plan("cell-002", "01:00~05:00", "10")
    payload = plan.to_dict()
    ran_data.reset()

    build_server_agent(
        offline_config,
        task_prompt="## Operation Type\n\nModify",
        negotiation_context=None,
        operation="Modify",
        existing_plan=payload,
    )

    assert ran_data.get_plan(plan.plan_id) == plan
    ran_data.reset()


@pytest.mark.parametrize(
    ("complete_on_report", "expected_state", "expected_metric"),
    [
        (False, TaskState.TASK_STATE_WORKING, 'state="working"'),
        (True, TaskState.TASK_STATE_COMPLETED, 'state="completed"'),
    ],
)
async def test_langgraph_executor_publishes_task_artifacts_and_report(
    offline_config: SampleConfig,
    complete_on_report: bool,
    expected_state: TaskState,
    expected_metric: str,
) -> None:
    ran_data.reset()
    reset_metrics()
    context = _make_context(
        negotiation={"id": CONTEXT_ID, "round": 2, "maxRounds": 3, "performative": "ACCEPT"}
    )
    executor = LangGraphTaskExecutor(
        agent_factory=build_server_agent,
        config=offline_config,
        complete_on_report=complete_on_report,
    )
    queue = RecordingEventQueue()

    try:
        await executor.execute(context, queue)
    finally:
        ran_data.reset()

    assert f"a2at_server_tasks_total{{{expected_metric}}} 1" in render_prometheus()

    tasks = [event for event in queue.events if isinstance(event, Task)]
    artifacts = [event for event in queue.events if isinstance(event, TaskArtifactUpdateEvent)]
    final_statuses = [
        event
        for event in queue.events
        if isinstance(event, TaskStatusUpdateEvent)
        and event.status.state == expected_state
    ]
    tool_artifacts = [
        event for event in artifacts if event.artifact.name == TOOL_ARTIFACT_NAME
    ]
    reports = [event for event in artifacts if event.artifact.name == REPORT_ARTIFACT_NAME]

    assert len(tasks) == 1
    assert tasks[0].id == context.task_id
    assert tasks[0].context_id == CONTEXT_ID
    assert len(tool_artifacts) == 2
    # The apply result is a status notification; a second tool artifact would duplicate it.
    assert all(
        _metadata(event.artifact.metadata).get("toolName") != "apply_energy_saving_plan"
        for event in tool_artifacts
    )
    assert final_statuses
    assert len(reports) == 1
    report = reports[0]
    assert report.artifact.metadata[TEMPLATE_URI_METADATA_KEY] == TASK_TEMPLATE_URI
    assert _metadata(report.artifact.metadata)[NEGOTIATION_CONTEXT_METADATA_KEY]["round"] == 2
    task_t_report = str(report.artifact.metadata[TASK_T_EXTENSION_URI])
    assert "1. Basic information about the intent execution result" in task_t_report
    assert "Energy saving:" in task_t_report
    assert report.artifact.parts[0].HasField("data")
    assert report.artifact.parts[1].text


async def test_a_cancelled_planner_leaves_a_server_span(
    offline_config: SampleConfig,
) -> None:
    """An accepted-only run cancels the planner; the server must still leave evidence."""
    started = asyncio.Event()
    spans: list[dict[str, object]] = []

    class BlockingGraph:
        async def astream(
            self, *args: object, **kwargs: object
        ) -> AsyncIterator[dict[str, object]]:
            del args, kwargs
            started.set()
            await asyncio.Event().wait()
            yield {}  # pragma: no cover - cancellation ends the generator first

    class BlockingAgent:
        graph = BlockingGraph()
        initial_messages: list[object] = []
        report_tool_name = "generate_report"
        model = "blocked-model"
        system_prompt = ""

        @staticmethod
        def parse_tool_result(content: str) -> dict[str, object]:
            del content
            return {}

    set_global_sink(spans.append)
    try:
        context = _make_context()
        executor = LangGraphTaskExecutor(
            agent_factory=lambda *_args, **_kwargs: BlockingAgent(),
            config=offline_config,
        )
        queue = RecordingEventQueue()
        running = asyncio.create_task(executor.execute(context, queue))
        await asyncio.wait_for(started.wait(), timeout=5)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
    finally:
        set_global_sink(None)

    cancelled = [span for span in spans if span.get("title") == "Planner cancelled"]
    assert len(cancelled) == 1
    assert cancelled[0]["kind"] == "llm"
    assert cancelled[0]["status"] == "error"
    assert str(cancelled[0]["parentSpanId"]).startswith("exec_server_")


async def test_langgraph_executor_fails_when_the_planner_cannot_generate_a_report(
    offline_config: SampleConfig,
) -> None:
    reset_metrics()
    context = _make_context()
    executor = LangGraphTaskExecutor(
        agent_factory=server_agent_factory(
            model_factory=lambda: ScriptedChatModel(dataset_date="not-a-date")
        ),
        config=offline_config,
    )
    queue = RecordingEventQueue()

    await executor.execute(context, queue)

    statuses = [event for event in queue.events if isinstance(event, TaskStatusUpdateEvent)]
    assert statuses
    assert statuses[-1].status.state == TaskState.TASK_STATE_FAILED
    assert not any(
        isinstance(event, TaskArtifactUpdateEvent) and event.artifact.name == REPORT_ARTIFACT_NAME
        for event in queue.events
    )
    assert 'a2at_server_tasks_total{state="failed"} 1' in render_prometheus()


def test_build_negotiation_executor_wraps_the_langgraph_executor(
    offline_config: SampleConfig,
) -> None:
    gate = cast(PreTaskNegotiationHandler, FixedGate(NegotiationOutcome.execution(_make_context())))

    executor = build_negotiation_executor(
        handler=gate, agent_factory=build_server_agent, config=offline_config
    )

    assert isinstance(executor, NegotiationAgentExecutor)
    assert isinstance(executor.inner, LangGraphTaskExecutor)
    assert executor.handler is gate


def test_agent_card_declares_the_task_and_negotiation_extensions() -> None:
    card = build_agent_card(host="127.0.0.1", port=8000)

    assert card.name
    assert card.supported_interfaces[0].url == "http://127.0.0.1:8000"
    assert str(card.supported_interfaces[0].protocol_binding) == "HTTP+JSON"
    extension_uris = {extension.uri for extension in card.capabilities.extensions}
    assert TASK_T_EXTENSION_URI in extension_uris
    assert NEGOTIATION_T_EXTENSION_URI in extension_uris


def test_live_sdk_env_fills_empty_values_without_mutating_the_source(
    offline_config: SampleConfig, tmp_path: Path, live_sdk_provider: None
) -> None:
    config = replace(offline_config, model_mode=MODEL_MODE_LIVE)
    source = tmp_path / ".env"
    source_text = (
        "A2AT_LLM_PROVIDER=\n"
        "A2AT_LLM_MODEL=\n"
        "A2AT_LLM_API_KEY=\n"
        "A2AT_LLM_BASE_URL=\n"
        "A2AT_LANGUAGE=en-US\n"
    )
    source.write_text(source_text, encoding="utf-8")

    sdk_env_path = prepare_sdk_env_path(config, source)

    values = dotenv_values(sdk_env_path)
    assert sdk_env_path != source
    assert values["A2AT_LLM_PROVIDER"] == "openai_traced"
    assert values["A2AT_LLM_MODEL"] == "mass/volcengine/deepseek-v4.1-flash"
    assert values["A2AT_LLM_API_KEY"] == "not-needed"
    assert values["A2AT_LLM_BASE_URL"] == "http://127.0.0.1:31943/v1"
    assert source.read_text(encoding="utf-8") == source_text


def test_live_sdk_env_preserves_an_explicit_api_key(
    offline_config: SampleConfig, tmp_path: Path
) -> None:
    config = replace(offline_config, model_mode=MODEL_MODE_LIVE)
    source = tmp_path / ".env"
    source.write_text("A2AT_LLM_API_KEY=explicit-key\n", encoding="utf-8")

    values = dotenv_values(prepare_sdk_env_path(config, source))

    assert values["A2AT_LLM_API_KEY"] == "explicit-key"
    assert source.read_text(encoding="utf-8") == "A2AT_LLM_API_KEY=explicit-key\n"


def test_live_server_constructs_from_the_example_env_with_an_empty_key(
    offline_config: SampleConfig, tmp_path: Path, live_sdk_provider: None
) -> None:
    source = Path(__file__).resolve().parents[3] / "env.example"
    # Reproduce the reported startup failure: the example profile with the proxy key blanked out.
    live_source = tmp_path / ".env"
    live_source.write_text(
        source.read_text(encoding="utf-8").replace("A2AT_LLM_API_KEY=not-needed", "A2AT_LLM_API_KEY="),
        encoding="utf-8",
    )
    config = replace(offline_config, model_mode=MODEL_MODE_LIVE)

    runtime = build_server_runtime(
        agent_factory=build_server_agent,
        policy=build_demo_negotiation_policy(),
        config=config,
        env_path=live_source,
    )

    assert runtime.prompt_server is not None

