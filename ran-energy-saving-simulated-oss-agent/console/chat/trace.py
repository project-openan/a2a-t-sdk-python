"""Trace JSON and cross-process trace ingestion of the presentation page."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path

from ossagent.run import RunManager
from ossagent.store.adapters import read_client_run_detail
from infra.tracing.trace import (
    PHASE_TASK_MODIFY,
    PHASES,
    SCHEMA_VERSION,
)
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

_LOGGER = logging.getLogger("ran_energy_saving.console.chat.trace")

async def _persisted_trace(
    run_id: str,
    *,
    client_db_path: str | None,
) -> dict[str, object] | None:
    """Rebuild a trace document from the persisted run/transcript of a previous process.

    The client store keeps no separate trace file, but the transcript JSON persists every trace
    span as a timeline entry. The reconstruction is best effort: a run record without a readable
    transcript still returns an (empty) trace document rather than pretending it is unavailable.
    """
    if client_db_path is None:
        return None
    detail = await asyncio.to_thread(read_client_run_detail, client_db_path, run_id)
    if detail is None:
        return None
    transcript: dict[str, object] | None = None
    spans: list[dict[str, object]] = []
    transcript_path = detail.get("transcriptJson")
    if isinstance(transcript_path, str) and Path(transcript_path).is_file():
        try:
            text = await asyncio.to_thread(Path(transcript_path).read_text, encoding="utf-8")
            document = json.loads(text)
        except (OSError, ValueError):
            document = None
        if isinstance(document, dict):
            transcript = document
            events = document.get("events")
            if isinstance(events, list):
                spans = [
                    _span_from_transcript_event(event)
                    for event in events
                    if isinstance(event, dict) and event.get("entryType") == "trace"
                ]
    return {
        "schemaVersion": SCHEMA_VERSION,
        "runId": run_id,
        "scenario": detail.get("scenario"),
        "status": detail.get("status"),
        "spans": sorted(spans, key=_span_seq),
        "transcript": transcript,
        "persisted": True,
    }


async def run_trace_json(
    request: Request,
    *,
    manager: RunManager,
    client_db_path: str | None,
) -> Response:
    """Return the live trace document, falling back to the persisted transcript."""
    run_id = request.path_params["run_id"]
    run = manager.get(run_id)
    if run is not None:
        spans = sorted(run.spans.values(), key=_span_seq)
        return JSONResponse(
            {
                "schemaVersion": SCHEMA_VERSION,
                "runId": run.run_id,
                "scenario": run.scenario,
                "status": run.status,
                "spans": spans,
                "transcript": run.transcript.to_dict() if run.transcript is not None else None,
            }
        )
    persisted = await _persisted_trace(run_id, client_db_path=client_db_path)
    if persisted is not None:
        return JSONResponse(persisted)
    return JSONResponse(
        {"error": "trace 仅本次进程内可看", "code": "trace_not_available"},
        status_code=404,
    )


async def ingest_run_trace(request: Request, *, manager: RunManager) -> Response:
    """Ingest the cross-process server spans of one run."""
    run = manager.get(request.path_params["run_id"])
    if run is None:
        # A stale child process posts spans for a run that this UI instance does not own (for
        # example after a UI restart). Keep the reason in ui.log so the operator can tell it
        # apart from a token mismatch.
        _LOGGER.warning("trace ingest rejected: unknown run %s", request.path_params["run_id"])
        return JSONResponse({"error": "Unknown run.", "code": "unknown_run"}, status_code=404)
    if not _trace_token_ok(request):
        _LOGGER.warning("trace ingest rejected: invalid token")
        return JSONResponse(
            {"error": "Invalid trace token.", "code": "trace_token_invalid"},
            status_code=403,
        )
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(
            {"error": "The body must be a JSON span or span list.", "code": "trace_body_invalid"},
            status_code=400,
        )
    spans = _coerce_trace_payload(body)
    if spans is None:
        return JSONResponse(
            {"error": "The body must be a JSON span or span list.", "code": "trace_body_invalid"},
            status_code=400,
        )
    for index, span in enumerate(spans):
        problem = _validate_trace_span(span, run.run_id)
        if problem is not None:
            return JSONResponse(
                {"error": f"span[{index}]: {problem}", "code": "span_invalid"},
                status_code=400,
            )
    created = 0
    for span in spans:
        before = len(run.traces)
        run.record_trace(span)
        if len(run.traces) > before:
            created += 1
    response: dict[str, object] = {"accepted": created, "runId": run.run_id}
    if created < len(spans):
        response["deduplicated"] = len(spans) - created
    return JSONResponse(response, status_code=202)



def _span_seq(span: Mapping[str, object]) -> int:
    """Return the ``seq`` of one span, ``0`` when absent."""
    value = span.get("seq")
    return value if isinstance(value, int) else 0


def _span_from_transcript_event(event: Mapping[str, object]) -> dict[str, object]:
    """Map one persisted transcript trace row back to the ``trace.json`` span shape."""
    return {
        "spanId": event.get("spanId"),
        "parentSpanId": event.get("parentSpanId"),
        "seq": event.get("seq"),
        "phase": event.get("phase"),
        "phaseStep": event.get("phaseStep"),
        "kind": event.get("kind"),
        "title": event.get("summary"),
        "actor": event.get("actor") or "server",
        "side": event.get("side") or "server",
        "direction": event.get("direction"),
        "status": event.get("status"),
        "round": event.get("round"),
        "contextId": event.get("contextId"),
        "taskId": event.get("taskId"),
        "detail": event.get("detail"),
        "startedAt": event.get("ts"),
        "durationMs": event.get("durationMs"),
    }


def _trace_token_ok(request: Request) -> bool:
    """Check the local trace token (``A2AT_SAMPLE_TRACE_TOKEN``), failing closed.

    The server process only posts server spans when ``run_demo.py --ui`` configured the same token
    for both processes (design §4/§7). Without a configured token the ingestion route is disabled
    instead of open, so a stray process cannot inject rows into a run timeline.
    """
    expected = os.environ.get("A2AT_SAMPLE_TRACE_TOKEN", "").strip()
    if not expected:
        return False
    supplied = request.headers.get("x-a2at-trace-token", "").strip()
    if supplied == expected:
        return True
    authorization = request.headers.get("authorization", "")
    return authorization == f"Bearer {expected}"


def _coerce_trace_payload(body: object) -> list[dict[str, object]] | None:
    """Return the spans of one JSON list/dict body, ``None`` when malformed."""
    if isinstance(body, list):
        if not all(isinstance(item, Mapping) for item in body):
            return None
        return [dict(item) for item in body if isinstance(item, Mapping)]
    if isinstance(body, Mapping):
        nested = body.get("spans")
        if isinstance(nested, list):
            return _coerce_trace_payload(nested)
        return [dict(body)]
    return None


def _validate_trace_span(span: Mapping[str, object], run_id: str) -> str | None:
    """Validate one ingested server span; return a readable problem, ``None`` when valid.

    The UI is the single owner of the ordering and of the phase vocabulary, so it rejects a
    malformed envelope early: an unknown phase or schema version, a non-string kind/title, a
    ``detail`` that is not an object, or a ``runId`` pointing at another run.
    """
    schema_version = span.get("schemaVersion")
    if schema_version is not None and schema_version != SCHEMA_VERSION:
        return f"unsupported schemaVersion {schema_version!r}"
    span_run_id = span.get("runId")
    if span_run_id not in (None, "") and span_run_id != run_id:
        return f"runId {span_run_id!r} does not match the run"
    phase = span.get("phase")
    # ``task_modify`` is an optional two-phase phase; it is not part of every run's phase set but
    # is a valid span phase once a Modify continuation starts.
    allowed_phases = (*PHASES, PHASE_TASK_MODIFY)
    if not isinstance(phase, str) or phase not in allowed_phases:
        return f"unknown phase {phase!r}; expected one of {allowed_phases}"
    kind = span.get("kind")
    if not isinstance(kind, str) or not kind.strip():
        return "kind must be a non-empty string"
    for field_name in ("spanId", "title", "stage", "actor", "side", "status"):
        value = span.get(field_name)
        if value is not None and not isinstance(value, str):
            return f"{field_name} must be a string"
    detail = span.get("detail")
    if detail is not None and not isinstance(detail, Mapping):
        return "detail must be an object"
    duration = span.get("durationMs")
    if duration is not None and not isinstance(duration, (int, float)):
        return "durationMs must be a number"
    return None
