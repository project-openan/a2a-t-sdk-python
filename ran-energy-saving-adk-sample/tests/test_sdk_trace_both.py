"""Tests of the ``both`` wiring of the A2A-T SDK observability (client side)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from a2a.client import ClientConfig
from a2a.client.client import ClientCallContext
from a2a_t.core.metadata import TASK_T_EXTENSION_URI
from protocol import client_flow, client_runtime
from protocol.client_flow import run_client_flow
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


class _Factory:
    """SDK factory double that records the AgentCard it is asked to create."""

    def __init__(self) -> None:
        self.cards: list[Any] = []

    def create(self, card: Any, interceptors: Any = None) -> str:
        del interceptors
        self.cards.append(card)
        return "observed-client"


@pytest.mark.asyncio
async def test_local_mode_uses_the_plain_create_client(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_create(card: Any, client_config: Any = None) -> str:
        del client_config
        return f"plain:{card}"

    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr(
        client_runtime,
        "_register_observed_factory",
        lambda *args, **kwargs: pytest.fail("local mode must not register the SDK factory"),
    )

    client = await client_runtime._make_a2a_client(
        cast(Any, SimpleNamespace(agent_card="card")),
        ClientConfig(),
        protocol=PROTOCOL_A2A_T,
        config=cast(Any, _config()),
    )

    assert client == "plain:card"


@pytest.mark.asyncio
async def test_both_mode_wraps_an_a2a_t_client_with_the_sdk_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory = _Factory()
    registered: list[tuple[Any, Any]] = []

    def fake_register(config: Any, client_config: Any) -> _Factory:
        registered.append((config, client_config))
        return factory

    async def fail_create(card: Any, client_config: Any = None) -> None:
        del card, client_config
        pytest.fail("both mode must not use the uninstrumented create_client")

    monkeypatch.setattr(client_runtime, "_register_observed_factory", fake_register)
    monkeypatch.setattr(client_runtime, "create_client", fail_create)
    config = _config(trace_source="both")
    client_config = ClientConfig()

    client = await client_runtime._make_a2a_client(
        cast(Any, SimpleNamespace(agent_card="card")),
        client_config,
        protocol=PROTOCOL_A2A_T,
        config=cast(Any, config),
    )

    assert client == "observed-client"
    assert factory.cards == ["card"]
    assert registered == [(config, client_config)]


@pytest.mark.asyncio
async def test_both_mode_leaves_pure_a2a_on_the_plain_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_create(card: Any, client_config: Any = None) -> str:
        del client_config
        return f"plain:{card}"

    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr(
        client_runtime,
        "_register_observed_factory",
        lambda *args, **kwargs: pytest.fail("pure A2A must not get SDK spans"),
    )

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
