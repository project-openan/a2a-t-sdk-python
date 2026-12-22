"""Tests for the LangSmith export of one client run's Run Explorer spans."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from infra.config import MODEL_MODE_LIVE, SampleConfig, load_config
from infra.tracing.langsmith import (
    LANGSMITH_SCOPE_NAME,
    LangSmithRunMetadata,
    LangSmithSpanExporter,
    create_langsmith_exporter,
    langsmith_otlp_endpoint,
    langsmith_otlp_headers,
    langsmith_trace_id_from_span_id,
)


class _FakeClient:
    def __init__(self) -> None:
        self.flushed = 0
        self.url: str | None = "https://smith.langchain.com/o/ws/projects/p/p1/trace/t1/run/r1"
        self.last_url_args: dict[str, str] | None = None

    def flush(self) -> None:
        self.flushed += 1

    def get_trace_url(self, *, trace_id: str, root_run_id: str) -> str | None:
        self.last_url_args = {"trace_id": trace_id, "root_run_id": root_run_id}
        return self.url


class _Runtime:
    """Runtime double with a real OTel tracer and an in-memory exporter."""

    def __init__(self) -> None:
        self.spans = InMemorySpanExporter()
        self.provider = TracerProvider()
        self.provider.add_span_processor(SimpleSpanProcessor(self.spans))
        self.tracer = self.provider.get_tracer(LANGSMITH_SCOPE_NAME)
        self.client = _FakeClient()


def _metadata() -> LangSmithRunMetadata:
    return LangSmithRunMetadata(
        run_id="run-1",
        scenario="night",
        conversation_id="conv-1",
        chain_id="chain-1",
        user_id="user-1",
        language="en-US",
        mode="auto",
        protocol="a2a-t",
        transport="sse",
        discovery="direct",
        intent_mode="processed",
        model_mode="live",
        model_label="live (m)",
        case_id="case-1",
        case_name="Night case",
        batch_id="batch-1",
        user_request="save energy",
    )


def _exporter(
    offline_config: SampleConfig,
    *,
    capture: bool = True,
    span_level: str = "full",
    parent_trace_id: str | None = None,
    workflow_root_span_id: str | None = None,
    create_workflow_root: bool = False,
) -> tuple[LangSmithSpanExporter, _Runtime]:
    runtime = _Runtime()
    config = replace(
        offline_config,
        model_mode=MODEL_MODE_LIVE,
        trace_backend="langsmith",
        langsmith_api_key="lsv2-test",
        langsmith_capture_content=capture,
        langsmith_ui_base_url="https://www.smith.langchain.com/o/ws/a/default/projects/p/p1",
        trace_span_level=span_level,
    )
    return (
        LangSmithSpanExporter(
            runtime=runtime,  # type: ignore[arg-type]
            config=config,
            metadata=_metadata(),
            parent_trace_id=parent_trace_id,
            workflow_root_span_id=workflow_root_span_id,
            create_workflow_root=create_workflow_root,
        ),
        runtime,
    )


def _llm_span(**overrides: object) -> dict[str, object]:
    span: dict[str, object] = {
        "kind": "llm",
        "phase": "negotiation",
        "title": "LLM call · client_decision_agent",
        "status": "ok",
        "startedAt": "2026-11-05T10:00:00.000Z",
        "endedAt": "2026-11-05T10:00:01.000Z",
        "durationMs": 1000,
        "model": "deepseek-v4.1-flash",
        "tokens": {"prompt": 30, "completion": 20, "total": 50, "cached": 4},
        "spanId": "llm_0001",
        "round": 1,
        "side": "client",
        "stage": "client_decision_agent",
        "detail": {
            "request": {"messages": [{"role": "user", "content": "propose"}]},
            "response": {"rawContent": '{"ok":true}', "parsed": {"ok": True}},
        },
    }
    span.update(overrides)
    return span


def _task_created_span(**overrides: object) -> dict[str, object]:
    span: dict[str, object] = {
        "kind": "task_created",
        "phase": "execution",
        "title": "Task created",
        "status": "ok",
        "startedAt": "2026-11-05T10:00:02.000Z",
        "endedAt": "2026-11-05T10:00:02.000Z",
        "spanId": "created_0001",
        "detail": {"state": "TASK_STATE_SUBMITTED"},
    }
    span.update(overrides)
    return span


def _by_name(runtime: _Runtime) -> dict[str, Any]:
    return {span.name: span for span in runtime.spans.get_finished_spans()}


def test_exporter_is_disabled_without_a_key(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("A2AT_SAMPLE_MODEL_MODE=live\n", encoding="utf-8")

    assert create_langsmith_exporter(load_config(env_path=env), _metadata()) is None


def test_langfuse_backend_does_not_create_a_langsmith_exporter(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "A2AT_SAMPLE_MODEL_MODE=live\nA2AT_SAMPLE_TRACE_BACKEND=langfuse\nLANGSMITH_API_KEY=lsv2-test\n",
        encoding="utf-8",
    )

    assert create_langsmith_exporter(load_config(env_path=env), _metadata()) is None


def test_headers_prefer_agent_addressing_and_never_send_both(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text(
        "\n".join(
            [
                "LANGSMITH_API_KEY=lsv2-test",
                "LANGSMITH_WORKSPACE_ID=ws-1",
                "LANGSMITH_AGENT_ID=default",
                "LANGSMITH_AGENT_ENVIRONMENT=production",
                "LANGSMITH_PROJECT=default",
            ]
        ),
        encoding="utf-8",
    )
    config = load_config(env_path=env)

    headers = langsmith_otlp_headers(config)
    assert headers["x-api-key"] == "lsv2-test"
    assert headers["X-Tenant-Id"] == "ws-1"
    assert headers["Langsmith-Agent-Id"] == "default"
    assert headers["Langsmith-Agent-Environment"] == "production"
    assert "Langsmith-Project" not in headers
    assert langsmith_otlp_endpoint(config) == "https://api.smith.langchain.com/otel/v1/traces"

    project_env = tmp_path / "project.env"
    project_env.write_text(
        "LANGSMITH_API_KEY=lsv2-test\nLANGSMITH_ENDPOINT=https://ls.internal/\nLANGSMITH_PROJECT=night\n",
        encoding="utf-8",
    )
    project_config = load_config(env_path=project_env)
    project_headers = langsmith_otlp_headers(project_config)
    assert project_headers == {"x-api-key": "lsv2-test", "Langsmith-Project": "night"}
    assert langsmith_otlp_endpoint(project_config) == "https://ls.internal/otel/v1/traces"


def test_llm_span_becomes_an_llm_run_with_usage(offline_config: SampleConfig) -> None:
    exporter, runtime = _exporter(offline_config)

    exporter(_llm_span())

    spans = _by_name(runtime)
    llm = spans["LLM call · client_decision_agent"]
    attributes = llm.attributes
    assert attributes["langsmith.span.kind"] == "llm"
    assert attributes["gen_ai.operation.name"] == "chat"
    assert attributes["gen_ai.request.model"] == "deepseek-v4.1-flash"
    assert attributes["gen_ai.response.model"] == "deepseek-v4.1-flash"
    assert attributes["gen_ai.usage.input_tokens"] == 30
    assert attributes["gen_ai.usage.output_tokens"] == 20
    assert attributes["gen_ai.usage.total_tokens"] == 50
    assert attributes["gen_ai.usage.cache_read.input_tokens"] == 4
    assert attributes["langsmith.metadata.ls_model_name"] == "deepseek-v4.1-flash"
    assert json.loads(attributes["input.value"]) == [{"role": "user", "content": "propose"}]
    assert attributes["output.value"] == '{"ok":true}'
    assert attributes["langsmith.metadata.kind"] == "llm"
    assert attributes["langsmith.metadata.side"] == "client"
    assert attributes["langsmith.metadata.stage"] == "client_decision_agent"
    assert attributes["langsmith.metadata.thread_id"] == "chain-1"
    started = int(datetime(2026, 11, 5, 10, 0, 0, tzinfo=UTC).timestamp() * 1_000_000_000)
    assert llm.start_time == started
    assert llm.end_time == started + 1_000_000_000
    assert llm.parent is not None


def test_observation_tree_has_root_and_phase_and_round_containers(
    offline_config: SampleConfig,
) -> None:
    exporter, runtime = _exporter(offline_config)

    exporter(_llm_span(round=1))
    exporter(_llm_span(spanId="llm_0002", round=2, title="LLM call · accept"))
    exporter(_task_created_span())
    exporter.finish(result=None, error=None)

    names = {span.name for span in runtime.spans.get_finished_spans()}
    assert {"trace · night · a2a-t", "run opened", "run · night · a2a-t"} <= names
    assert {"round 1", "round 2", "phase · negotiation", "phase · execution"} <= names
    spans = list(runtime.spans.get_finished_spans())
    trace_root = next(span for span in spans if span.name == "trace · night · a2a-t")
    assert trace_root.parent is None
    run_opened = next(span for span in spans if span.name == "run opened")
    assert f"{run_opened.parent.span_id:016x}" == f"{trace_root.get_span_context().span_id:016x}"
    assert run_opened.parent.trace_id == trace_root.get_span_context().trace_id
    assert trace_root.attributes["langsmith.span.kind"] == "chain"
    assert trace_root.attributes["langsmith.trace.name"] == "night · a2a-t"
    assert trace_root.attributes["langsmith.trace.session_id"] == "chain-1"
    assert "langsmith.metadata.workflow" not in trace_root.attributes


def test_capture_content_off_omits_inputs_outputs_and_detail(offline_config: SampleConfig) -> None:
    exporter, runtime = _exporter(offline_config, capture=False)

    exporter(_llm_span())

    llm = _by_name(runtime)["LLM call · client_decision_agent"]
    assert "input.value" not in llm.attributes
    assert "output.value" not in llm.attributes


def test_snapshot_exposes_the_langsmith_trace_id_and_url(offline_config: SampleConfig) -> None:
    exporter, runtime = _exporter(offline_config)
    exporter(_llm_span())
    exporter.finish(result=None, error=None)

    snapshot = exporter.snapshot(resolve_url=True)

    spans = {span.name: span for span in runtime.spans.get_finished_spans()}
    root = spans["trace · night · a2a-t"]
    root_span_id = f"{root.get_span_context().span_id:016x}"
    assert snapshot["backend"] == "langsmith"
    assert snapshot["enabled"] is True
    assert snapshot["traceId"] == langsmith_trace_id_from_span_id(root_span_id)
    assert snapshot["url"] == "https://smith.langchain.com/o/ws/projects/p/p1/trace/t1/run/r1"
    assert runtime.client.last_url_args == {
        "trace_id": snapshot["traceId"],
        "root_run_id": snapshot["traceId"],
    }
    assert runtime.client.flushed == 1
    assert snapshot["status"] == "exported"


def test_client_builds_the_trace_url_from_the_configured_project_url(
    offline_config: SampleConfig,
) -> None:
    from infra.tracing.langsmith import _LangSmithClient

    config = replace(
        offline_config,
        langsmith_api_key="lsv2-test",
        langsmith_ui_base_url="https://www.smith.langchain.com/o/ws/a/default/projects/p/p1",
    )
    client = _LangSmithClient(config, provider=object())

    url = client.get_trace_url(
        trace_id="00000000-0000-0000-aaaa-bbbbbbbbbbbb",
        root_run_id="00000000-0000-0000-aaaa-bbbbbbbbbbbb",
    )
    assert url == (
        "https://www.smith.langchain.com/o/ws/a/default/projects/p/p1"
        "/trace/00000000-0000-0000-aaaa-bbbbbbbbbbbb/run/00000000-0000-0000-aaaa-bbbbbbbbbbbb"
    )


def test_workflow_root_is_adopted_by_a_retry(offline_config: SampleConfig) -> None:
    first, first_runtime = _exporter(
        offline_config,
        parent_trace_id="a" * 32,
        create_workflow_root=True,
    )
    anchor_span_id = first.workflow_root_span_id
    assert len(anchor_span_id) == 16
    first.finish(result=None, error=None)
    anchor = _by_name(first_runtime)["workflow · night · a2a-t"]
    assert f"{anchor.get_span_context().span_id:016x}" == anchor_span_id

    second, second_runtime = _exporter(
        offline_config,
        parent_trace_id="a" * 32,
        workflow_root_span_id=anchor_span_id,
    )
    assert second.workflow_root_span_id == anchor_span_id
    assert second.langsmith_trace_id == first.langsmith_trace_id
    assert second.trace_id == "a" * 32
    second(_llm_span())
    second.finish(result=None, error=None)
    names = {span.name for span in second_runtime.spans.get_finished_spans()}
    assert "workflow · night · a2a-t" not in names
    assert "run · night · a2a-t" in names
    retry_root = _by_name(second_runtime)["run opened"]
    assert retry_root.parent is not None
    assert f"{retry_root.parent.span_id:016x}" == anchor_span_id


def test_reduced_level_keeps_phase_rows_and_final_status(offline_config: SampleConfig) -> None:
    exporter, runtime = _exporter(offline_config, span_level="minimal")
    exporter(_llm_span())
    exporter({"kind": "transport", "phase": "dispatch", "title": "wire", "spanId": "x1"})
    exporter.finish(result=None, error=None)

    names = {span.name for span in runtime.spans.get_finished_spans()}
    assert "LLM call · client_decision_agent" in names
    assert "wire" not in names


def test_phase_level_keeps_every_phase_carrier(offline_config: SampleConfig) -> None:
    """The default phase level must export the same carriers as the Langfuse contract."""
    from infra.tracing.langfuse import exported_span_kinds

    phase_kinds = sorted(exported_span_kinds("phase") or ())
    exporter, runtime = _exporter(offline_config, span_level="phase")
    for index, kind in enumerate(phase_kinds):
        exporter(
            {
                "kind": kind,
                "phase": "negotiation",
                "title": f"{kind} title",
                "round": 1,
                "spanId": f"carrier_{index}",
                "detail": {"negotiationType": "target"},
            }
        )
    exporter({"kind": "transport", "phase": "dispatch", "title": "wire", "spanId": "x1"})
    exporter({"kind": "run_started", "phase": "dispatch", "title": "Run started", "spanId": "x2"})
    exporter.finish(result=None, error=None)

    spans = list(runtime.spans.get_finished_spans())
    exported_kinds = {
        str((span.attributes or {}).get("langsmith.metadata.kind"))
        for span in spans
    }
    assert set(phase_kinds) <= exported_kinds
    assert "transport" not in exported_kinds
    assert "run_started" not in exported_kinds
    names = {span.name for span in spans}
    assert "Propose · target · R1" in names
    assert "Decision · accept · R1" in names
    assert "Decision · counter · R1" in names
    assert "Decision · reject · R1" in names
    assert "Negotiation started · target · R1" in names
    assert not any(name.startswith(("phase ·", "round ")) for name in names)


def test_finish_writes_the_run_result_on_the_attempt_root(offline_config: SampleConfig) -> None:
    exporter, runtime = _exporter(offline_config)

    class _Result:
        final_state = "task_completed"
        task_id = "task-1"
        report = {"ok": True}

    exporter.finish(result=_Result(), error=None)

    root = _by_name(runtime)["run · night · a2a-t"]
    assert json.loads(root.attributes["output.value"]) == {
        "finalState": "task_completed",
        "taskId": "task-1",
        "report": {"ok": True},
    }
