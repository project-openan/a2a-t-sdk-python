"""Contract tests of the single-run evidence package.

The package is read at incident time: it must show what crossed the wire, what the client model was
asked and answered (including a retry in the same round), and which fact stopped the run. These
tests pin the document shape, the source fallbacks and the guarantees that make it safe to hand to
the restricted zone: read-only, redacted, bounded and repeatable.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette

from console.chat.evidence import (
    EVIDENCE_SCHEMA,
    EvidenceOptions,
    build_evidence_document,
    parse_evidence_options,
    render_evidence_json,
    render_evidence_text,
)
from console.chat.routes import build_run_routes
from infra.build_info import read_git_commit
from ossagent.run.manager import HANDED_OVER
from ossagent.store.adapters.sqlite import SqliteClientStore
from ossagent.store.ports import (
    NEGOTIATION_DIRECTION_INBOUND,
    ClientRunRecord,
    NegotiationEventRecord,
)

RUN_ID = "38c7835693eb4aa2b91c2acb99b455bb"
SESSION_ID = f"ran-client-{RUN_ID}-ab191314-53db-4e0f-a621-6d8f0aa015da"


def _options(**overrides: object) -> EvidenceOptions:
    """Return evidence options with one or two fields overridden."""
    values: dict[str, object] = {}
    values.update(overrides)
    return EvidenceOptions(**values)  # type: ignore[arg-type]


async def _seed_run(
    db_path: Path,
    *,
    run_id: str = RUN_ID,
    source: Mapping[str, object] | None = None,
    status: str = "finished",
    final_state: str | None = "task_completed",
    error: str | None = None,
    protocol: str = "pure",
    transport: str = "webhook",
    discovery: str = "ems",
    transcript_json: str | None = None,
    server_task_id: str | None = None,
    created_at: str = "2026-12-08T08:41:44.891Z",
    finished_at: str | None = "2026-12-08T08:42:17.651Z",
) -> None:
    """Persist one run row with the default test metadata."""
    store = SqliteClientStore(db_path)
    await store.create_run(
        ClientRunRecord(
            run_id=run_id,
            conversation_id=f"conv-{run_id}",
            scenario="night",
            mode="auto",
            transport=transport,
            discovery=discovery,
            protocol=protocol,
            user_request="Keep the outage duration while maximizing the rate.",
            status=status,
            final_state=final_state,
            error=error,
            source={
                "kind": "tester",
                "batchId": "batch-1",
                "caseId": 27,
                "caseName": "Requested outage guaranteed rate may be high",
                **(dict(source) if source else {}),
            },
            transcript_json=transcript_json,
            server_task_id=server_task_id,
            created_at=created_at,
            updated_at=finished_at or created_at,
            finished_at=finished_at,
        )
    )


async def _add_negotiation_event(
    db_path: Path,
    *,
    event_id: str,
    seq: int,
    direction: str,
    actor: str,
    kind: str = "information",
    round_number: int = 1,
    performative: str = "PROPOSE",
    content: Mapping[str, object] | None = None,
    decision_action: str | None = None,
    rationale: str | None = None,
    created_at: str = "2026-12-08T08:41:58.397Z",
    run_id: str = RUN_ID,
) -> None:
    """Persist one negotiation event."""
    store = SqliteClientStore(db_path)
    await store.record_negotiation_event(
        NegotiationEventRecord(
            event_id=event_id,
            run_id=run_id,
            seq=seq,
            direction=direction,
            actor=actor,
            kind=kind,
            round=round_number,
            performative=performative,
            content=dict(content or {}),
            decision_action=decision_action,
            rationale=rationale,
            created_at=created_at,
            protocol="pure",
        )
    )


def _create_adk_tables(db_path: Path) -> None:
    """Create the ADK decision-session tables the audit reader consumes."""
    with sqlite3.connect(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                app_name TEXT NOT NULL,
                user_id TEXT NOT NULL,
                id TEXT NOT NULL,
                state TEXT NOT NULL,
                create_time REAL NOT NULL,
                update_time REAL NOT NULL,
                PRIMARY KEY (app_name, user_id, id)
            );
            CREATE TABLE IF NOT EXISTS events (
                id TEXT NOT NULL,
                app_name TEXT NOT NULL,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                invocation_id TEXT NOT NULL,
                timestamp REAL NOT NULL,
                event_data TEXT NOT NULL,
                PRIMARY KEY (app_name, user_id, session_id, id)
            );
            """
        )


def _add_adk_event(
    db_path: Path,
    *,
    event_id: str,
    author: str,
    invocation_id: str,
    parts: list[dict[str, object]],
    timestamp: float,
    usage: Mapping[str, object] | None = None,
    model_version: str | None = None,
    session_id: str = SESSION_ID,
) -> None:
    """Insert one ADK event row."""
    data: dict[str, object] = {
        "id": event_id,
        "author": author,
        "invocation_id": invocation_id,
        "timestamp": timestamp,
        "content": {
            "role": "user" if author == "user" else "model",
            "parts": parts,
        },
    }
    if usage is not None:
        data["usage_metadata"] = dict(usage)
    if model_version is not None:
        data["model_version"] = model_version
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            "INSERT INTO events (id, app_name, user_id, session_id, invocation_id, timestamp, event_data) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                "ran_energy_client",
                "ran-energy-client",
                session_id,
                invocation_id,
                timestamp,
                json.dumps(data, ensure_ascii=False),
            ),
        )


def _write_wire(runs_dir: Path, records: list[dict[str, object]], run_id: str = RUN_ID) -> None:
    """Write one run's wire.jsonl."""
    directory = runs_dir / run_id
    directory.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(record, ensure_ascii=False) for record in records]
    (directory / "wire.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_transcript(path: Path, document: Mapping[str, object]) -> Path:
    """Write one transcript JSON and return its path."""
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    return path


def _base_transcript(
    *,
    events: list[dict[str, object]] | None = None,
    run_mode: str = "create",
    system_instruction: str | None = None,
) -> dict[str, object]:
    """Build a minimal transcript document with the model label and decision basis."""
    transcript_events: list[dict[str, object]] = [
        {
            "seq": 1,
            "kind": "run_started",
            "summary": "Run started",
            "detail": {"modelLabel": "live (qwen3.8-27b)"},
        },
        {
            "seq": 2,
            "kind": "decision_basis_recorded",
            "summary": "Client decision basis",
            "detail": {
                "principlesVersion": "2026-12-07.1",
                "principlesSha256": "abc123",
                "principles": "Shared principles body.",
                "clientConditions": "The maximum guaranteed rate is 10Mbps.",
            },
        },
    ]
    if system_instruction is not None:
        transcript_events.append(
            {
                "seq": 3,
                "kind": "llm",
                "summary": "LLM call · client_decision_agent",
                "detail": {
                    "request": {
                        "model": "openai/qwen3.8-27b",
                        "contents": [
                            {
                                "role": "user",
                                "parts": [{"text": "Answer the following standard-A2A negotiation question.\nRound: 1 of 3\nProposal content:\nProvide the rate."}],
                            }
                        ],
                        "systemInstruction": system_instruction,
                    },
                    "response": {
                        "text": "We need the rate. "
                        '{"action": "accept", "filled_params": {"guaranteedThroughputTarget": "{08:00-12:00,10Mbps}"}}',
                        "content": {
                            "parts": [
                                {"text": "We need the rate.", "thought": True},
                                {"text": '{"action": "accept", "filled_params": {"guaranteedThroughputTarget": "{08:00-12:00,10Mbps}"}}'},
                            ]
                        },
                        "usage": {"prompt": 10, "completion": 5, "total": 15, "reasoning": 0, "cached": 0},
                        "modelVersion": "qwen3.8-27b",
                    },
                },
            }
        )
    transcript_events.extend(events or [])
    return {
        "scenario": "night",
        "language": "en",
        "modelMode": "live",
        "mode": "auto",
        "transport": "webhook",
        "traceId": "trace-1",
        "startedAt": "2026-12-08T08:41:44.891Z",
        "finishedAt": "2026-12-08T08:42:17.651Z",
        "finalState": "task_completed",
        "error": None,
        "source": {"kind": "tester"},
        "runMode": run_mode,
        "targetTaskId": None,
        "events": transcript_events,
        "decisions": [],
    }


async def _build(
    tmp_path: Path,
    db_path: Path,
    *,
    run_id: str = RUN_ID,
    transcript: Mapping[str, object] | None = None,
    options: EvidenceOptions | None = None,
    live: Mapping[str, object] | None = None,
) -> dict[str, object] | None:
    """Build one evidence document against the test directories."""
    path = None
    if transcript is not None:
        path = _write_transcript(tmp_path / "transcript.json", transcript)
    if db_path.exists() and transcript is not None:
        store = SqliteClientStore(db_path)
        await store.update_run(run_id, transcript_json=str(path))
    return build_evidence_document(
        run_id=run_id,
        runs_dir=tmp_path,
        client_db_path=str(db_path) if db_path.exists() else None,
        live=live,
        options=options or EvidenceOptions(),
    )


async def test_evidence_metadata_comes_from_the_persisted_run(tmp_path: Path) -> None:
    """The header names the run, batch, case, protocol and the frozen model and principles."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    document = await _build(tmp_path, db_path, transcript=_base_transcript())

    assert document is not None
    run = document["run"]
    assert document["schema"] == EVIDENCE_SCHEMA
    assert run["runId"] == RUN_ID
    assert run["batchId"] == "batch-1"
    assert run["caseId"] == 27
    assert run["protocol"] == "pure"
    assert run["runMode"] == "create"
    assert run["model"] == "live (qwen3.8-27b)"
    assert run["principlesVersion"] == "2026-12-07.1"
    assert run["principlesSha256"] == "abc123"
    assert run["gitCommit"]


async def test_evidence_timeline_reads_both_directions_and_task_state(tmp_path: Path) -> None:
    """The core timeline is wire-first: outbound text and inbound state + question."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    _write_wire(
        tmp_path,
        [
            {
                "ts": "2026-12-08T08:41:45.487Z",
                "dir": "out",
                "method": "POST",
                "url": "http://ems/message:send",
                "body": {"message": {"parts": [{"text": "Original operator request."}]}},
            },
            {
                "ts": "2026-12-08T08:41:58.394Z",
                "dir": "in",
                "method": "POST",
                "url": "http://ems/message:send",
                "status": 200,
                "body": {
                    "task": {
                        "status": {
                            "state": "TASK_STATE_INPUT_REQUIRED",
                            "message": {"parts": [{"text": "Provide the guaranteed throughput target."}]},
                        }
                    }
                },
            },
        ],
    )
    document = await _build(tmp_path, db_path, transcript=_base_transcript())

    assert document is not None
    timeline = document["timeline"]
    assert [entry["direction"] for entry in timeline] == ["client->server", "server->client"]
    assert timeline[0]["text"] == "Original operator request."
    assert timeline[1]["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert timeline[1]["text"] == "Provide the guaranteed throughput target."
    assert all(entry["inWire"] for entry in timeline)


async def test_evidence_includes_client_model_call_with_usage_and_round(tmp_path: Path) -> None:
    """The client model section keeps the exact prompt, answer JSON and token usage."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    _create_adk_tables(db_path)
    _add_adk_event(
        db_path,
        event_id="evt-user",
        author="user",
        invocation_id="inv-1",
        timestamp=100.0,
        parts=[{"text": "Answer the following standard-A2A negotiation question.\nRound: 1 of 3\nProposal content:\nProvide the rate."}],
    )
    _add_adk_event(
        db_path,
        event_id="evt-model",
        author="ran_energy_negotiation_decision",
        invocation_id="inv-1",
        timestamp=102.5,
        parts=[
            {"text": "The rate is 10Mbps.", "thought": True},
            {"text": '{"action": "accept", "filled_params": {"guaranteedThroughputTarget": "{08:00-12:00,10Mbps}"}}'},
        ],
        usage={
            "prompt_token_count": 3068,
            "candidates_token_count": 344,
            "thoughts_token_count": 240,
            "total_token_count": 3412,
            "cached_content_token_count": 3072,
        },
        model_version="qwen3.8-27b",
    )
    document = await _build(tmp_path, db_path, transcript=_base_transcript())

    assert document is not None
    calls = document["clientModelCalls"]
    assert len(calls) == 1
    call = calls[0]
    assert call["round"] == 1
    assert call["invocationId"] == "inv-1"
    assert "Round: 1 of 3" in call["prompt"]
    assert call["answer"].startswith('{"action": "accept"')
    assert call["thoughts"] == ["The rate is 10Mbps."]
    assert call["usage"]["promptTokens"] == 3068
    assert call["usage"]["cachedTokens"] == 3072
    assert call["modelVersion"] == "qwen3.8-27b"


async def test_evidence_transcript_fallback_keeps_thoughts_out_of_the_answer(
    tmp_path: Path,
) -> None:
    """Without the ADK table, the llm trace fallback still separates thought from answer."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    document = await _build(
        tmp_path,
        db_path,
        transcript=_base_transcript(system_instruction="SYSTEM"),
    )

    assert document is not None
    call = document["clientModelCalls"][0]
    assert call["source"] == "transcript"
    assert call["answer"].startswith('{"action": "accept"')
    assert "We need the rate." not in call["answer"]
    assert call["thoughts"] == ["We need the rate."]


async def test_evidence_marks_a_second_call_in_the_same_round_and_its_reason(tmp_path: Path) -> None:
    """A self-contradicting retry stays visible as call 2 with the reask reason."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    _create_adk_tables(db_path)
    for index, (invocation, answer) in enumerate(
        [("inv-1", '{"action": "accept", "filled_params": {"region": "Mars"}}'),
         ("inv-2", '{"action": "accept", "filled_params": {"region": "A2ATestRegion"}}')],
        start=1,
    ):
        _add_adk_event(
            db_path,
            event_id=f"user-{index}",
            author="user",
            invocation_id=invocation,
            timestamp=float(index * 10),
            parts=[{"text": "Answer the following standard-A2A negotiation question.\nRound: 1 of 3\nProposal content:\nProvide the region."}],
        )
        _add_adk_event(
            db_path,
            event_id=f"model-{index}",
            author="ran_energy_negotiation_decision",
            invocation_id=invocation,
            timestamp=float(index * 10 + 1),
            parts=[{"text": answer}],
        )
    transcript = _base_transcript(
        events=[
            {
                "seq": 10,
                "kind": "decision_reask",
                "summary": "Decision ungrounded; asking the model again",
                "round": 1,
                "detail": {"reason": "the model supplied a value no source states"},
            }
        ]
    )
    document = await _build(tmp_path, db_path, transcript=transcript)

    assert document is not None
    calls = document["clientModelCalls"]
    assert [call["callIndexInRound"] for call in calls] == [1, 2]
    assert calls[1]["reason"].startswith("decision_reask:")


async def test_evidence_outputs_key_transcript_events_verbatim(tmp_path: Path) -> None:
    """The transcript section is filtered by kind but never paraphrases the detail."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    detail = {"reason": "the vendor repeated the question", "question": "Q", "answer": "A"}
    transcript = _base_transcript(
        events=[
            {
                "seq": 20,
                "kind": "answer_repeated",
                "summary": "Pure A2A answer repeated; stopped before sending it again",
                "round": 2,
                "detail": detail,
            }
        ]
    )
    document = await _build(tmp_path, db_path, transcript=transcript)

    assert document is not None
    repeated = [event for event in document["transcriptEvents"] if event["kind"] == "answer_repeated"]
    assert len(repeated) == 1
    assert repeated[0]["detail"] == detail
    assert repeated[0]["round"] == 2


async def test_evidence_distinguishes_no_negotiation_from_unreadable_store(tmp_path: Path) -> None:
    """An empty negotiation table is a fact, not a fetch failure."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    document = await _build(tmp_path, db_path, transcript=_base_transcript())

    assert document is not None
    assert document["sources"]["negotiationEvents"] == {"available": True, "count": 0}
    assert any(item["code"] == "no_negotiation_events" for item in document["observations"])

    _write_wire(
        tmp_path,
        [
            {
                "ts": "2026-12-08T08:41:45.487Z",
                "dir": "out",
                "body": {"message": {"parts": [{"text": "Request"}]}},
            }
        ],
    )
    degraded = build_evidence_document(
        run_id=RUN_ID,
        runs_dir=tmp_path,
        client_db_path=None,
        live=None,
        options=EvidenceOptions(),
    )
    assert degraded is not None
    assert degraded["sources"]["negotiationEvents"]["available"] is False
    assert not any(item["code"] == "no_negotiation_events" for item in degraded["observations"])


async def test_evidence_reports_a_missing_negotiation_table_as_a_source_failure(
    tmp_path: Path,
) -> None:
    """A broken negotiation table is a fetch failure, never "this run did not negotiate"."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    with sqlite3.connect(db_path) as connection:
        connection.execute("DROP TABLE negotiation_events")
    document = await _build(tmp_path, db_path, transcript=_base_transcript())

    assert document is not None
    source = document["sources"]["negotiationEvents"]
    assert source["available"] is False
    assert "not present" in source["reason"]
    assert not any(item["code"] == "no_negotiation_events" for item in document["observations"])


async def test_evidence_does_not_invent_a_question_from_a_state_only_transcript_event(
    tmp_path: Path,
) -> None:
    """A status event whose summary is only TASK_STATE_* is not a second question."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    _write_wire(
        tmp_path,
        [
            {
                "ts": "2026-12-06T03:48:01.929Z",
                "dir": "in",
                "body": {"task": {"status": {"state": "TASK_STATE_SUBMITTED"}}},
            }
        ],
    )
    transcript = _base_transcript(
        events=[
            {
                "seq": 40,
                "kind": "status",
                "direction": "server->client",
                "state": "TASK_STATE_SUBMITTED",
                "summary": "TASK_STATE_SUBMITTED",
            }
        ]
    )
    document = await _build(tmp_path, db_path, transcript=transcript)

    assert document is not None
    inbound = [entry for entry in document["timeline"] if entry["direction"] == "server->client"]
    assert len(inbound) == 1
    assert inbound[0]["inWire"] is True
    assert inbound[0]["text"] == ""
    assert not any(item["code"] == "webhook_push_supplemented" for item in document["observations"])


async def test_evidence_supplements_a_webhook_input_required_missing_from_wire(tmp_path: Path) -> None:
    """A push absent from wire is recovered from negotiation events and labelled."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    await _add_negotiation_event(
        db_path,
        event_id="evt-in",
        seq=1,
        direction=NEGOTIATION_DIRECTION_INBOUND,
        actor="server",
        content={"content": "Guaranteed throughput target by site is missing."},
        created_at="2026-12-08T08:41:58.397Z",
    )
    _write_wire(
        tmp_path,
        [
            {
                "ts": "2026-12-08T08:41:45.487Z",
                "dir": "out",
                "body": {"message": {"parts": [{"text": "Request"}]}},
            }
        ],
    )
    document = await _build(tmp_path, db_path, transcript=_base_transcript())

    assert document is not None
    inbound = [entry for entry in document["timeline"] if entry["direction"] == "server->client"]
    assert len(inbound) == 1
    assert inbound[0]["source"] == "negotiation_events"
    assert inbound[0]["inWire"] is False
    assert inbound[0]["text"] == "Guaranteed throughput target by site is missing."
    assert any(item["code"] == "webhook_push_supplemented" for item in document["observations"])


async def test_evidence_redacts_credentials_but_keeps_usage_token_counts(tmp_path: Path) -> None:
    """Secrets are always masked; token counts are evidence and must survive."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    _create_adk_tables(db_path)
    _add_adk_event(
        db_path,
        event_id="model-1",
        author="ran_energy_negotiation_decision",
        invocation_id="inv-1",
        timestamp=1.0,
        parts=[{"text": "answer"}],
        usage={"prompt_token_count": 10, "candidates_token_count": 2, "total_token_count": 12},
    )
    _write_wire(
        tmp_path,
        [
            {
                "ts": "2026-12-08T08:41:45.487Z",
                "dir": "out",
                "headers": {
                    "Authorization": "Bearer super-secret",
                    "X-Auth-Token": "raw-token",
                    "X-Trace": "keep-me",
                },
                "body": {"api_key": "k-123", "message": {"parts": [{"text": "Request"}]}, "token_count": 3},
            }
        ],
    )
    transcript = _base_transcript(
        events=[
            {
                "seq": 30,
                "kind": "decision_basis_recorded",
                "summary": "Client decision basis",
                "detail": {
                    "clientConditions": "",
                    "password": "p",
                    "prompt_token_count": 7,
                    "accessToken": "camel-secret",
                    "token": "raw2",
                    "token_count": 3,
                },
            }
        ]
    )
    document = await _build(tmp_path, db_path, transcript=transcript)

    assert document is not None
    payload = render_evidence_json(document)
    assert "super-secret" not in payload
    assert "raw-token" not in payload
    assert "k-123" not in payload
    assert "camel-secret" not in payload
    assert "raw2" not in payload
    assert "keep-me" in payload
    assert '"prompt_token_count":7' in payload
    assert '"token_count":3' in payload
    assert document["clientModelCalls"][0]["usage"]["promptTokens"] == 10


async def test_evidence_reports_the_yellow_zone_facts(tmp_path: Path) -> None:
    """The package names the four facts the restricted zone looks for by hand."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    _create_adk_tables(db_path)
    for index in (1, 2):
        _add_adk_event(
            db_path,
            event_id=f"user-{index}",
            author="user",
            invocation_id=f"inv-{index}",
            timestamp=float(index * 10),
            parts=[{"text": "Round: 1 of 3\nQuestion"}],
        )
        _add_adk_event(
            db_path,
            event_id=f"model-{index}",
            author="ran_energy_negotiation_decision",
            invocation_id=f"inv-{index}",
            timestamp=float(index * 10 + 1),
            parts=[{"text": '{"action": "counter"}'}],
        )
    await _add_negotiation_event(
        db_path,
        event_id="evt-counter",
        seq=2,
        direction="outbound",
        actor="client",
        performative="PROPOSE",
        decision_action="counter",
        content={"action": "counter", "rationale": "no sendable text"},
        rationale="no sendable text",
    )
    _write_wire(
        tmp_path,
        [
            {
                "ts": "2026-12-07T09:45:38Z",
                "dir": "out",
                "body": {"message": {"parts": [{"text": "None"}]}},
            },
            {
                "ts": "2026-12-07T09:45:39Z",
                "dir": "out",
                "body": {"message": {"parts": [{"text": "Reject: cannot ground the rate"}]}},
            },
            {
                "ts": "2026-12-07T09:45:40Z",
                "dir": "in",
                "body": {"task": {"status": {"state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": []}}}},
            },
        ],
    )
    transcript = _base_transcript()
    for event in transcript["events"]:
        if event.get("kind") == "decision_basis_recorded":
            event["detail"]["clientConditions"] = ""
    document = await _build(tmp_path, db_path, transcript=transcript)

    assert document is not None
    codes = {item["code"] for item in document["observations"]}
    assert {
        "outbound_literal_none",
        "reject_prefixed_text",
        "inbound_input_required_empty_parts",
        "counter_without_sendable_content",
        "multiple_model_calls_in_round",
        "decision_basis_client_conditions_empty",
    } <= codes


async def test_evidence_reports_a_planned_step_retry_or_guard(tmp_path: Path) -> None:
    """A model reject that the client continued is a fact, not a silent counter."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    transcript = _base_transcript(
        events=[
            {
                "seq": 10,
                "kind": "decision_annotated",
                "summary": "Pure A2A reply carries grounding annotations",
                "detail": {
                    "notes": ["planned-step retry: model corrected after the retry"],
                    "question": "Not feasible, please confirm",
                    "answer": "Lower the guaranteed throughput target to 5Mbps during the outage.",
                },
            },
            {
                "seq": 11,
                "kind": "decision_annotated",
                "summary": "Pure A2A reply carries grounding annotations",
                "detail": {
                    "notes": [
                        "planned-step retry: model still rejected; sent the deterministic step: "
                        "Lower the guaranteed throughput target to 5Mbps during the outage."
                    ],
                    "question": "Not feasible, please confirm",
                    "answer": "Lower the guaranteed throughput target to 5Mbps during the outage.",
                },
            },
            {
                "seq": 12,
                "kind": "decision_annotated",
                "summary": "Pure A2A reply carries grounding annotations",
                "detail": {
                    "notes": [
                        "planned-step guard disabled: a step remains: Lower the guaranteed "
                        "throughput target to 5Mbps during the outage."
                    ],
                    "question": "Not feasible, please confirm",
                    "answer": "Reject: no lower rate is acceptable.",
                },
            },
        ]
    )
    document = await _build(tmp_path, db_path, transcript=transcript)

    assert document is not None
    codes = {item["code"] for item in document["observations"]}
    assert {
        "planned_step_retry_succeeded",
        "planned_step_enforced",
        "reject_with_step_available",
    } <= codes


async def test_evidence_reports_placeholder_repeat_and_target_correction_guards(
    tmp_path: Path,
) -> None:
    """The new pure guards must be distinguishable from a model that corrected itself."""
    case_plan = "Lower the guaranteed throughput target to 5Mbps during the outage."
    case_target = (
        "Set the guaranteed throughput targets: 08:00-12:00→10Mbps,12:00-18:00→5Mbps."
    )
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    transcript = _base_transcript(
        events=[
            {
                "seq": 20,
                "kind": "decision_annotated",
                "summary": "Pure A2A reply carries grounding annotations",
                "detail": {
                    "notes": ["placeholder retry: model corrected after the retry"],
                    "question": "Not feasible, please confirm",
                    "answer": case_plan,
                },
            },
            {
                "seq": 21,
                "kind": "decision_annotated",
                "summary": "Pure A2A reply carries grounding annotations",
                "detail": {
                    "notes": [
                        "placeholder retry: model still returned no usable answer; sent the "
                        f"deterministic step: {case_plan}"
                    ],
                    "question": "Not feasible, please confirm",
                    "answer": case_plan,
                },
            },
            {
                "seq": 22,
                "kind": "decision_annotated",
                "summary": "Pure A2A reply carries grounding annotations",
                "detail": {
                    "notes": ["concession progress guard: retry corrected the answer"],
                    "question": "Not feasible, please confirm",
                    "answer": case_plan,
                },
            },
            {
                "seq": 23,
                "kind": "decision_annotated",
                "summary": "Pure A2A reply carries grounding annotations",
                "detail": {
                    "notes": [
                        "concession progress guard: model still did not advance; sent the "
                        f"deterministic step: {case_plan}"
                    ],
                    "question": "Not feasible, please confirm",
                    "answer": case_plan,
                },
            },
            {
                "seq": 24,
                "kind": "decision_annotated",
                "summary": "Pure A2A reply carries grounding annotations",
                "detail": {
                    "notes": ["target-correction retry: model corrected after the retry"],
                    "question": "Overlapping time periods in the rate guarantee target",
                    "answer": case_target,
                },
            },
            {
                "seq": 25,
                "kind": "decision_annotated",
                "summary": "Pure A2A reply carries grounding annotations",
                "detail": {
                    "notes": [
                        "target-correction retry: model still rejected; sent the deterministic "
                        f"correction: {case_target}"
                    ],
                    "question": "Overlapping time periods in the rate guarantee target",
                    "answer": case_target,
                },
            },
        ]
    )
    document = await _build(tmp_path, db_path, transcript=transcript)

    assert document is not None
    codes = {item["code"] for item in document["observations"]}
    assert {
        "placeholder_retry_succeeded",
        "placeholder_enforced",
        "repeated_answer_retry_succeeded",
        "repeated_answer_enforced",
        "target_correction_retry_succeeded",
        "target_correction_enforced",
    } <= codes


async def test_evidence_reports_client_conditions_empty_as_a_fact(tmp_path: Path) -> None:
    """The report's key question (was the condition basis empty?) is answerable from the trace."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    transcript = _base_transcript()
    for event in transcript["events"]:
        if event.get("kind") == "decision_basis_recorded":
            event["detail"]["clientConditions"] = ""
    document = await _build(tmp_path, db_path, transcript=transcript)

    assert document is not None
    facts = [item for item in document["observations"] if item["code"] == "decision_basis_client_conditions_empty"]
    assert len(facts) == 1


async def test_evidence_reports_client_conditions_present_as_a_fact(tmp_path: Path) -> None:
    """A run told the conditions must say so, not only report the empty case (report C)."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    document = await _build(tmp_path, db_path, transcript=_base_transcript())

    assert document is not None
    codes = {item["code"] for item in document["observations"]}
    assert "decision_basis_client_conditions_present" in codes
    assert "decision_basis_client_conditions_empty" not in codes


async def test_evidence_marks_the_baseline_run_role(tmp_path: Path) -> None:
    """A paired Create baseline must not read as a mysterious no-negotiation run (report H3)."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path, source={"channel": "tester-baseline-pure"})
    document = await _build(tmp_path, db_path, transcript=_base_transcript())

    assert document is not None
    assert document["run"]["runRole"] == "baseline"


async def test_evidence_marks_a_blocked_followup_run_role(tmp_path: Path) -> None:
    """A replacement request is a follow-up of the run's own gate, not a second case."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path, source={"requestRole": "blocked_followup"})
    document = await _build(tmp_path, db_path, transcript=_base_transcript())

    assert document is not None
    assert document["run"]["runRole"] == "blocked_followup"


async def test_evidence_includes_full_prompt_only_on_request_and_deduplicates(
    tmp_path: Path,
) -> None:
    """The system instruction is omitted by default and one copy is kept when requested."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    prompt = "SYSTEM-INSTRUCTION " * 50
    transcript = _base_transcript(system_instruction=prompt)
    transcript["events"].append(
        {
            "seq": 4,
            "kind": "llm",
            "summary": "LLM call · client_decision_agent",
            "detail": {
                "request": {
                    "model": "openai/qwen3.8-27b",
                    "contents": [{"role": "user", "parts": [{"text": "Round: 2 of 3\nQ2"}]}],
                    "systemInstruction": prompt,
                },
                "response": {"text": "A2", "content": {"parts": [{"text": "A2"}]}, "usage": {}},
            },
        }
    )
    default_document = await _build(tmp_path, db_path, transcript=transcript)
    assert default_document is not None
    assert default_document["promptAppendix"]["included"] is False
    assert "SYSTEM-INSTRUCTION" not in render_evidence_text(default_document)

    full_document = await _build(
        tmp_path,
        db_path,
        transcript=transcript,
        options=EvidenceOptions(include_full_prompt=True),
    )
    assert full_document is not None
    appendix = full_document["promptAppendix"]
    assert appendix["included"] is True
    assert appendix["copies"] == 2
    assert appendix["text"] == prompt
    assert render_evidence_text(full_document).count("SYSTEM-INSTRUCTION") == 50


async def test_evidence_truncation_drops_prompt_then_thoughts_then_old_rounds(
    tmp_path: Path,
) -> None:
    """When over budget the document stays valid, bounded and says what it dropped."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    prompt = "P" * 12_000
    transcript = _base_transcript(system_instruction=prompt)
    for index in range(1, 5):
        transcript["events"].append(
            {
                "seq": 100 + index,
                "kind": "llm",
                "summary": f"LLM call {index}",
                "detail": {
                    "request": {
                        "model": "openai/qwen3.8-27b",
                        "contents": [{"role": "user", "parts": [{"text": f"Round: {index} of 5\nQuestion {index} " + "Q" * 3000}]}],
                        "systemInstruction": prompt,
                    },
                    "response": {
                        "text": '{"action": "accept"}',
                        "content": {"parts": [{"text": "Thought " + "T" * 3000, "thought": True}, {"text": '{"action": "accept"}'}]},
                        "usage": {},
                    },
                },
            }
        )
    document = await _build(
        tmp_path,
        db_path,
        transcript=transcript,
        options=EvidenceOptions(max_chars=4_000, include_full_prompt=True),
    )

    assert document is not None
    assert document["truncation"]["applied"] is True
    dropped = document["truncation"]["dropped"]
    assert any("system instruction" in item for item in dropped)
    assert any("thoughts" in item for item in dropped)
    assert any("round" in item for item in dropped)
    text = render_evidence_text(document)
    assert len(text) <= 4_000
    payload = json.loads(render_evidence_json(document))
    assert len(render_evidence_json(document)) <= 4_000
    assert payload["truncation"]["applied"] is True


async def test_evidence_says_when_a_full_body_was_dropped_with_the_excerpt(
    tmp_path: Path,
) -> None:
    """An excerpt never points at an Appendix A that the budget forced out."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    _write_wire(
        tmp_path,
        [
            {
                "ts": "2026-12-08T08:41:45.487Z",
                "dir": "out",
                "body": {"message": {"parts": [{"text": "X" * 2_000}]}},
            }
        ],
    )
    document = await _build(
        tmp_path,
        db_path,
        transcript=_base_transcript(),
        options=EvidenceOptions(max_chars=2_500),
    )

    assert document is not None
    entry = document["timeline"][0]
    assert entry["excerpted"] is True
    assert document["appendixA"] == []
    assert "full text dropped to fit maxChars" in render_evidence_text(document)


async def test_evidence_stays_bounded_even_at_a_tiny_budget(tmp_path: Path) -> None:
    """A tiny maxChars still returns bounded text and valid JSON, with a clear note."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    transcript = _base_transcript(system_instruction="S" * 5_000)
    for output_format, suffix in (("text", "txt"), ("json", "json")):
        document = await _build(
            tmp_path,
            db_path,
            transcript=transcript,
            options=EvidenceOptions(
                max_chars=600, include_full_prompt=True, output_format=output_format
            ),
        )
        assert document is not None
        if output_format == "json":
            rendered = render_evidence_json(document)
            json.loads(rendered)
        else:
            rendered = render_evidence_text(document)
        assert len(rendered) <= 600, (output_format, len(rendered))
        assert document["truncation"]["applied"] is True
        assert document["truncation"]["notes"]


async def test_evidence_json_and_text_share_one_document(tmp_path: Path) -> None:
    """JSON is the canonical document; text is a rendering of the same facts."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    transcript = _base_transcript()
    document = await _build(
        tmp_path, db_path, transcript=transcript, options=EvidenceOptions(output_format="json")
    )

    assert document is not None
    payload = json.loads(render_evidence_json(document))
    assert payload["schema"] == EVIDENCE_SCHEMA
    text = render_evidence_text(document)
    for heading in (
        "## 1. Metadata",
        "## 2. Core interaction timeline",
        "## 3. Negotiation events",
        "## 4. Client model calls",
        "## 5. Key transcript events",
        "## 6. Observations",
    ):
        assert heading in text


async def test_evidence_names_the_handover_successor_best_effort(tmp_path: Path) -> None:
    """The stopped run says it was handed over and names the run that continued the Task."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(
        db_path,
        run_id="old-run",
        status="interrupted",
        final_state=None,
        error=HANDED_OVER,
        server_task_id="task-42",
        created_at="2026-12-07T09:30:27.617Z",
        finished_at="2026-12-07T09:30:56.000Z",
    )
    await _seed_run(
        db_path,
        run_id="new-run",
        status="finished",
        final_state="task_completed",
        server_task_id="task-42",
        created_at="2026-12-07T09:30:56.451Z",
        finished_at="2026-12-07T09:31:30.000Z",
    )
    transcript = _base_transcript(run_mode="modify")
    document = await _build(tmp_path, db_path, run_id="old-run", transcript=transcript)

    assert document is not None
    assert document["run"]["handedOver"] is True
    assert document["run"]["successorRunId"] == "new-run"
    assert any(item["code"] == "handed_over" for item in document["observations"])


async def test_evidence_marks_a_live_run_and_uses_its_snapshot(tmp_path: Path) -> None:
    """A stuck run is exactly what the yellow zone needs; it is labelled live, not rejected."""
    transcript = _base_transcript(run_mode="modify")
    _write_wire(
        tmp_path,
        [
            {
                "ts": "2026-12-08T08:41:45.487Z",
                "dir": "out",
                "body": {"message": {"parts": [{"text": "Live request"}]}},
            }
        ],
    )
    live = {
        "snapshot": {
            "runId": RUN_ID,
            "scenario": "night",
            "mode": "auto",
            "protocol": "pure",
            "transport": "webhook",
            "discovery": "ems",
            "status": "running",
            "finalState": None,
            "error": None,
            "runMode": "modify",
            "targetTaskId": "task-1",
            "source": {"kind": "tester", "batchId": "batch-1", "caseId": 27, "caseName": "Case 27"},
            "transcript": transcript,
        },
        "principlesVersion": "2026-12-07.1",
        "negotiationPrinciples": "Shared principles body.",
        "runMode": "modify",
    }
    document = build_evidence_document(
        run_id=RUN_ID,
        runs_dir=tmp_path,
        client_db_path=None,
        live=live,
        options=EvidenceOptions(),
    )

    assert document is not None
    assert document["run"]["live"] is True
    assert document["run"]["runMode"] == "modify"
    assert document["sources"]["run"]["origin"] == "live"
    assert document["timeline"][0]["text"] == "Live request"


def test_parse_evidence_options_defaults_and_validation() -> None:
    """The endpoint contract is explicit about default, cap and format."""
    options = parse_evidence_options({})
    assert options.max_chars == 60_000
    assert options.include_full_prompt is False
    assert options.include_observations is True
    assert options.output_format == "text"

    parsed = parse_evidence_options(
        {"maxChars": "30000", "includeFullPrompt": "true", "includeObservations": "false", "format": "json"}
    )
    assert parsed.max_chars == 30_000
    assert parsed.include_full_prompt is True
    assert parsed.include_observations is False
    assert parsed.output_format == "json"

    for bad in (
        {"maxChars": "0"},
        {"maxChars": "63001"},
        {"maxChars": "abc"},
        {"format": "xml"},
        {"includeFullPrompt": "maybe"},
    ):
        with pytest.raises(ValueError):
            parse_evidence_options(bad)


def test_read_git_commit_is_honest_outside_a_repository(tmp_path: Path) -> None:
    """A deployed copy without .git reports unknown instead of inventing a commit."""
    assert read_git_commit(tmp_path) == "unknown"


class _Manager:
    """Minimal run manager surface the evidence route reads."""

    def get(self, run_id: str) -> None:
        del run_id
        return None


def _evidence_app(tmp_path: Path, db_path: Path | None) -> Starlette:
    """Build a Starlette app containing only the run routes."""
    return Starlette(
        routes=build_run_routes(
            manager=_Manager(),  # type: ignore[arg-type]
            runs_dir=tmp_path,
            client_db_path=str(db_path) if db_path else None,
            finished_grace_seconds=0.0,
        )
    )


async def test_evidence_route_returns_a_named_download(tmp_path: Path) -> None:
    """The response is a downloadable text file, with no-store because it carries prompts."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    transcript = _base_transcript()
    path = _write_transcript(tmp_path / "transcript.json", transcript)
    store = SqliteClientStore(db_path)
    await store.update_run(RUN_ID, transcript_json=str(path))
    _write_wire(
        tmp_path,
        [{"ts": "2026-12-08T08:41:45.487Z", "dir": "out", "body": {"message": {"parts": [{"text": "Request"}]}}}],
    )
    app = _evidence_app(tmp_path, db_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(f"/api/runs/{RUN_ID}/evidence")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["content-disposition"] == f'attachment; filename="run-{RUN_ID[:8]}-evidence.txt"'
    assert response.headers["cache-control"] == "no-store"
    assert "# Run evidence" in response.text


async def test_evidence_route_supports_json_and_rejects_bad_parameters(tmp_path: Path) -> None:
    """format=json is machine-readable; a bad maxChars or format is a 400, not a silent clamp."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    app = _evidence_app(tmp_path, db_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        json_response = await client.get(f"/api/runs/{RUN_ID}/evidence?format=json")
        too_long = await client.get(f"/api/runs/{RUN_ID}/evidence?maxChars=999999")
        bad_format = await client.get(f"/api/runs/{RUN_ID}/evidence?format=xml")

    assert json_response.status_code == 200
    payload = json.loads(json_response.text)
    assert payload["schema"] == EVIDENCE_SCHEMA
    assert json_response.headers["content-disposition"].endswith('-evidence.json"')
    assert too_long.status_code == 400
    assert too_long.json()["code"] == "invalid_evidence_params"
    assert bad_format.status_code == 400


async def test_evidence_route_unknown_run_is_404(tmp_path: Path) -> None:
    """An unknown run is named, never silently rendered as an empty package."""
    app = _evidence_app(tmp_path, None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/runs/does-not-exist/evidence")

    assert response.status_code == 404
    assert response.json()["code"] == "unknown_run"


async def test_evidence_is_read_only(tmp_path: Path) -> None:
    """Building the package does not add rows or rewrite the wire/transcript files."""
    db_path = tmp_path / "client-state.sqlite3"
    await _seed_run(db_path)
    transcript = _base_transcript()
    path = _write_transcript(tmp_path / "transcript.json", transcript)
    store = SqliteClientStore(db_path)
    await store.update_run(RUN_ID, transcript_json=str(path))
    _write_wire(
        tmp_path,
        [{"ts": "2026-12-08T08:41:45.487Z", "dir": "out", "body": {"message": {"parts": [{"text": "Request"}]}}}],
    )

    db_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    wire_before = hashlib.sha256((tmp_path / RUN_ID / "wire.jsonl").read_bytes()).hexdigest()
    transcript_before = hashlib.sha256(path.read_bytes()).hexdigest()

    document = build_evidence_document(
        run_id=RUN_ID,
        runs_dir=tmp_path,
        client_db_path=str(db_path),
        live=None,
        options=EvidenceOptions(),
    )
    assert document is not None

    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_before
    assert hashlib.sha256((tmp_path / RUN_ID / "wire.jsonl").read_bytes()).hexdigest() == wire_before
    assert hashlib.sha256(path.read_bytes()).hexdigest() == transcript_before
