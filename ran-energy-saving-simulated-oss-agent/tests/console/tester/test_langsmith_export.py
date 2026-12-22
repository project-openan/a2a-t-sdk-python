"""Tests of the LangSmith metrics read-back used by the tester report."""

from __future__ import annotations

from typing import Any

import pytest
from console.tester.langfuse_columns import build_trace_columns
from console.tester.langsmith_export.config import LangSmithConfig
from console.tester.langsmith_export.export import (
    ExportError,
    LangSmithClient,
    _run_row,
    export_metrics,
    parse_trace_input,
)

TRACE = "00000000-0000-0000-aaaa-bbbbbbbbbbbb"
RUN = "11111111-1111-1111-1111-111111111111"


def _config(**overrides: Any) -> LangSmithConfig:
    values: dict[str, Any] = {
        "host": "https://api.smith.langchain.com",
        "api_key": "lsv2-test",
        "workspace_id": "ws-1",
        "agent_id": "default",
        "agent_environment": "production",
        "project_id": "project-1",
    }
    values.update(overrides)
    return LangSmithConfig(**values)


def _run(
    *,
    run_id: str = RUN,
    name: str = "LLM call · client_decision_agent",
    run_type: str = "llm",
    parent_ids: list[str] | None = None,
    start: str = "2026-12-22T10:00:00.000Z",
    end: str = "2026-12-22T10:00:01.000Z",
    prompt_tokens: int | None = 30,
    completion_tokens: int | None = 20,
    total_tokens: int | None = 50,
    cached: int | None = 4,
    metadata: dict[str, Any] | None = None,
    inputs: Any = None,
    outputs: Any = None,
) -> dict[str, Any]:
    meta = {
        "kind": "llm",
        "phase": "negotiation",
        "side": "client",
        "stage": "client_decision_agent",
        "runId": "run-1",
        "scope.name": "ran_energy_saving.trace",
        "resourceAttributes.service.name": "ran-energy-saving-sample",
    }
    meta.update(metadata or {})
    run: dict[str, Any] = {
        "id": run_id,
        "trace_id": TRACE,
        "parent_run_ids": parent_ids or [],
        "name": name,
        "run_type": run_type,
        "start_time": start,
        "end_time": end,
        "extra": {"metadata": meta},
        "inputs": inputs if inputs is not None else [],
        "outputs": outputs if outputs is not None else {"ok": True},
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "prompt_token_details": {"raw": {"cache_read": cached}} if cached is not None else None,
        "tags": [],
    }
    return run


def test_parse_trace_input_accepts_uuid_and_trace_url() -> None:
    assert parse_trace_input(TRACE) == (TRACE, None)
    url = f"https://smith.langchain.com/o/ws/projects/p/p1/trace/{TRACE}/run/{RUN}"
    assert parse_trace_input(url) == (TRACE, "https://smith.langchain.com")


def test_parse_trace_input_rejects_garbage() -> None:
    with pytest.raises(ExportError):
        parse_trace_input("not-a-trace")


def test_run_row_maps_llm_tokens_cached_and_metadata() -> None:
    row = _run_row(
        _run(
            metadata={
                "detail": '{"negotiationType":"target","hop":"direct","verdict":"blocked"}',
                "round": "1",
            }
        ),
        TRACE,
    )

    assert row["type"] == "GENERATION"
    assert row["parentObservationId"] is None
    assert row["model"] is None
    assert row["startTime"] == "2026-12-22T10:00:00.000Z"
    assert row["metadata"]["detail.negotiationType"] == "target"
    assert row["metadata"]["detail.verdict"] == "blocked"
    assert row["metadata"]["attributes.gen_ai.usage.input_tokens"] == "30"
    assert row["usageDetails"] == {
        "input": 26,
        "input_cached": 4,
        "output": 20,
        "total": 50,
    }


def test_run_row_maps_server_sendmessage_to_agent() -> None:
    row = _run_row(
        _run(
            name="SendMessage",
            run_type="chain",
            prompt_tokens=1000,
            completion_tokens=200,
            total_tokens=1200,
            cached=None,
            metadata={
                "side": None,
                "kind": None,
                "otor": None,
                "otel.resource.service.name": "a2a-t-server",
                "gen_ai.agent.a2a.response": '{"status":{"state":"TASK_STATE_WORKING"}}',
            },
        ),
        TRACE,
    )

    assert row["type"] == "AGENT"
    assert row["metadata"]["side"] == "server"
    assert row["metadata"]["resourceAttributes.service.name"] == "a2a-t-server"
    assert row["metadata"]["attributes.gen_ai.agent.a2a.response"]["status"]["state"] == "TASK_STATE_WORKING"
    assert row["usageDetails"] == {"input": 1000, "input_cached": 0, "output": 200, "total": 1200}


def test_run_row_resolves_the_direct_parent_from_ancestors() -> None:
    row = _run_row(_run(parent_ids=["root", "phase", "parent"]), TRACE)
    assert row["parentObservationId"] == "parent"


def test_client_headers_and_agent_project_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config(project_id="")
    client = LangSmithClient(config)
    headers = client.session.headers
    assert headers["x-api-key"] == "lsv2-test"
    assert headers["X-Tenant-Id"] == "ws-1"

    def fake_get_json(path: str, params: Any = None) -> Any:
        del params
        assert path == "/api/v1/agents"
        return {
            "items": [
                {
                    "id": "default",
                    "environments": [
                        {"environment": "PRODUCTION", "tracer_session_id": "project-1"}
                    ],
                }
            ]
        }

    monkeypatch.setattr(client, "get_json", fake_get_json)
    assert client.resolve_project_id() == "project-1"
    client.close()


def test_export_metrics_builds_the_report_values(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        _run(
            run_id="opened",
            name="run opened",
            run_type="chain",
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            cached=None,
            metadata={
                "kind": None,
                "side": None,
                "stage": None,
                "runId": "run-1",
                "receivedAt": "2026-12-22T09:59:59.000Z",
                "protocol": "a2a-t",
                "scenario": "night",
                "runMode": "create",
                "mode": "auto",
                "modelMode": "live",
                "sourceKind": "presentation",
                "chainId": "conv-1",
                "rounds": "1",
                "negotiated": "true",
                "scope.name": "ran-energy-saving-sample",
            },
            start="2026-12-22T09:59:59.000Z",
            end="2026-12-22T09:59:59.000Z",
        ),
        _run(
            name="Decision · accept · R1",
            run_type="chain",
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            cached=None,
            metadata={
                "kind": "accept",
                "phase": "negotiation",
                "round": "1",
                "runId": "run-1",
                "stage": None,
            },
            start="2026-12-22T10:00:03.000Z",
            end="2026-12-22T10:00:03.000Z",
        ),
        _run(
            name="LLM call · client_decision_agent",
            metadata={"runId": "run-1", "round": "1"},
            start="2026-12-22T10:00:01.000Z",
            end="2026-12-22T10:00:02.000Z",
        ),
    ]
    monkeypatch.setattr(
        LangSmithClient,
        "fetch_trace_runs",
        lambda self, trace_id: rows,
    )

    result = export_metrics(_config(), TRACE, run_id="run-1")
    metrics = result["metrics"]
    assert metrics["protocol"] == "a2a-t"
    assert metrics["scenario"] == "night"
    assert metrics["tokens"]["input"] == 0
    assert metrics["tokens"]["excludedClient"]["input"] == 30
    assert metrics["tokens"]["excludedClient"]["cachedInput"] == 4
    assert metrics["tokens"]["excludedClient"]["output"] == 20
    assert metrics["negotiation"]["decisionAgentMs"] == 1000
    assert metrics["negotiation"]["rounds"] == 1


def test_build_trace_columns_reads_langsmith_and_caches(tmp_path, monkeypatch) -> None:
    runs = [
        _run(
            run_id="finished",
            name="Run finished",
            run_type="chain",
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            cached=None,
            metadata={"kind": "finished", "side": "client", "runId": "run-1", "stage": None},
        )
    ]
    monkeypatch.setattr(LangSmithClient, "fetch_trace_runs", lambda self, trace_id: runs)
    cells, note = build_trace_columns(
        _config(),
        run_id="run-1",
        trace_id=TRACE,
        out_root=tmp_path / "langfuse-export",
    )
    assert note == ""
    assert len(cells) == 17
    # A second call is served from the cache even after the fake is removed.
    monkeypatch.setattr(
        LangSmithClient,
        "fetch_trace_runs",
        lambda self, trace_id: (_ for _ in ()).throw(AssertionError("cache miss")),
    )
    cached_cells, cached_note = build_trace_columns(
        _config(),
        run_id="run-1",
        trace_id=TRACE,
        out_root=tmp_path / "langfuse-export",
    )
    assert cached_note == ""
    assert cached_cells == cells
