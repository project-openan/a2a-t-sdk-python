"""Tests of the ``both`` wiring of the A2A-T SDK observability (client side)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from a2a.client import ClientConfig
from a2a.client.client import ClientCallContext
from a2a_t.core.metadata import TASK_T_EXTENSION_URI
from ossagent.runtime import client_flow, client_runtime
from ossagent.runtime.client_flow import run_client_flow
from shared.run_constants import PROTOCOL_A2A_T, PROTOCOL_PURE

from tests.support.decision_provider import ScriptedDecisionProvider

_TRACEPARENT = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
_TASK_T = """## Operation Type
Create

## Task Object
A2ATestRegion

## Task Target
Maximize energy saving under the task context.

## Task Context
Time-segmented rate guarantee target: {08:00-12:00, 10Mbps}

## Expected Output
Output the intent report.
"""


def _config(**overrides: Any) -> SimpleNamespace:
    """Build the subset of ``SampleConfig`` the client switch reads."""
    values: dict[str, Any] = {
        "trace_source": "local",
        "sdk_otlp_endpoint": "",
        "sdk_otlp_protocol": "http/protobuf",
        "langfuse_base_url": "https://lf.example",
        "langfuse_public_key": "",
        "langfuse_secret_key": "",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.asyncio
async def test_local_mode_uses_the_plain_create_client(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_create(card: Any, client_config: Any = None) -> str:
        del client_config
        return f"plain:{card}"

    def fail_wrap(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        pytest.fail("local mode must not wrap the client")

    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr("a2a_t.observability.wrap_client", fail_wrap)

    client = await client_runtime._make_a2a_client(
        cast(Any, SimpleNamespace(agent_card="card")),
        ClientConfig(),
        protocol=PROTOCOL_A2A_T,
        config=cast(Any, _config()),
    )

    assert client == "plain:card"


@pytest.mark.asyncio
async def test_both_mode_wraps_an_a2a_t_client(monkeypatch: pytest.MonkeyPatch) -> None:
    wrapped: list[tuple[Any, Any]] = []

    async def fake_create(card: Any, client_config: Any = None) -> str:
        del card, client_config
        return "raw-client"

    def fake_wrap(client: Any, *, config: Any = None) -> str:
        wrapped.append((client, config))
        return "observed-client"

    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr("a2a_t.observability.wrap_client", fake_wrap)

    client = await client_runtime._make_a2a_client(
        cast(Any, SimpleNamespace(agent_card="card")),
        ClientConfig(),
        protocol=PROTOCOL_A2A_T,
        config=cast(Any, _config(trace_source="both")),
    )

    assert client == "observed-client"
    assert wrapped[0][0] == "raw-client"
    assert wrapped[0][1] is not None


@pytest.mark.asyncio
async def test_both_mode_leaves_pure_a2a_on_the_plain_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_create(card: Any, client_config: Any = None) -> str:
        del client_config
        return f"plain:{card}"

    def fail_wrap(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        pytest.fail("pure A2A must not get SDK spans")

    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr("a2a_t.observability.wrap_client", fail_wrap)

    client = await client_runtime._make_a2a_client(
        cast(Any, SimpleNamespace(agent_card="card")),
        ClientConfig(),
        protocol=PROTOCOL_PURE,
        config=cast(Any, _config(trace_source="both")),
    )

    assert client == "plain:card"


def test_call_context_only_carries_a_traceparent_when_asked() -> None:
    with_trace = client_flow._call_context(
        (TASK_T_EXTENSION_URI,), 5.0, traceparent=_TRACEPARENT
    )
    without_trace = client_flow._call_context((TASK_T_EXTENSION_URI,), 5.0)

    assert with_trace.service_parameters is not None
    assert without_trace.service_parameters is not None
    assert with_trace.service_parameters["traceparent"] == _TRACEPARENT
    assert "traceparent" not in without_trace.service_parameters


class _PromptClient:
    """SDK prompt-client double that renders one fixed Task-T."""

    def generate_task_prompt_from_text(self, text: str, template_uri: str) -> SimpleNamespace:
        del text
        return SimpleNamespace(prompt_text=_TASK_T, template_uri=template_uri, extension_uri=None)


class _CapturingTransport:
    """Transport double that records the ClientCallContext of every send."""

    def __init__(self) -> None:
        self.contexts: list[ClientCallContext] = []
        self._batch: list[dict[str, object]] = [
            {
                "kind": "status",
                "task_id": "task-1",
                "context_id": "ctx-1",
                "state": "TASK_STATE_WORKING",
            },
            {
                "kind": "artifact",
                "task_id": "task-1",
                "context_id": "ctx-1",
                "artifact_id": "artifact-1",
                "name": "energy saving intent report",
                "data": {"summary": "done"},
            },
            {
                "kind": "status",
                "task_id": "task-1",
                "context_id": "ctx-1",
                "state": "TASK_STATE_COMPLETED",
            },
        ]

    async def send(
        self, request: Any, call_context: ClientCallContext
    ) -> list[dict[str, object]]:
        del request
        self.contexts.append(call_context)
        return list(self._batch)

    async def cancel(self, task_id: str, call_context: ClientCallContext) -> None:
        del task_id, call_context


async def _run_flow(transport: _CapturingTransport, *, sdk_trace: bool) -> None:
    await run_client_flow(
        prompt_client=cast(Any, _PromptClient()),
        transport=transport,
        user_request="create ran energy saving task",
        provider=ScriptedDecisionProvider([]),
        language="en-US",
        trace_sink=lambda span: None,
        single_extension_per_message=False,
        sdk_trace=sdk_trace,
    )


@pytest.mark.asyncio
async def test_sdk_trace_passes_the_sample_traceparent_to_the_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_flow, "current_traceparent", lambda: _TRACEPARENT)
    transport = _CapturingTransport()

    await _run_flow(transport, sdk_trace=True)

    assert transport.contexts[0].service_parameters is not None
    assert transport.contexts[0].service_parameters["traceparent"] == _TRACEPARENT


@pytest.mark.asyncio
async def test_without_sdk_trace_the_context_carries_no_traceparent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_flow, "current_traceparent", lambda: _TRACEPARENT)
    transport = _CapturingTransport()

    await _run_flow(transport, sdk_trace=False)

    assert transport.contexts[0].service_parameters is not None
    assert "traceparent" not in transport.contexts[0].service_parameters


class _InnerTransport:
    """EMS transport double that records what the observed wrapper forwarded."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, Any]] = []

    async def send(self, request: Any, call_context: Any) -> list[dict[str, object]]:
        self.calls.append((request, call_context))
        return [{"kind": "status"}]


@pytest.mark.asyncio
async def test_the_ems_transport_wraps_each_send_in_one_client_span(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    captured: dict[str, Any] = {}

    def fake_call(operation: str, **kwargs: Any) -> Any:
        captured["operation"] = operation
        captured.update(kwargs)

        @contextmanager
        def _cm() -> Any:
            yield SimpleNamespace(span=None, headers=kwargs["headers"])

        return _cm()

    monkeypatch.setattr("a2a_t.observability.a2at_client_call", fake_call)
    monkeypatch.setattr("shared.trace_propagation.current_traceparent", lambda: _TRACEPARENT)
    inner = _InnerTransport()
    transport = client_runtime._SdkObservedTransport(
        inner,
        config=cast(Any, _config(trace_source="both")),
        operation="SendMessage",
    )
    request = SimpleNamespace(
        message=SimpleNamespace(
            task_id="task-1",
            context_id="ctx-1",
            message_id="msg-1",
            metadata={"a2at.extension": "Task-T"},
        )
    )
    call_context = cast(Any, SimpleNamespace())

    batches = await transport.send(request, call_context)

    assert batches == [{"kind": "status"}]
    assert inner.calls == [(request, call_context)]
    assert captured["operation"] == "SendMessage"
    assert captured["headers"]["traceparent"] == _TRACEPARENT
    assert captured["task_id"] == "task-1"
    assert captured["context_id"] == "ctx-1"
    assert captured["message_id"] == "msg-1"
    assert captured["message_metadata"] == {"a2at.extension": "Task-T"}


@pytest.mark.asyncio
async def test_the_ems_transport_binds_the_client_span_traceparent_for_the_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The vendor must join the SDK CLIENT span; the transport forwards it to the EMS client."""
    from contextlib import contextmanager

    from shared.trace_propagation import current_vendor_traceparent

    client_span_traceparent = "00-" + "c" * 32 + "-" + "d" * 16 + "-01"
    seen: list[str] = []

    class _RecordingTransport:
        async def send(self, request: Any, call_context: Any) -> list[dict[str, object]]:
            del request, call_context
            seen.append(current_vendor_traceparent())
            return []

    def fake_call(operation: str, **kwargs: Any) -> Any:
        del operation
        kwargs["headers"]["traceparent"] = client_span_traceparent

        @contextmanager
        def _cm() -> Any:
            yield SimpleNamespace(span=object(), headers=kwargs["headers"])

        return _cm()

    monkeypatch.setattr("a2a_t.observability.a2at_client_call", fake_call)
    monkeypatch.setattr("shared.trace_propagation.current_traceparent", lambda: _TRACEPARENT)
    transport = client_runtime._SdkObservedTransport(
        cast(Any, _RecordingTransport()),
        config=cast(Any, _config(trace_source="both")),
        operation="SendMessage",
    )
    request = SimpleNamespace(
        message=SimpleNamespace(
            task_id="task-1",
            context_id="ctx-1",
            message_id="msg-1",
            metadata={},
        )
    )

    await transport.send(request, cast(Any, SimpleNamespace()))

    assert seen == [client_span_traceparent]
    # The binding is call-scoped: the next vendor call must fall back to its own span.
    assert current_vendor_traceparent() == ""


class _SinkInnerTransport(_InnerTransport):
    """Inner transport exposing the live-event hook the wrapper must delegate."""

    def __init__(self) -> None:
        super().__init__()
        self.sinks: list[Any] = []

    def set_event_sink(self, event_sink: Any) -> None:
        self.sinks.append(event_sink)


def test_the_observed_wrapper_forwards_the_live_event_sink() -> None:
    """Without the delegation the run sees every event only after ``send`` returns."""
    inner = _SinkInnerTransport()
    transport = client_runtime._SdkObservedTransport(
        inner,
        config=cast(Any, _config(trace_source="both")),
        operation="SendMessage",
    )

    def sink(event: dict[str, object]) -> None:
        del event

    setter = getattr(transport, "set_event_sink", None)
    assert callable(setter)
    setter(sink)

    assert inner.sinks == [sink]


def test_the_observed_wrapper_does_not_invent_a_missing_event_sink() -> None:
    transport = client_runtime._SdkObservedTransport(
        _InnerTransport(),
        config=cast(Any, _config(trace_source="both")),
        operation="SendMessage",
    )

    assert getattr(transport, "set_event_sink", None) is None
