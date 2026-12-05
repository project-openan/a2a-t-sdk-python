"""Focused tests of the client runtime assembly (no network)."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from a2a.client import ClientConfig
from dotenv import dotenv_values
from ossagent.composition import build_ossagent_runtime
from ossagent.runtime.client_runtime import (
    prepare_client_sdk_env,
)
from ossagent.runtime.discovery import DiscoveredAgent
from shared.config import DISCOVERY_EMS, MODEL_MODE_LIVE, SampleConfig
from testing.mock_ran_agent.server_app import build_agent_card


class _FakeA2AClient:
    """a2a-sdk client double recording its close."""

    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


def _card() -> DiscoveredAgent:
    return DiscoveredAgent(
        agent_card=build_agent_card(host="127.0.0.1", port=8000),
        url="http://127.0.0.1:8000",
    )


async def test_confirm_builds_a_confirming_provider_around_the_local_model(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Confirm mode always has the ADK recommendation provider behind the human wait."""
    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.decision.provider import AdkDecisionProvider, ConfirmingDecisionProvider

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setenv("A2AT_LANGUAGE", offline_config.language)

    runtime = await build_ossagent_runtime(
        offline_config,
        "information",
        "confirm",
        "sse",
        offline_config.discovery,
        env_path=tmp_path / "missing.env",
    )
    try:
        assert isinstance(runtime.provider, ConfirmingDecisionProvider)
        assert isinstance(runtime.provider.structurer, AdkDecisionProvider)
        assert runtime.manual_provider is runtime.provider
        assert runtime.manual_structurer is runtime.provider.structurer
    finally:
        await runtime.aclose()


async def test_runtime_attaches_the_trace_sink_before_building_and_clears_it_on_close(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import ossagent.runtime.client_runtime as client_runtime
    from shared.trace import Span, emit_span

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setenv("A2AT_LANGUAGE", offline_config.language)

    spans: list[dict[str, object]] = []
    runtime = await build_ossagent_runtime(
        offline_config,
        "information",
        "auto",
        "sse",
        offline_config.discovery,
        env_path=tmp_path / "missing.env",
        trace_sink=spans.append,
    )
    try:
        emit_span(Span(run_id="run-1", span_id="s1", kind="llm"))
        assert [span["spanId"] for span in spans] == ["s1"]
    finally:
        await runtime.aclose()

    # The sink is cleared on close: later producers are no-ops.
    emit_span(Span(run_id="run-1", span_id="s2", kind="llm"))
    assert [span["spanId"] for span in spans] == ["s1"]


def test_prepare_client_sdk_env_does_not_mutate_the_source(
    offline_config: SampleConfig,
    tmp_path: Path,
    live_sdk_provider: None,
) -> None:
    source = tmp_path / ".env"
    original = (
        "A2AT_LLM_PROVIDER=openai\n"
        "A2AT_LLM_MODEL=my-model\n"
        "A2AT_LLM_BASE_URL=http://example.test/v1\n"
        "A2AT_LLM_TIMEOUT_SECONDS=99\n"
        "A2AT_LLM_MAX_ATTEMPTS=5\n"
    )
    source.write_text(original, encoding="utf-8")
    live_config = replace(offline_config, model_mode=MODEL_MODE_LIVE)

    sdk_env = prepare_client_sdk_env(live_config, source)

    assert source.read_text(encoding="utf-8") == original
    values = dotenv_values(sdk_env.path)
    assert values["A2AT_LLM_PROVIDER"] == "openai_traced"
    assert values["A2AT_LLM_MODEL"] == "my-model"
    assert values["A2AT_LLM_BASE_URL"] == "http://example.test/v1"
    assert values["A2AT_LANGUAGE"] == "en-US"
    # The sample's fail-fast policy always overrides the source values (both modes).
    assert values["A2AT_LLM_TIMEOUT_SECONDS"] == "180"
    assert values["A2AT_LLM_MAX_ATTEMPTS"] == "1"


def test_offline_sdk_env_carries_the_configured_fail_fast_policy(offline_config: SampleConfig, tmp_path: Path) -> None:
    config = replace(offline_config, llm_timeout_seconds=12.5, llm_max_attempts=2)

    values = dotenv_values(prepare_client_sdk_env(config, tmp_path / "missing.env").path)

    assert values["A2AT_LLM_PROVIDER"] == "scripted_traced"
    assert values["A2AT_LLM_TIMEOUT_SECONDS"] == "12.5"
    assert values["A2AT_LLM_MAX_ATTEMPTS"] == "2"


async def test_runtime_http_client_uses_the_configured_http_budget(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import ossagent.runtime.client_runtime as client_runtime

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    config = replace(offline_config, http_timeout_seconds=42.0)

    runtime = await build_ossagent_runtime(
        config, "information", "manual", "sse", config.discovery, env_path=tmp_path / "missing.env"
    )
    try:
        assert runtime._httpx_client.timeout.read == 42.0
        assert runtime._httpx_client.timeout.connect == 42.0
    finally:
        await runtime.aclose()

    captured: list[dict[str, object]] = []

    async def fake_flow(**kwargs: object) -> object:
        captured.append(kwargs)
        return object()

    monkeypatch.setattr(client_runtime, "run_client_flow", fake_flow)
    runtime = await build_ossagent_runtime(
        config, "information", "manual", "sse", config.discovery, env_path=tmp_path / "missing.env"
    )
    try:
        await runtime.run(user_request="custom request from the UI")
    finally:
        await runtime.aclose()

    assert captured[0]["call_timeout_seconds"] == 42.0
    assert captured[0]["user_request"] == "custom request from the UI"


@pytest.mark.asyncio
async def test_a_free_text_request_reaches_the_sdk_unrewritten(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The SDK owns the Task-T conversion of free text; the intent layer is display only."""
    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.understanding.intent import OperatorRequest, ProcessedIntent

    class FakeIntentProcessor:
        async def process(self, request: OperatorRequest) -> ProcessedIntent:
            return ProcessedIntent(
                raw_request=request.text,
                normalized_text="## Operation Type\nCreate\n\n## Task Object\nThe area is Region A.",
                plain_text="Create energy saving in Region A.",
                source="model",
            )

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr(
        "ossagent.understanding.processor.build_demo_intent_processor",
        lambda config, run_spec=None: FakeIntentProcessor(),
    )
    captured: list[dict[str, object]] = []

    async def fake_flow(**kwargs: object) -> object:
        captured.append(kwargs)
        return object()

    monkeypatch.setattr(client_runtime, "run_client_flow", fake_flow)
    config = replace(offline_config, intent_mode="processed")
    runtime = await build_ossagent_runtime(
        config, "information", "manual", "sse", config.discovery, env_path=tmp_path / "missing.env"
    )
    try:
        await runtime.run(user_request="custom request from the UI")
    finally:
        await runtime.aclose()

    assert captured[0]["user_request"] == "custom request from the UI"
    assert "## Operation Type" not in str(captured[0]["user_request"])


@pytest.mark.asyncio
async def test_a_raw_run_does_not_call_request_understanding(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A2A-T raw mode must not spend an ADK turn on the display-only intent layer."""
    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.understanding.intent import OperatorRequest, ProcessedIntent

    calls = 0

    class FakeIntentProcessor:
        async def process(self, request: OperatorRequest) -> ProcessedIntent:
            nonlocal calls
            calls += 1
            return ProcessedIntent.raw(request.text)

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr(
        "ossagent.understanding.processor.build_demo_intent_processor",
        lambda config, run_spec=None: FakeIntentProcessor(),
    )
    captured: list[dict[str, object]] = []

    async def fake_flow(**kwargs: object) -> object:
        captured.append(kwargs)
        return object()

    monkeypatch.setattr(client_runtime, "run_client_flow", fake_flow)
    config = replace(offline_config, intent_mode="raw")
    runtime = await build_ossagent_runtime(
        config, "information", "manual", "sse", config.discovery, env_path=tmp_path / "missing.env"
    )
    try:
        await runtime.run(
            user_request="modify the running task",
            run_mode="modify",
            target_task_id="task-1",
            target_context_id="ctx-1",
        )
    finally:
        await runtime.aclose()

    assert calls == 0
    assert captured[0]["intent_fields"] == {}


@pytest.mark.asyncio
async def test_processed_intent_overlaps_task_t_generation(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Without a pre-generation gate the intent read must not serialize the Task-T flow."""
    import asyncio
    import inspect

    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.understanding.intent import OperatorRequest, ProcessedIntent

    flow_started = asyncio.Event()

    class GatedIntentProcessor:
        async def process(self, request: OperatorRequest) -> ProcessedIntent:
            # Completes only once the flow has started: a runtime that awaits the intent before
            # calling the flow deadlocks here instead of overlapping the two model turns.
            await asyncio.wait_for(flow_started.wait(), timeout=2)
            return ProcessedIntent.raw(request.text)

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr(
        "ossagent.understanding.processor.build_demo_intent_processor",
        lambda config, run_spec=None: GatedIntentProcessor(),
    )
    captured: dict[str, object] = {}

    async def fake_flow(**kwargs: object) -> object:
        flow_started.set()
        fields = kwargs["intent_fields"]
        if inspect.isawaitable(fields):
            captured["fields"] = await fields
        return object()

    monkeypatch.setattr(client_runtime, "run_client_flow", fake_flow)
    config = replace(offline_config, intent_mode="processed")
    runtime = await build_ossagent_runtime(
        config, "information", "manual", "sse", config.discovery, env_path=tmp_path / "missing.env"
    )
    try:
        await asyncio.wait_for(runtime.run(user_request="start an energy saving task"), timeout=5)
    finally:
        await runtime.aclose()

    assert captured["fields"] == {}


async def test_a_pure_runtime_sends_message_send_when_the_mode_is_send(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A real EMS deployment unifies pure A2A with A2A-T on the non-streaming method."""
    import ossagent.runtime.client_runtime as client_runtime
    from shared.run_constants import PROTOCOL_PURE

    captured: dict[str, object] = {}

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent
        captured["client_config"] = client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    runtime = await build_ossagent_runtime(
        replace(offline_config, pure_message_mode="send"),
        "outage",
        "auto",
        "sse",
        "direct",
        protocol=PROTOCOL_PURE,
        env_path=tmp_path / "missing.env",
    )
    try:
        client_config = captured["client_config"]
        assert isinstance(client_config, ClientConfig)
        assert client_config.streaming is False
    finally:
        await runtime.aclose()


async def test_a_pure_runtime_does_not_build_the_display_only_intent_reader(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pure A2A sends the raw request: its display-only ADK reader must not be constructed."""
    import ossagent.runtime.client_runtime as client_runtime
    from shared.run_constants import PROTOCOL_PURE

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    built: list[str] = []

    def fake_intent_processor(config: SampleConfig) -> object:
        del config
        built.append("intent")
        raise AssertionError("a pure run must not build the display-only intent reader")

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr("ossagent.understanding.processor.build_demo_intent_processor", fake_intent_processor)
    runtime = await build_ossagent_runtime(
        replace(offline_config, intent_mode="processed"),
        "outage",
        "auto",
        "sse",
        "direct",
        protocol=PROTOCOL_PURE,
        env_path=tmp_path / "missing.env",
    )
    try:
        assert built == []
    finally:
        await runtime.aclose()


async def test_a_direct_pure_auto_run_negotiates_with_the_decision_agent(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A direct vendor hop no longer degrades auto to confirm; it answers and falls back to a card."""
    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.decision.pure.auto import AutoPureAnswer
    from shared.run_constants import PROTOCOL_PURE

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    runtime = await build_ossagent_runtime(
        replace(
            offline_config,
            pure_hop="ems",
            ems_a2a_base="http://127.0.0.1:31127/a2a/json",
            ems_token_url="http://127.0.0.1:31127/rest/plat/smapp/v1/sessions",
            ems_token_user="user",
            ems_token_value="secret",
        ),
        "information",
        "auto",
        "sse",
        DISCOVERY_EMS,
        protocol=PROTOCOL_PURE,
        env_path=tmp_path / "missing.env",
    )
    try:
        assert isinstance(runtime.pure_answer, AutoPureAnswer)
    finally:
        await runtime.aclose()


async def test_a_direct_pure_agent_run_answers_with_the_decision_agent(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A tester agent run needs the same agent on the direct RAN hop as on the A2A-T side."""
    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.decision.pure.auto import AutoPureAnswer
    from shared.run_constants import PROTOCOL_PURE

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    runtime = await build_ossagent_runtime(
        offline_config,
        "information",
        "auto",
        "sse",
        "direct",
        protocol=PROTOCOL_PURE,
        pure_reply_source="agent",
        env_path=tmp_path / "missing.env",
    )
    try:
        assert isinstance(runtime.pure_answer, AutoPureAnswer)
    finally:
        await runtime.aclose()


def test_the_pure_answer_receives_the_run_decision_context() -> None:
    """The basis and policy switch must reach the pure answer, not only the A2A-T provider."""
    from ossagent.runtime.client_runtime import _configure_pure_answer
    from shared.models import DecisionBasis

    class _Answer:
        def __init__(self) -> None:
            self.values: dict[str, object] = {}

        def set_user_request(self, value: str) -> None:
            self.values["request"] = value

        def set_decision_basis(self, value: object) -> None:
            self.values["basis"] = value

        def set_apply_client_policy(self, value: bool) -> None:
            self.values["policy"] = value

        def set_conversation_context(self, value: str) -> None:
            self.values["context"] = value

    basis = DecisionBasis(principles="principles", client_conditions="conditions")
    answer = _Answer()

    _configure_pure_answer(
        answer,
        request_text="create a task",
        decision_basis=basis,
        apply_client_policy=False,
        conversation_context="ctx",
    )

    assert answer.values == {
        "request": "create a task",
        "basis": basis,
        "policy": False,
        "context": "ctx",
    }


async def test_a_pure_runtime_keeps_message_stream_by_default(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import ossagent.runtime.client_runtime as client_runtime
    from shared.run_constants import PROTOCOL_PURE

    captured: dict[str, object] = {}

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent
        captured["client_config"] = client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    runtime = await build_ossagent_runtime(
        offline_config,
        "outage",
        "auto",
        "sse",
        "direct",
        protocol=PROTOCOL_PURE,
        env_path=tmp_path / "missing.env",
    )
    try:
        client_config = captured["client_config"]
        assert isinstance(client_config, ClientConfig)
        assert client_config.streaming is True
    finally:
        await runtime.aclose()


async def test_auto_pure_mode_sends_when_the_peer_has_no_streaming(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The peer capability, not the deployment transport, decides the pure RPC method."""
    import ossagent.runtime.client_runtime as client_runtime
    from shared.run_constants import PROTOCOL_PURE

    captured: dict[str, object] = {}

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        card = build_agent_card(host="127.0.0.1", port=8000)
        card.capabilities.streaming = False
        return DiscoveredAgent(agent_card=card, url="http://127.0.0.1:8000")

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent
        captured["client_config"] = client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    runtime = await build_ossagent_runtime(
        offline_config,
        "outage",
        "auto",
        "sse",
        "direct",
        protocol=PROTOCOL_PURE,
        env_path=tmp_path / "missing.env",
    )
    try:
        client_config = captured["client_config"]
        assert isinstance(client_config, ClientConfig)
        assert client_config.streaming is False
    finally:
        await runtime.aclose()


async def test_a_pure_modify_sends_the_outer_task_ids(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pure A2A continues the peer's Task; the vendor id is only the picker's identity."""
    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.runtime.client_flow import ClientFlowResult
    from shared.run_constants import FINAL_STATE_TASK_COMPLETED, PROTOCOL_PURE

    captured: dict[str, object] = {}

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    async def fake_pure(**kwargs: object) -> ClientFlowResult:
        captured.update(kwargs)
        return ClientFlowResult(final_state=FINAL_STATE_TASK_COMPLETED)

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    monkeypatch.setattr(client_runtime, "run_pure_client_flow", fake_pure)
    runtime = await build_ossagent_runtime(
        offline_config,
        "outage",
        "auto",
        "sse",
        "direct",
        protocol=PROTOCOL_PURE,
        env_path=tmp_path / "missing.env",
    )
    try:
        await runtime.run(
            user_request="modify the running task",
            run_mode="modify",
            target_task_id="task-1",
            target_context_id="ctx-1",
            target_server_task_id="outer-1",
            target_server_context_id="outer-ctx",
        )
    finally:
        await runtime.aclose()

    assert captured["task_id"] == "outer-1"
    assert captured["context_id"] == "outer-ctx"


async def test_a_direct_pure_modify_sends_the_vendor_task_ids(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A direct standard-A2A hop continues the vendor Task and answers plain questions."""
    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.runtime.client_flow import ClientFlowResult
    from shared.run_constants import FINAL_STATE_TASK_COMPLETED, PROTOCOL_PURE

    captured: dict[str, object] = {}

    async def fake_pure(**kwargs: object) -> ClientFlowResult:
        captured.update(kwargs)
        return ClientFlowResult(final_state=FINAL_STATE_TASK_COMPLETED)

    monkeypatch.setattr(client_runtime, "run_pure_client_flow", fake_pure)
    direct_config = replace(
        offline_config,
        discovery=DISCOVERY_EMS,
        pure_hop="ems",
        ems_a2a_base="https://ems.example:31127/a2a/json",
        ems_token_url="https://ems.example:27417/rest/plat/smapp/v1/sessions",
        ems_token_user="northbound",
        ems_token_value="secret",
    )
    runtime = await build_ossagent_runtime(
        direct_config,
        "outage",
        "auto",
        "webhook",
        DISCOVERY_EMS,
        protocol=PROTOCOL_PURE,
        env_path=tmp_path / "missing.env",
    )
    try:
        await runtime.run(
            user_request="modify the running task",
            run_mode="modify",
            target_task_id="task-1",
            target_context_id="ctx-1",
        )
    finally:
        await runtime.aclose()

    assert captured["task_id"] == "task-1"
    assert captured["context_id"] == "ctx-1"
    assert captured["plain_questions"] is True
    assert captured["message_ends_flow"] is False


async def test_a_pure_modify_without_the_outer_ids_is_refused(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A vendor Task id cannot be continued over pure A2A without the peer's own Task id."""
    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.runtime.client_runtime import ClientRuntimeError
    from shared.run_constants import PROTOCOL_PURE

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        del kwargs
        return _card()

    async def fake_create(agent: object, client_config: ClientConfig | None = None) -> _FakeA2AClient:
        del agent, client_config
        return _FakeA2AClient()

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fake_create)
    runtime = await build_ossagent_runtime(
        offline_config,
        "outage",
        "auto",
        "sse",
        "direct",
        protocol=PROTOCOL_PURE,
        env_path=tmp_path / "missing.env",
    )
    try:
        with pytest.raises(ClientRuntimeError, match="outer Task id"):
            await runtime.run(
                user_request="modify the running task",
                run_mode="modify",
                target_task_id="task-1",
                target_context_id="ctx-1",
            )
    finally:
        await runtime.aclose()


def test_importing_the_server_does_not_import_adk() -> None:
    """The server is a plain A2A/A2A-T service: its assembly must not load Google ADK."""
    sample_root = Path(__file__).resolve().parents[2]
    script = (
        "import sys\n"
        "import testing.mock_ran_agent.server_app\n"
        "assert 'google.adk' not in sys.modules, 'google.adk imported'\n"
        "assert 'google.genai' not in sys.modules, 'google.genai imported'\n"
        "print('server-import-ok')\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(sample_root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(sample_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "server-import-ok" in result.stdout


def test_importing_the_client_runtime_does_not_build_a_server_model() -> None:
    """The client process must not import the server assembly (which used to build LiteLlm).

    A fresh interpreter is required: every other test module of this process already imported
    ``testing.mock_ran_agent.server_app`` for its AgentCard tests.
    """
    sample_root = Path(__file__).resolve().parents[2]
    script = (
        "import sys\n"
        "import ossagent.runtime.client_runtime\n"
        "assert 'testing.mock_ran_agent.server_app' not in sys.modules, 'server assembly imported'\n"
        "assert 'agents.server_agent.agent' not in sys.modules, 'server agent imported'\n"
        "assert 'ossagent.decision.decision_model' not in sys.modules, 'decision model imported'\n"
        "print('client-import-ok')\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(sample_root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["A2AT_LANGUAGE"] = "en-US"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(sample_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    assert "client-import-ok" in result.stdout


async def test_ems_runtime_uses_the_raw_transport_and_skips_the_a2a_sdk_client(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    import ossagent.runtime.client_runtime as client_runtime
    from ossagent.runtime.ems_client import EmsSseTransport

    async def fake_discover(**kwargs: object) -> DiscoveredAgent:
        return _card()

    async def fail_create(*args: object, **kwargs: object) -> object:
        raise AssertionError("the EMS runtime must not build an a2a-sdk client")

    monkeypatch.setattr(client_runtime, "discover_agent", fake_discover)
    monkeypatch.setattr(client_runtime, "create_client", fail_create)
    monkeypatch.setenv("A2AT_LANGUAGE", offline_config.language)

    ems_config = replace(
        offline_config,
        discovery="ems",
        ems_a2a_base="https://ems.example:31127/a2a/json",
        ems_token_url="https://ems.example:27417/rest/plat/smapp/v1/sessions",
        ems_token_user="northbound",
        ems_token_value="secret",
    )
    runtime = await build_ossagent_runtime(
        ems_config,
        "information",
        "manual",
        "sse",
        "ems",
        env_path=tmp_path / "missing.env",
    )

    assert isinstance(runtime.transport, EmsSseTransport)
    assert runtime.ems_client is not None
    assert runtime.a2a_client is None
    assert runtime._httpx_client is None
    await runtime.aclose()


def test_sdk_env_follows_a_shell_adk_model_over_the_source_sdk_keys(
    offline_config: SampleConfig,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Exporting only ADK_MODEL_* must switch the SDK facade to the same lab endpoint."""
    source = tmp_path / ".env"
    source.write_text(
        "A2AT_LLM_MODEL=deepseek-from-file\nA2AT_LLM_BASE_URL=http://127.0.0.1:31943/v1\nA2AT_LLM_API_KEY=file-key\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ADK_MODEL_NAME", "openai/qwen3-32b")
    monkeypatch.setenv("ADK_MODEL_API_BASE", "http://71.77.65.40:8008/v1")
    monkeypatch.setenv("ADK_MODEL_API_KEY", "lab-key")
    live_config = replace(
        offline_config,
        model_mode=MODEL_MODE_LIVE,
        adk_model_name="openai/qwen3-32b",
        adk_model_api_base="http://71.77.65.40:8008/v1",
        adk_model_api_key="lab-key",
    )

    values = dotenv_values(prepare_client_sdk_env(live_config, source).path)

    assert values["A2AT_LLM_MODEL"] == "qwen3-32b"
    assert values["A2AT_LLM_BASE_URL"] == "http://71.77.65.40:8008/v1"
    assert values["A2AT_LLM_API_KEY"] == "lab-key"


async def test_a_scripted_pure_answer_is_recorded_as_an_accept_decision() -> None:
    """The audit stream keeps both halves of a pure round, like an A2A-T proposal/decision."""
    from ossagent.runtime.client_runtime import _announce_pure_proposals

    proposals: list[tuple[object, object]] = []
    decisions: list[tuple[object, object, object]] = []
    answer = _announce_pure_proposals(
        lambda event: "Set the target to 80 Mbps.",
        lambda propose, session: proposals.append((propose, session)),
        3,
        lambda decision, propose, session: decisions.append((decision, propose, session)),
    )
    event = {
        "kind": "status",
        "context_id": "ctx-1",
        "text": "Which target rate?",
        "metadata": {"pure": {"kind": "negotiation", "phase": "question"}},
    }

    assert await answer(event) == "Set the target to 80 Mbps."

    propose, session = proposals[0]
    assert session.round == 1
    decision, propose_again, session_again = decisions[0]
    assert decision.action == "accept"
    assert decision.rationale == "Set the target to 80 Mbps."
    assert propose_again is propose
    assert session_again is session


async def test_a_peer_that_does_not_number_its_rounds_get_a_sequence() -> None:
    """Two unlabelled questions are rounds 1 and 2, not two round 1s."""
    from ossagent.runtime.client_runtime import _announce_pure_proposals

    rounds: list[int] = []
    answer = _announce_pure_proposals(
        lambda event: "Region A",
        lambda propose, session: rounds.append(session.round),
        3,
    )
    event = {
        "kind": "status",
        "text": "Which region?",
        "metadata": {"pure": {"kind": "negotiation", "phase": "question"}},
    }

    await answer(event)
    await answer(event)

    assert rounds == [1, 2]


async def test_the_announce_wrapper_mirrors_why_the_inner_answer_was_empty() -> None:
    """The flow reads the wrapper, so the inner answer's skip reason must be visible there."""
    from ossagent.runtime.client_runtime import _announce_pure_proposals

    class _SilentAnswer:
        last_skip_reason = ""

        def __call__(self, event: dict[str, object]) -> str:
            del event
            self.last_skip_reason = "the model returned accept and the guard dropped it"
            return ""

    inner = _SilentAnswer()
    answer = _announce_pure_proposals(inner, lambda propose, session: None, 3)
    event = {
        "kind": "status",
        "text": "Not feasible, please confirm.",
        "metadata": {"pure": {"kind": "negotiation", "phase": "feasibility"}},
    }

    assert await answer(event) == ""
    assert answer.last_skip_reason == "the model returned accept and the guard dropped it"
