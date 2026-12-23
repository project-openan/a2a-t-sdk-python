"""Tests of the LangSmith metrics read-back used by the tester report."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
import requests
from console.tester.langfuse_columns import build_trace_columns
from console.tester.langsmith_export import export as langsmith_export_module
from console.tester.langsmith_export.backend import fetch_root_run, find_trace_by_otel_id
from console.tester.langsmith_export.client import RUN_SELECTS
from console.tester.langsmith_export.config import LangSmithConfig
from console.tester.langsmith_export.export import (
    ApiError,
    AuthError,
    ExportError,
    LangSmithClient,
    NetworkError,
    NotFoundError,
    _run_row,
    export_metrics,
    parse_project_hint,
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


class _Response:
    def __init__(self, status: int, payload: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = ""

    def json(self) -> Any:
        return self._payload


def test_client_maps_407_to_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LangSmithClient(_config())
    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: _Response(407))
    with pytest.raises(AuthError):
        client.get_json("/api/v1/sessions")
    client.close()


def test_client_retries_429_honouring_an_http_date_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = LangSmithClient(_config())
    future = datetime.now(timezone.utc) + timedelta(seconds=30)
    retry_after = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
    responses = [
        _Response(429, headers={"Retry-After": retry_after}),
        _Response(200, {"ok": True}),
    ]
    monkeypatch.setattr(
        client.session,
        "request",
        lambda *args, **kwargs: responses.pop(0),
    )
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda seconds: sleeps.append(seconds))

    assert client.get_json("/api/v1/sessions") == {"ok": True}
    assert len(sleeps) == 1
    assert 0 < sleeps[0] <= 60
    client.close()


def test_client_strips_api_key_on_a_cross_host_redirect() -> None:
    client = LangSmithClient(_config())
    prepared = requests.Request("GET", "https://other.example/x").prepare()
    prepared.headers["X-Api-Key"] = "lsv2-test"
    prepared.headers["X-Tenant-Id"] = "ws-1"
    response = requests.Response()
    response.request = requests.Request("GET", "https://api.smith.langchain.com/x").prepare()

    client.session.rebuild_auth(prepared, response)

    assert "X-Api-Key" not in prepared.headers
    assert "X-Tenant-Id" not in prepared.headers
    client.close()


def test_client_does_not_use_ambient_netrc_credentials() -> None:
    client = LangSmithClient(_config())
    assert callable(client.session.auth)
    request = requests.Request("GET", "https://api.smith.langchain.com/x").prepare()
    assert client.session.auth(request) is request
    client.close()


def test_client_retry_exhaustion_reports_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LangSmithClient(_config(max_attempts=2))
    monkeypatch.setattr(client.session, "request", lambda *args, **kwargs: _Response(503))
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    with pytest.raises(NetworkError):
        client.get_json("/api/v1/sessions")
    client.close()


def test_resolve_project_id_uses_v2_sessions_by_exact_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(agent_id="", agent_environment="", project="nightly", project_id="")
    client = LangSmithClient(config)
    calls: list[tuple[str, Any]] = []

    def fake_get_json(path: str, params: Any = None) -> Any:
        calls.append((path, params))
        if path == "/api/v2/sessions":
            return {"items": [{"id": "proj-v2", "name": "nightly"}]}
        raise AssertionError(path)

    monkeypatch.setattr(client, "get_json", fake_get_json)
    assert client.resolve_project_id() == "proj-v2"
    assert calls == [("/api/v2/sessions", {"name": "nightly", "page_size": 20})]
    client.close()


def test_resolve_project_id_falls_back_to_v1_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(agent_id="", agent_environment="", project="nightly", project_id="")
    client = LangSmithClient(config)
    calls: list[str] = []

    def fake_get_json(path: str, params: Any = None) -> Any:
        calls.append(path)
        if path == "/api/v2/sessions":
            raise ApiError("HTTP 404", status=404)
        if path == "/api/v1/sessions":
            return [{"id": "proj-v1", "name": "nightly"}]
        raise AssertionError(path)

    monkeypatch.setattr(client, "get_json", fake_get_json)
    assert client.resolve_project_id() == "proj-v1"
    assert calls == ["/api/v2/sessions", "/api/v1/sessions"]
    client.close()


def test_resolve_project_id_does_not_guess_a_fuzzy_project_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(agent_id="", agent_environment="", project="nightly", project_id="")
    client = LangSmithClient(config)
    monkeypatch.setattr(
        client,
        "get_json",
        lambda path, params=None: {"items": [{"id": "other", "name": "nightly-2"}]},
    )
    with pytest.raises(NotFoundError):
        client.resolve_project_id()
    client.close()


def test_resolve_project_id_accepts_a_uuid_project_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = "0123456789abcdef0123456789abcdef"
    config = _config(agent_id="", agent_environment="", project=raw, project_id="")
    client = LangSmithClient(config)
    monkeypatch.setattr(
        client,
        "get_json",
        lambda path, params=None: (_ for _ in ()).throw(AssertionError("must not call the API")),
    )
    assert client.resolve_project_id() == "01234567-89ab-cdef-0123-456789abcdef"
    client.close()


def test_fetch_trace_runs_v2_uses_auto_window_and_dedupes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = LangSmithClient(_config())
    seen: list[tuple[str, Any]] = []
    pages = [
        {"items": [{"id": "a"}, {"id": "a"}], "next_cursor": "c2"},
        {"items": [{"id": "b"}], "next_cursor": None},
    ]

    def fake_get_json(path: str, params: Any = None) -> Any:
        seen.append((path, params))
        return pages.pop(0)

    monkeypatch.setattr(client, "get_json", fake_get_json)
    rows = client.fetch_trace_runs(TRACE)

    assert [row["id"] for row in rows] == ["a", "b"]
    path, params = seen[0]
    assert path == f"/api/v2/traces/{TRACE}/runs"
    assert params["project_id"] == "project-1"
    assert params["min_start_time"].endswith("Z")
    assert params["max_start_time"].endswith("Z")
    assert params["selects"] == list(RUN_SELECTS)
    assert seen[1][1]["cursor"] == "c2"
    client.close()


def test_fetch_trace_runs_falls_back_to_legacy_v1_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = LangSmithClient(_config())
    calls: list[tuple[str, str, Any]] = []

    def fake_get_json(path: str, params: Any = None) -> Any:
        calls.append(("GET", path, params))
        raise ApiError("HTTP 404", status=404)

    responses = [
        {"runs": [{"id": "a"}], "cursors": {"next": "c2"}},
        {"runs": [{"id": "b"}], "cursors": {}},
    ]

    def fake_post_json(path: str, json_body: Any = None) -> Any:
        calls.append(("POST", path, json_body))
        return responses.pop(0)

    monkeypatch.setattr(client, "get_json", fake_get_json)
    monkeypatch.setattr(client, "post_json", fake_post_json)
    rows = client.fetch_trace_runs(TRACE)

    assert [row["id"] for row in rows] == ["a", "b"]
    posts = [call for call in calls if call[0] == "POST"]
    assert len(posts) == 2
    assert posts[0][1] == "/api/v1/runs/query"
    body = posts[0][2]
    assert body["trace"] == TRACE
    assert body["session"] == ["project-1"]
    assert body["limit"] == 100
    assert "start_time" in body and "end_time" in body
    assert posts[1][2]["cursor"] == "c2"
    client.close()


def test_fetch_trace_runs_auth_error_is_not_hidden_by_v1_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = LangSmithClient(_config())
    monkeypatch.setattr(
        client,
        "get_json",
        lambda path, params=None: (_ for _ in ()).throw(AuthError("HTTP 401")),
    )
    monkeypatch.setattr(
        client,
        "post_json",
        lambda path, json_body=None: (_ for _ in ()).throw(AssertionError("must not fall back")),
    )
    with pytest.raises(AuthError):
        client.fetch_trace_runs(TRACE)
    client.close()


def test_fetch_trace_runs_caps_the_row_count_and_reports_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = LangSmithClient(_config())
    page = {"items": [{"id": f"r{index}"} for index in range(5001)], "next_cursor": None}
    monkeypatch.setattr(client, "get_json", lambda path, params=None: page)
    rows = client.fetch_trace_runs(TRACE)
    assert len(rows) == 5000
    assert client.warnings == ["trace run page limit reached; the export may be incomplete"]
    client.close()


def test_fetch_trace_runs_raises_not_found_when_v2_returns_no_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = LangSmithClient(_config())
    monkeypatch.setattr(client, "get_json", lambda path, params=None: {"items": [], "next_cursor": None})
    monkeypatch.setattr(
        client,
        "post_json",
        lambda path, json_body=None: (_ for _ in ()).throw(AssertionError("must not fall back")),
    )
    with pytest.raises(NotFoundError):
        client.fetch_trace_runs(TRACE)
    client.close()


def test_find_trace_by_otel_id_queries_metadata_in_the_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = "0123456789abcdef0123456789abcdef"
    client = LangSmithClient(_config())
    calls: list[tuple[str, Any]] = []

    def fake_post_json(path: str, json_body: Any = None) -> Any:
        calls.append((path, json_body))
        return {
            "items": [
                {
                    "id": RUN,
                    "trace_id": TRACE,
                    "project_id": "project-1",
                    "start_time": "2026-12-22T10:00:00.000Z",
                    "parent_run_ids": [],
                }
            ]
        }

    monkeypatch.setattr(client, "post_json", fake_post_json)
    result = find_trace_by_otel_id(client, raw, project_ids=["project-1"])

    assert result is not None
    assert result["trace_id"] == TRACE
    assert result["project_id"] == "project-1"
    assert calls[0][0] == "/api/v2/runs/query"
    body = calls[0][1]
    assert body["filter"] == f"metadata.OTEL_TRACE_ID:{raw}"
    assert body["project_ids"] == ["project-1"]
    assert body["page_size"] == 5
    assert body["selects"] == [
        "ID",
        "TRACE_ID",
        "PROJECT_ID",
        "START_TIME",
        "PARENT_RUN_IDS",
        "RUN_TYPE",
        "DOTTED_ORDER",
    ]
    client.close()


def test_fetch_root_run_falls_back_to_v2_with_the_project_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = "33333333-3333-3333-3333-333333333333"
    client = LangSmithClient(_config())
    calls: list[tuple[str, Any]] = []

    def fake_get_json(path: str, params: Any = None) -> Any:
        calls.append((path, params))
        if path.startswith("/api/v1/runs/"):
            raise ApiError("HTTP 404", status=404)
        if path.startswith("/api/v2/runs/"):
            return {"id": RUN, "trace_id": TRACE, "project_id": project}
        raise AssertionError(path)

    monkeypatch.setattr(client, "get_json", fake_get_json)
    payload = fetch_root_run(client, RUN, project_hint=project)

    assert payload["trace_id"] == TRACE
    assert calls[0][0] == f"/api/v1/runs/{RUN}"
    assert calls[1][0] == f"/api/v2/runs/{RUN}"
    assert calls[1][1]["project_id"] == project
    client.close()


def test_export_metrics_resolves_a_child_run_id_through_the_root_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str | None]] = []
    rows = [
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

    def fake_fetch(self: LangSmithClient, trace_id: str, *, project_id: str | None = None) -> list[dict[str, Any]]:
        calls.append((trace_id, project_id))
        if len(calls) == 1:
            raise NotFoundError("not found")
        return rows

    monkeypatch.setattr(LangSmithClient, "fetch_trace_runs", fake_fetch)
    monkeypatch.setattr(
        langsmith_export_module,
        "fetch_root_run",
        lambda client, lookup_id, project_hint=None, warnings=None: {
            "id": lookup_id,
            "trace_id": TRACE,
            "project_id": "project-1",
        },
    )
    monkeypatch.setattr(
        langsmith_export_module,
        "find_trace_by_otel_id",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not run OTel lookup")),
    )

    result = export_metrics(_config(), RUN, run_id="run-1")

    assert result["metrics"] is not None
    assert calls == [
        (RUN, None),
        (TRACE, "project-1"),
    ]


def test_export_metrics_resolves_an_otel_trace_id_when_the_trace_lookup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = "0123456789abcdef0123456789abcdef"
    calls: list[tuple[str, str | None]] = []
    rows = [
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

    def fake_fetch(self: LangSmithClient, trace_id: str, *, project_id: str | None = None) -> list[dict[str, Any]]:
        calls.append((trace_id, project_id))
        if len(calls) == 1:
            raise NotFoundError("not found")
        return rows

    monkeypatch.setattr(LangSmithClient, "fetch_trace_runs", fake_fetch)
    monkeypatch.setattr(
        langsmith_export_module,
        "fetch_root_run",
        lambda *args, **kwargs: (_ for _ in ()).throw(NotFoundError("not found")),
    )
    monkeypatch.setattr(
        langsmith_export_module,
        "find_trace_by_otel_id",
        lambda client, trace_id, warnings=None, project_ids=None: {
            "trace_id": TRACE,
            "project_id": "project-1",
            "run": {},
        },
    )

    result = export_metrics(_config(), raw, run_id="run-1")

    assert result["metrics"] is not None
    assert calls == [
        ("01234567-89ab-cdef-0123-456789abcdef", None),
        (TRACE, "project-1"),
    ]


def test_export_metrics_reports_client_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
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

    def fake_fetch(self: LangSmithClient, trace_id: str, *, project_id: str | None = None) -> list[dict[str, Any]]:
        self.warnings = ["trace run page limit reached; the export may be incomplete"]
        return rows

    monkeypatch.setattr(LangSmithClient, "fetch_trace_runs", fake_fetch)
    result = export_metrics(_config(), TRACE, run_id="run-1")
    assert "trace run page limit reached; the export may be incomplete" in result["warnings"]


def test_parse_trace_input_canonicalises_32_hex_and_prefers_the_query_trace_id() -> None:
    raw = "0123456789abcdef0123456789abcdef"
    assert parse_trace_input(raw) == ("01234567-89ab-cdef-0123-456789abcdef", None)

    url = f"https://smith.langchain.com/o/org/projects/p/p1/r/{RUN}?traceId={TRACE}&poll=true"
    assert parse_trace_input(url) == (TRACE, "https://smith.langchain.com")


def test_parse_project_hint_reads_project_paths_and_query() -> None:
    path_url = f"https://smith.langchain.com/o/org/projects/p/proj-1/trace/{TRACE}/run/{RUN}"
    assert parse_project_hint(path_url) == "proj-1"
    query_url = f"https://smith.langchain.com/o/org/traces/{TRACE}?projectId=proj-2"
    assert parse_project_hint(query_url) == "proj-2"
    assert parse_project_hint(TRACE) is None


def test_langsmith_config_normalises_endpoint_suffixes_and_project_id() -> None:
    config = _config(
        host="https://ls.internal/api/v2/",
        project_id="0123456789abcdef0123456789abcdef",
    )
    assert config.host == "https://ls.internal"
    assert config.project_id == "01234567-89ab-cdef-0123-456789abcdef"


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


def test_run_row_maps_a_wildcard_agent_service_sendmessage_to_server_agent() -> None:
    row = _run_row(
        _run(
            name="SendMessage-negotiation",
            run_type="chain",
            prompt_tokens=1000,
            completion_tokens=200,
            total_tokens=1200,
            cached=None,
            metadata={
                "side": None,
                "otel.resource.service.name": "ran-energy-saving-agent-prod",
            },
        ),
        TRACE,
    )

    assert row["type"] == "AGENT"
    assert row["metadata"]["side"] == "server"
    assert row["metadata"]["resourceAttributes.service.name"] == "ran-energy-saving-agent-prod"


def test_run_row_reads_tokens_from_the_metadata_tokens_payload() -> None:
    run = _run(
        name="LLM call · task_t_slot_extraction",
        run_type="llm",
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        cached=None,
        metadata={
            "side": "client",
            "stage": "task_t_slot_extraction",
            "tokens": '{"input": 900, "input_cached": 100, "output": 50, "total": 950}',
        },
    )

    row = _run_row(run, TRACE)

    assert row["usageDetails"] == {"input": 800, "input_cached": 100, "output": 50, "total": 950}
    assert row["metadata"]["attributes.gen_ai.usage.input_tokens"] == "900"
    assert row["metadata"]["attributes.gen_ai.usage.output_tokens"] == "50"


def test_export_metrics_handles_a_pure_trace_with_a_wildcard_agent_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def server_run(run_id: str, start: str, end: str, input_tokens: int) -> dict[str, Any]:
        return _run(
            run_id=run_id,
            name="SendMessage",
            run_type="chain",
            start=start,
            end=end,
            prompt_tokens=None,
            completion_tokens=None,
            total_tokens=None,
            cached=None,
            metadata={
                "kind": None,
                "stage": None,
                "side": None,
                "runId": None,
                "scope.name": "ran-energy-saving-agent-prod",
                "resourceAttributes.service.name": "ran-energy-saving-agent-prod",
                "otel.resource.service.name": "ran-energy-saving-agent-prod",
                "attributes.gen_ai.usage.input_tokens": str(input_tokens),
                "attributes.gen_ai.usage.output_tokens": "10",
                "attributes.gen_ai.agent.a2a.response": {
                    "status": {"state": "TASK_STATE_WORKING"}
                },
            },
        )

    root = _run(
        run_id="root",
        name="night · pure",
        run_type="chain",
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        cached=None,
        metadata={
            "kind": None,
            "stage": None,
            "protocol": "pure",
            "negotiated": "true",
            "rounds": "1",
            "runId": "run-1",
        },
    )
    runs = [
        root,
        server_run("send_1", "2026-12-22T10:00:03.000Z", "2026-12-22T10:00:05.000Z", 1000),
        server_run("send_2", "2026-12-22T10:00:06.000Z", "2026-12-22T10:00:09.000Z", 2000),
    ]
    monkeypatch.setattr(LangSmithClient, "fetch_trace_runs", lambda self, trace_id: runs)

    metrics = export_metrics(_config(), TRACE, run_id="run-1")["metrics"]

    assert metrics["protocol"] == "pure"
    assert metrics["tokens"]["bySide"]["server"] == {
        "input": 3000,
        "cachedInput": 0,
        "output": 20,
        "total": 3020,
    }
    assert metrics["tokens"]["bySide"]["client"] == {
        "input": 0,
        "cachedInput": 0,
        "output": 0,
        "total": 0,
    }
    assert metrics["negotiation"]["latencyMs"] == 5000
    assert metrics["negotiation"]["latencySource"] == "pure:sum(SendMessage durations)"


def test_run_row_resolves_the_direct_parent_from_ancestors() -> None:
    row = _run_row(_run(parent_ids=["root", "phase", "parent"]), TRACE)
    assert row["parentObservationId"] == "parent"


def test_run_row_merges_top_level_metadata_and_derives_parent_and_trace_from_dotted_order() -> None:
    parent = "22222222-2222-2222-2222-222222222222"
    dotted = (
        f"20261222T100000000000Z{TRACE.replace('-', '')}."
        f"20261222T100001000000Z{parent.replace('-', '')}."
        f"20261222T100002000000Z{RUN.replace('-', '')}"
    )
    run = _run(metadata={"runId": "run-1"})
    run.pop("extra")
    run["metadata"] = {"kind": "llm", "runId": "run-1", "side": "client", "stage": "client_decision_agent"}
    run["parent_run_ids"] = []
    run["trace_id"] = None
    run["dotted_order"] = dotted

    row = _run_row(run, TRACE)

    assert row["metadata"]["runId"] == "run-1"
    assert row["metadata"]["side"] == "client"
    assert row["parentObservationId"] == parent
    assert row["isRootObservation"] is False
    assert row["traceId"] == TRACE


def test_run_row_reads_the_legacy_v1_parent_run_id() -> None:
    run = _run()
    run.pop("parent_run_ids")
    run["parent_run_id"] = "parent-1"

    row = _run_row(run, TRACE)

    assert row["parentObservationId"] == "parent-1"
    assert row["isRootObservation"] is False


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
