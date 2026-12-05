"""HTTP routes of one client run: status, cancel, events, decisions, intent and the wire log.

The routes are built from the process-level run manager so the application factory only wires
them; keeping them here makes the run surface easy to read without the rest of the Web UI.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path

from ossagent.runtime.service import STATUS_RUNNING, RunManager
from shared.models import NegotiationDecision
from sse_starlette.sse import EventSourceResponse
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from web.wire_records import read_wire_records


def _sse_data(message: dict[str, object]) -> dict[str, str]:
    """Render one SSE message payload."""
    return {"data": json.dumps(message, ensure_ascii=False)}


async def _stream_run_events(
    request: Request,
    *,
    manager: RunManager,
    finished_grace_seconds: float,
) -> Response:
    """Stream one run's recorded and live events over SSE."""
    run = manager.get(request.path_params["run_id"])
    if run is None:
        return JSONResponse({"error": "Unknown run.", "code": "unknown_run"}, status_code=404)
    snapshot, queue = run.subscribe()

    async def stream() -> AsyncIterator[dict[str, str]]:
        """Replay recorded messages, then forward live ones (including post-``finished`` spans).

        The stream does not return the moment ``finished`` is seen: the server process posts its
        last trace batch a flush interval later, and those spans belong to this run. A short
        grace window keeps the subscriber attached so the browser sees the server LLM/tool
        rows of a fresh run (design §8: reconnect must not lose events).
        """
        try:
            for message in snapshot:
                yield _sse_data(message)
            deadline: float | None = None
            finished_at = run.finished_at
            if run.finished() and finished_at is not None:
                deadline = finished_at + finished_grace_seconds
            while True:
                # Frames broadcast between ``subscribe`` and the first iteration are already
                # queued; drain them before the deadline can end the stream.
                try:
                    message = queue.get_nowait()
                except asyncio.QueueEmpty:
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return
                        try:
                            message = await asyncio.wait_for(queue.get(), timeout=remaining)
                        except TimeoutError:
                            return
                    else:
                        message = await queue.get()
                yield _sse_data(message)
                if message.get("type") == "finished":
                    finished_at = run.finished_at or time.monotonic()
                    deadline = finished_at + finished_grace_seconds
        finally:
            run.unsubscribe(queue)

    return EventSourceResponse(stream(), ping=15)


def build_run_routes(
    *,
    manager: RunManager,
    runs_dir: Path,
    finished_grace_seconds: float,
) -> list[Route]:
    """Build the run-scoped routes of the Web UI."""

    async def run_wire(request: Request) -> Response:
        """Return the redacted EMS exchanges of one run, as the wire inspector shows them."""
        run_id = request.path_params["run_id"]
        records = await asyncio.to_thread(read_wire_records, runs_dir, run_id)
        return JSONResponse({"runId": run_id, "records": records, "enabled": bool(records)})

    async def run_status(request: Request) -> Response:
        run = manager.get(request.path_params["run_id"])
        if run is None:
            return JSONResponse({"error": "Unknown run.", "code": "unknown_run"}, status_code=404)
        return JSONResponse(run.snapshot())

    async def cancel_run(request: Request) -> Response:
        """Stop one running task (presentation UI cancel button).

        The manager asks the remote transport to cancel its Task first (best effort; the vendor
        EMS is known to answer HTTP 503), then stops the local run. The run task still publishes
        its terminal ``finished`` frame, so every subscriber sees the cancellation.
        """
        run = manager.get(request.path_params["run_id"])
        if run is None:
            return JSONResponse({"error": "Unknown run.", "code": "unknown_run"}, status_code=404)
        if not await manager.cancel(run.run_id):
            return JSONResponse(
                {"error": "The run is already finished.", "code": "run_not_active"},
                status_code=409,
            )
        return JSONResponse({"runId": run.run_id, "status": "cancelled"}, status_code=202)

    async def run_events(request: Request) -> Response:
        return await _stream_run_events(
            request, manager=manager, finished_grace_seconds=finished_grace_seconds
        )

    async def submit_decision(request: Request) -> Response:
        run = manager.get(request.path_params["run_id"])
        if run is None:
            return JSONResponse({"error": "Unknown run.", "code": "unknown_run"}, status_code=404)
        try:
            body = await request.json()
            # ``answerSource``/``answerText`` are page provenance, not protocol fields: read them
            # before validation because the decision model ignores unknown keys. The text is the
            # operator's own wording; a pure A2A answer is sent verbatim downstream.
            source = body.get("answerSource") if isinstance(body, dict) else None
            answer_text = body.get("answerText") if isinstance(body, dict) else None
            decision = NegotiationDecision.model_validate(body)
        except (ValueError, TypeError):
            return JSONResponse(
                {
                    "error": "The body must be a NegotiationDecision JSON object.",
                    "code": "decision_body_invalid",
                },
                status_code=400,
            )
        provider = run.manual_provider
        if run.status != STATUS_RUNNING or not run.pending_decision or provider is None:
            return JSONResponse(
                {"error": "No manual decision is pending for this run."},
                status_code=409,
            )
        run.pending_decision = False
        run.pending_answer_source = source.strip() if isinstance(source, str) and source.strip() else None
        # Acceptance-report `AQ`: the answer moment is here, not when the grounded decision is recorded later.
        run.mark_decision_answered()
        set_answer_text = getattr(provider, "set_answer_text", None)
        if callable(set_answer_text):
            set_answer_text(answer_text if isinstance(answer_text, str) else None)
        provider.submit(decision)
        return JSONResponse({"accepted": True, "runId": run.run_id})

    async def submit_intent(request: Request) -> Response:
        """Resolve approval 1: the engineer confirms or rejects the structured intent."""
        run = manager.get(request.path_params["run_id"])
        if run is None:
            return JSONResponse({"error": "Unknown run.", "code": "unknown_run"}, status_code=404)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                {"error": "The body must be a JSON object.", "code": "body_not_object"},
                status_code=400,
            )
        if not isinstance(body, dict) or not isinstance(body.get("approved"), bool):
            return JSONResponse(
                {
                    "error": "The approved field must be a boolean.",
                    "code": "approved_invalid",
                },
                status_code=400,
            )
        if run.status != STATUS_RUNNING or not run.resolve_intent(body["approved"]):
            return JSONResponse(
                {"error": "No intent review is pending for this run."},
                status_code=409,
            )
        return JSONResponse({"accepted": True, "runId": run.run_id})

    return [
        Route("/api/runs/{run_id}/wire", run_wire),
        Route("/api/runs/{run_id}", run_status),
        Route("/api/runs/{run_id}/cancel", cancel_run, methods=["POST"]),
        Route("/api/runs/{run_id}/events", run_events),
        Route("/api/runs/{run_id}/decisions", submit_decision, methods=["POST"]),
        Route("/api/runs/{run_id}/intent", submit_intent, methods=["POST"]),
    ]


__all__ = ["build_run_routes"]
