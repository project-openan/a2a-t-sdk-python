"""HTTP surface of the presentation page.

The module builds the page shell, ``/api/meta``, the run lifecycle APIs (start, status, events,
cancel, decisions, intent, wire), the cross-process trace APIs and the ``/static`` mount. The
application factory only passes the process-level manager and resolved defaults.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Final

from ossagent.run import STATUS_RUNNING, RunConflictError, RunManager, RunState
from ossagent.store.ports import ClientStore
from infra.config import SampleConfig
from data_model.models import NegotiationDecision
from sse_starlette.sse import EventSourceResponse
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from console.chat.ems_tasks import build_ems_task_routes
from console.chat.evidence import (
    build_evidence_document,
    parse_evidence_options,
    render_evidence_json,
    render_evidence_text,
)
from console.chat.start_run import StartRunDefaults, _start_error, parse_start_run
from console.chat.trace import ingest_run_trace, run_trace_json
from console.shared.request_source import request_source
from console.shared.wire_records import read_wire_records

#: Static directory of the presentation page served to an audience.
CHAT_DIR: Final[Path] = Path(__file__).resolve().parent / "static"

#: Entry files the page cannot load without.
_CHAT_ENTRY_ASSETS: Final[tuple[str, ...]] = ("index.html", "app.css", "js/main.js")

_LOGGER = logging.getLogger("ran_energy_saving.web.chat")

#: Trace ingest path; it is exempt from the user bearer and authenticated by the trace token.
TRACE_INGEST_PATH_PATTERN: Final[re.Pattern[str]] = re.compile(r"/api/runs/[^/]+/trace")

#: A run id is an opaque token, never a path fragment; this also blocks traversal in the evidence
#: reader, which joins it under the runs directory.
RUN_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def chat_assets_present(directory: Path = CHAT_DIR) -> bool:
    """Return whether every entry asset of the page exists."""
    return all((directory / name).is_file() for name in _CHAT_ENTRY_ASSETS)


def ensure_chat_assets(directory: Path = CHAT_DIR) -> None:
    """Raise a clear error when the page bundle is incomplete.

    Raises:
        RuntimeError: naming every missing entry asset and the directory that should hold it.
    """
    missing = [name for name in _CHAT_ENTRY_ASSETS if not (directory / name).is_file()]
    if missing:
        raise RuntimeError(
            f"The Web UI assets are missing from {directory}: {', '.join(missing)}. "
            "A partial checkout or a moved source tree cannot serve the page."
        )


class _ChatStaticFiles(StaticFiles):
    """Serve the chat bundle, naming a missing asset root instead of returning a bare 404.

    A Web UI process can outlive a source-tree rename: its page shell is cached at startup, so
    ``/`` keeps answering while every asset under the old directory is gone. A bare 404 sends the
    reader hunting a front-end bug; this reports the real cause and the remedy.
    """

    async def check_config(self) -> None:
        """Skip Starlette's directory assertion; ``get_response`` reports a missing root."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Return the asset, or a diagnostic 503 when the asset root itself is gone."""
        directory = Path(self.directory) if self.directory else None
        if directory is None or not directory.is_dir():
            _LOGGER.warning(
                "the chat asset root %s is missing; the Web UI was probably started before the "
                "source tree moved. Restart the Web UI.",
                directory,
            )
            return PlainTextResponse(
                "The Web UI static assets are missing. The process was probably started before "
                "this source tree was moved or renamed; restart the Web UI.",
                status_code=503,
            )
        return await super().get_response(path, scope)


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


def _live_evidence_payload(manager: RunManager, live: RunState) -> dict[str, object]:
    """Collect the live run fields the evidence builder cannot read from persistence yet.

    A stuck run is the most urgent forensic case, but its final turn is still in memory. The
    snapshot is read here, on the event loop, so the evidence thread never touches mutable run
    state. The live task map lets a handed-over run name a successor that has not finished (and
    therefore has no persisted Task id yet).
    """
    live_task_runs: dict[str, list[str]] = {}
    for candidate in manager.live_runs():
        for task_id in (candidate.remote_task_id, candidate.target_task_id):
            if task_id:
                live_task_runs.setdefault(task_id, []).append(candidate.run_id)
    return {
        "snapshot": live.snapshot(),
        "principlesVersion": live.principles_version,
        "negotiationPrinciples": live.negotiation_principles,
        "runMode": live.run_mode,
        "liveTaskRuns": live_task_runs,
    }


def build_run_routes(
    *,
    manager: RunManager,
    runs_dir: Path,
    client_db_path: str | None = None,
    finished_grace_seconds: float,
) -> list[Route]:
    """Build the run-scoped routes of the Web UI."""

    async def run_wire(request: Request) -> Response:
        """Return the redacted EMS exchanges of one run, as the wire inspector shows them."""
        run_id = request.path_params["run_id"]
        records = await asyncio.to_thread(read_wire_records, runs_dir, run_id)
        return JSONResponse({"runId": run_id, "records": records, "enabled": bool(records)})

    async def run_evidence(request: Request) -> Response:
        """Return one run's self-contained forensic evidence package."""
        run_id = request.path_params["run_id"]
        if not RUN_ID_PATTERN.fullmatch(run_id) or run_id in {".", ".."}:
            return JSONResponse(
                {"error": "The run id is not a safe opaque token.", "code": "invalid_run_id"},
                status_code=400,
            )
        try:
            options = parse_evidence_options(request.query_params)
        except ValueError as exc:
            return JSONResponse(
                {"error": str(exc), "code": "invalid_evidence_params"},
                status_code=400,
            )
        live = manager.get(run_id)
        live_payload = _live_evidence_payload(manager, live) if live is not None else None
        document = await asyncio.to_thread(
            build_evidence_document,
            run_id=run_id,
            runs_dir=runs_dir,
            client_db_path=client_db_path,
            live=live_payload,
            options=options,
        )
        if document is None:
            return JSONResponse(
                {"error": "Unknown run.", "code": "unknown_run"}, status_code=404
            )
        if options.output_format == "json":
            body = render_evidence_json(document)
            media_type = "application/json; charset=utf-8"
            suffix = "json"
        else:
            body = render_evidence_text(document)
            media_type = "text/plain; charset=utf-8"
            suffix = "txt"
        filename = f"run-{run_id[:8]}-evidence.{suffix}"
        return Response(
            content=body,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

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
        Route("/api/runs/{run_id}/evidence", run_evidence),
        Route("/api/runs/{run_id}", run_status),
        Route("/api/runs/{run_id}/cancel", cancel_run, methods=["POST"]),
        Route("/api/runs/{run_id}/events", run_events),
        Route("/api/runs/{run_id}/decisions", submit_decision, methods=["POST"]),
        Route("/api/runs/{run_id}/intent", submit_intent, methods=["POST"]),
    ]


def build_chat_routes(
    *,
    config: SampleConfig,
    manager: RunManager,
    client_store: ClientStore | None,
    runs_dir: Path,
    finished_grace_seconds: float,
    start_defaults: StartRunDefaults,
    meta_payload: Mapping[str, object],
    index_html: str,
) -> list[BaseRoute]:
    """Build the page shell, metadata, run API, trace API and static assets of the presentation."""

    async def index(request: Request) -> Response:
        del request
        return HTMLResponse(index_html)

    async def meta(request: Request) -> Response:
        del request
        return JSONResponse(dict(meta_payload))

    async def start_run(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            return _start_error("The request body must be a JSON object.", code="body_not_object")
        parsed = await parse_start_run(body, start_defaults)
        if isinstance(parsed, JSONResponse):
            return parsed
        try:
            run = await manager.start(
                parsed.scenario,
                parsed.mode,
                parsed.transport,
                parsed.discovery,
                parsed.user_request,
                protocol=parsed.protocol,
                conversation_id=parsed.conversation_id,
                external_conversation_id=parsed.external_conversation_id,
                trace_id=parsed.trace_id,
                chain_id=parsed.chain_id,
                parent_run_id=parsed.parent_run_id,
                user_id=parsed.user_id or "web-user",
                idempotency_key=parsed.idempotency_key,
                intent_mode=parsed.intent_mode,
                source=request_source(request, parsed.raw_source),
                target_task_id=parsed.target_task_id,
                target_context_id=parsed.target_context_id,
                target_server_task_id=parsed.target_server_task_id,
                target_server_context_id=parsed.target_server_context_id,
            )
        except RunConflictError as exc:
            return JSONResponse({"error": str(exc), "code": "run_conflict"}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "invalid_run"}, status_code=400)
        reused = run.task is None
        return JSONResponse(
            {
                "runId": run.run_id,
                "conversationId": run.conversation_id,
                "traceId": run.trace_id,
                "chainId": run.chain_id,
                "parentRunId": run.parent_run_id or None,
                "deduplicated": reused,
                "protocol": run.protocol,
                "language": config.language,
                "modelMode": config.model_mode,
                "modelLabel": config.model_label,
                "discovery": parsed.discovery,
                "intentMode": run.intent_mode or parsed.intent_mode,
            },
            status_code=200 if reused else 202,
        )

    async def run_trace(request: Request) -> Response:
        return await run_trace_json(
            request, manager=manager, client_db_path=config.client_db_path
        )

    async def ingest_trace(request: Request) -> Response:
        return await ingest_run_trace(request, manager=manager)

    return [
        Route("/", index),
        Route("/api/meta", meta),
        *build_ems_task_routes(config=config, manager=manager, client_store=client_store),
        Route("/api/runs", start_run, methods=["POST"]),
        *build_run_routes(
            manager=manager,
            runs_dir=runs_dir,
            client_db_path=config.client_db_path,
            finished_grace_seconds=finished_grace_seconds,
        ),
        Route("/api/runs/{run_id}/trace", ingest_trace, methods=["POST"]),
        Route("/api/runs/{run_id}/trace.json", run_trace),
        Mount("/static", app=_ChatStaticFiles(directory=CHAT_DIR), name="static"),
    ]


__all__ = ["CHAT_DIR", "build_chat_routes", "build_run_routes"]
