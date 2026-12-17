"""HTTP routes of the redesigned tester console.

The console is now catalog-driven: it lists the YAML cases, starts one batch item per
``(case, protocol)`` and runs the requested stage chain. Excel is an export format only.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any, Final

from console.tester.langfuse_export.config import Config as LangfuseConfig
from ossagent.run import RunManager
from ossagent.store.adapters import read_client_run_detail
from data_model.run_constants import LANGUAGE_ZH
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response
from starlette.routing import Route
from console.shared.request_source import request_source

from console.tester.corpus.catalog import PROTOCOL_A2A, PROTOCOL_A2A_T, CaseCatalog, CatalogReloadError
from console.tester.langfuse_columns import TRACE_COLUMN_COUNT, build_trace_columns
from console.tester.langfuse_export.normalize import parse_dt
from console.tester.messages import TesterMessages
from console.tester.report import write_report
from console.tester.constants import (
    ALL_STAGES,
    DEFAULT_CONCURRENCY,
    DEFAULT_ROUNDS,
    DEFAULT_WORKING_TIMEOUT_SECONDS,
    MAX_CONCURRENCY,
    MAX_ROUNDS,
    TRACE_PREFETCH_DELAY_SECONDS,
)
from console.tester.coercion import validate_concurrency, validate_rounds
from console.tester.service import EvalBatchManager

#: Directory of the tester page assets.
TESTER_DIR: Final[Path] = Path(__file__).resolve().parent
#: Static assets of the tester page.
TESTER_STATIC_DIR: Final[Path] = TESTER_DIR / "static"

#: Media type of an ``.xlsx`` workbook.
XLSX_MEDIA_TYPE: Final[str] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

#: Anonymous cookie that keeps each browser's batches apart; set when the page is served.
CLIENT_COOKIE: Final[str] = "a2at_tester_client"

#: Lifetime of the browser identity cookie, in seconds.
CLIENT_COOKIE_MAX_AGE: Final[int] = 365 * 24 * 60 * 60

#: Concurrent Langfuse trace exports of one report. Langfuse admits ~30 requests/minute and one
#: trace is 4-6 HTTP calls, so two workers keep a batch under the limit; runs finished before the
#: export are already served by their per-run cache.
TRACE_FETCH_WORKERS: Final[int] = 2
#: Per-trace budget of ``export_metrics`` (fetch observations + derive metrics). This is not the
#: whole-batch budget; a slow batch may take several rounds of it.
TRACE_FETCH_TIMEOUT_SECONDS: Final[float] = 30.0


def build_tester_routes(
    *,
    runs: RunManager,
    protocols: Sequence[str],
    protocol_defaults: Mapping[str, Mapping[str, str]],
    server_url: str | None,
    server_auth_token: str | None,
    runs_dir: Path | None = None,
    client_db_path: str | None = None,
    ems_enabled: bool = False,
    language: str = "",
    model_mode: str = "",
    model_label: str = "",
    metrics_grace_seconds: float = 0.0,
    catalog: CaseCatalog | None = None,
    prompt_client: Any | None = None,
    env_path: Path | None = None,
    scenarios_by_protocol: Mapping[str, Sequence[str]] | None = None,
    pure_hop: str = "",
    trace_config: LangfuseConfig | None = None,
) -> tuple[list[Route], EvalBatchManager]:
    """Build the tester routes and the process-level batch manager."""
    del scenarios_by_protocol
    resolved_language = language or LANGUAGE_ZH
    messages = TesterMessages(resolved_language)
    page_html = (TESTER_STATIC_DIR / "index.html").read_text(encoding="utf-8").replace(
        "__A2AT_LANGUAGE__", resolved_language
    )
    resolved_catalog = catalog or CaseCatalog(language=resolved_language)
    batches = EvalBatchManager(
        runs=runs,
        catalog=resolved_catalog,
        protocol_defaults=protocol_defaults,
        server_url=server_url,
        server_auth_token=server_auth_token,
        runs_dir=runs_dir,
        ems=ems_enabled,
        language=resolved_language,
        model_mode=model_mode,
        model_label=model_label,
        metrics_grace_seconds=metrics_grace_seconds,
        prompt_client=prompt_client,
        env_path=env_path,
        pure_hop=pure_hop,
        trace_config=trace_config,
    )

    async def page(request: Request) -> Response:
        """Serve the tester console shell and remember this browser's anonymous identity."""
        response = HTMLResponse(page_html)
        if not _client_id(request):
            response.set_cookie(
                CLIENT_COOKIE,
                uuid.uuid4().hex,
                max_age=CLIENT_COOKIE_MAX_AGE,
                path="/",
                httponly=True,
                samesite="lax",
            )
        return response

    async def detail_page(request: Request) -> Response:
        """Serve the standalone run-detail page of one run id.

        The URL is the share link: anyone holding the run id can open it. The page reuses the
        tester shell in detail mode and reads the run through the owner-agnostic detail API.
        """
        run_id = request.path_params["run_id"]
        meta = f'<meta name="a2at-detail-run" content="{escape(run_id)}">'
        return HTMLResponse(page_html.replace("</head>", f"  {meta}\n</head>", 1))

    async def run_detail(request: Request) -> Response:
        """Return the owner-agnostic detail of one run for the shared page."""
        run_id = request.path_params["run_id"]
        location = batches.locate_run(run_id)
        if location is None:
            location = await _run_only_detail(
                run_id, runs=runs, runs_dir=runs_dir, client_db_path=client_db_path
            )
        if location is None:
            return JSONResponse(
                {
                    "error": "Run not found; it may have been cleaned up or never existed.",
                    "code": "run_not_found",
                },
                status_code=404,
            )
        return JSONResponse(location)

    async def stylesheet(request: Request) -> Response:
        """Serve the tester stylesheet."""
        del request
        return FileResponse(TESTER_STATIC_DIR / "app.css", media_type="text/css")

    async def script(request: Request) -> Response:
        """Serve the tester module."""
        del request
        return FileResponse(TESTER_STATIC_DIR / "main.js", media_type="text/javascript")

    async def copy_module(request: Request) -> Response:
        """Serve the tester copy layer as an ES module."""
        del request
        return FileResponse(TESTER_STATIC_DIR / "copy.js", media_type="text/javascript")

    async def catalog_query_module(request: Request) -> Response:
        """Serve the case-catalog id expression parser as an ES module."""
        del request
        return FileResponse(TESTER_STATIC_DIR / "catalog_query.js", media_type="text/javascript")

    async def meta(request: Request) -> Response:
        """Describe what the page may offer."""
        del request
        defaults = protocol_defaults.get(PROTOCOL_A2A_T, {})
        return JSONResponse(
            {
                "protocols": [PROTOCOL_A2A_T, PROTOCOL_A2A],
                "stopAfter": list(ALL_STAGES),
                "stageOrder": list(ALL_STAGES),
                "transport": defaults.get("transport", "sse"),
                "discovery": defaults.get("discovery", "direct"),
                "defaults": {
                    "stopAfter": "accepted",
                    "timeoutSeconds": None,
                    "workingTimeoutSeconds": DEFAULT_WORKING_TIMEOUT_SECONDS,
                    "concurrency": DEFAULT_CONCURRENCY,
                    "rounds": DEFAULT_ROUNDS,
                },
                "maxConcurrency": MAX_CONCURRENCY,
                "maxRounds": MAX_ROUNDS,
                "runnerDefaultsIndicateCase": True,
                "catalogCount": resolved_catalog.count,
                "modelMode": model_mode,
                "emsEnabled": ems_enabled,
                "advertisedProtocols": list(protocols),
                "language": resolved_language,
            }
        )

    async def catalog_rows(request: Request) -> Response:
        """Return the whole case catalog; the page filters it client-side."""
        del request
        return JSONResponse({"cases": batches.catalog(), "count": resolved_catalog.count})

    async def catalog_reload(request: Request) -> Response:
        """Re-read the case YAML directory without restarting the UI process.

        A malformed file rejects the whole reload: the catalog keeps serving the previous
        snapshot, so one broken edit cannot empty the console mid-acceptance.
        """
        del request
        try:
            outcome = await asyncio.to_thread(resolved_catalog.reload)
        except CatalogReloadError as exc:
            return JSONResponse(
                {"error": str(exc), "code": "catalog_reload_failed"}, status_code=422
            )
        return JSONResponse(outcome.to_dict())

    async def catalog_detail(request: Request) -> Response:
        """Return one case's summary and its full YAML document (read-only)."""
        try:
            case_id = int(request.path_params["case_id"])
        except ValueError:
            return JSONResponse(
                {"error": messages.get("unknown_case"), "code": "unknown_case"}, status_code=404
            )
        case = resolved_catalog.get(case_id)
        summary = next(
            (row for row in resolved_catalog.summaries() if row.id == case_id), None
        )
        if case is None or summary is None:
            return JSONResponse(
                {"error": messages.get("unknown_case"), "code": "unknown_case"}, status_code=404
            )
        document = {key: value for key, value in case.items() if key != "_path"}
        return JSONResponse({"summary": summary.to_dict(), "case": document})

    async def create_batch(request: Request) -> Response:
        """Create a draft batch from selected cases and protocols."""
        try:
            body = await _json_body(request, messages)
            snapshot = batches.create(
                case_ids=_int_list(body.get("caseIds"), "caseIds", messages),
                protocols=_str_list(body.get("protocols"), "protocols", messages),
                # A test stops once the Task is accepted: the vendor pushes no final state (or
                # pushes it minutes later), so waiting for it only turns a completed negotiation
                # into a timeout. A caller that wants the final state asks for it explicitly.
                stop_after=str(body.get("stopAfter") or "accepted"),
                timeout_seconds=_optional_float(body.get("timeoutSeconds"), messages),
                working_timeout_seconds=_optional_float(
                    body.get("workingTimeoutSeconds"), messages
                ),
                principles_version=_optional_str(body.get("principlesVersion")),
                ems_version=_optional_str(body.get("emsVersion")),
                keep_tasks=bool(body.get("keepTasks")),
                concurrency=_concurrency(body.get("concurrency"), messages),
                rounds=_rounds(body.get("rounds"), messages),
                owner=_client_id(request),
                owner_source=request_source(request, "tester"),
            )
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc), "code": "invalid_request"}, status_code=400)
        return JSONResponse(snapshot, status_code=201)

    async def create_scratch(request: Request) -> Response:
        """Create a one-item ad-hoc batch."""
        try:
            body = await _json_body(request, messages)
            client_conditions = body.get("clientConditions")
            snapshot = batches.create_scratch(
                user_input=str(body.get("userInput") or ""),
                protocol=str(body.get("protocol") or PROTOCOL_A2A_T),
                client_conditions=(
                    client_conditions if isinstance(client_conditions, str) else ""
                ),
                stop_after=str(body.get("stopAfter") or "accepted"),
                timeout_seconds=_optional_float(body.get("timeoutSeconds"), messages),
                keep_tasks=bool(body.get("keepTasks")),
                owner=_client_id(request),
                owner_source=request_source(request, "tester"),
            )
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc), "code": "invalid_request"}, status_code=400)
        return JSONResponse(snapshot, status_code=201)

    async def list_batches(request: Request) -> Response:
        """List recent persisted batches (newest first)."""
        try:
            limit = int(request.query_params.get("limit", "20"))
        except ValueError:
            limit = 20
        return JSONResponse(
            {
                "batches": batches.list_batches(
                    owner=_client_id(request), limit=max(1, min(limit, 100))
                )
            }
        )

    async def get_batch(request: Request) -> Response:
        """Return the live state of one batch."""
        snapshot = batches.get(
            request.path_params["batch_id"], owner=_client_id(request)
        )
        if snapshot is None:
            return JSONResponse({"error": messages.get("unknown_batch"), "code": "unknown_batch"}, status_code=404)
        return JSONResponse(snapshot)

    async def start_batch(request: Request) -> Response:
        """Start a draft batch."""
        try:
            snapshot = await batches.start(
                request.path_params["batch_id"], owner=_client_id(request)
            )
        except KeyError:
            return JSONResponse({"error": messages.get("unknown_batch"), "code": "unknown_batch"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "batch_not_startable"}, status_code=409)
        return JSONResponse(snapshot)

    async def cancel_batch(request: Request) -> Response:
        """Cancel a running batch."""
        batch_id = request.path_params["batch_id"]
        owner = _client_id(request)
        if batches.get(batch_id, owner=owner) is None:
            return JSONResponse({"error": messages.get("unknown_batch"), "code": "unknown_batch"}, status_code=404)
        cancelled = await batches.cancel(batch_id, owner=owner)
        if not cancelled:
            return JSONResponse(
                {"error": messages.get("batch_not_running"), "code": "batch_not_running"},
                status_code=409,
            )
        return JSONResponse({"accepted": True, "batchId": batch_id})

    async def retry_batch(request: Request) -> Response:
        """Create a draft batch from the failed/errored/cancelled items."""
        try:
            snapshot = await batches.retry(
                request.path_params["batch_id"], owner=_client_id(request)
            )
        except KeyError:
            return JSONResponse({"error": messages.get("unknown_batch"), "code": "unknown_batch"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "batch_not_retryable"}, status_code=409)
        return JSONResponse(snapshot, status_code=201)

    async def cancel_item(request: Request) -> Response:
        """Cancel one item of a running batch, leaving the other items running."""
        try:
            index = int(request.path_params["index"])
        except ValueError:
            return JSONResponse({"error": messages.get("invalid_item_index"), "code": "invalid_index"}, status_code=404)
        try:
            payload = await batches.cancel_item(
                request.path_params["batch_id"], index, owner=_client_id(request)
            )
        except KeyError:
            return JSONResponse({"error": messages.get("unknown_batch"), "code": "unknown_batch"}, status_code=404)
        except IndexError:
            return JSONResponse({"error": messages.get("invalid_item_index"), "code": "invalid_index"}, status_code=404)
        except ValueError as exc:
            return JSONResponse(
                {"error": str(exc), "code": "item_not_cancellable"}, status_code=409
            )
        return JSONResponse(payload)

    async def rerun_item(request: Request) -> Response:
        """Rerun one item of a finished batch in place."""
        try:
            index = int(request.path_params["index"])
        except ValueError:
            return JSONResponse({"error": messages.get("invalid_item_index"), "code": "invalid_index"}, status_code=409)
        try:
            snapshot = await batches.rerun_item(
                request.path_params["batch_id"], index, owner=_client_id(request)
            )
        except KeyError:
            return JSONResponse({"error": messages.get("unknown_batch"), "code": "unknown_batch"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "code": "batch_not_rerunnable"}, status_code=409)
        return JSONResponse(snapshot, status_code=202)

    async def export_json(request: Request) -> Response:
        """Download the batch as JSON."""
        batch_id = request.path_params["batch_id"]
        snapshot = batches.get(batch_id, owner=_client_id(request))
        if snapshot is None:
            return JSONResponse({"error": messages.get("unknown_batch"), "code": "unknown_batch"}, status_code=404)
        return Response(
            json.dumps(snapshot, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="tester-report-{batch_id}.json"'},
        )

    async def export_xlsx(request: Request) -> Response:
        """Download the batch as an XLSX report.

        ``langfuseColumns`` is ``auto`` (fetch when a project is configured), ``0`` (never fetch)
        or ``1`` (fetch and report per-run failures); any other value is a 400, never a silent
        fallback.
        """
        batch_id = request.path_params["batch_id"]
        snapshot = batches.get(batch_id, owner=_client_id(request))
        if snapshot is None:
            return JSONResponse({"error": messages.get("unknown_batch"), "code": "unknown_batch"}, status_code=404)
        langfuse_columns = request.query_params.get("langfuseColumns", "auto")
        if langfuse_columns not in {"auto", "0", "1"}:
            return JSONResponse(
                {
                    "error": messages.get("invalid_langfuse_columns"),
                    "code": "invalid_langfuse_columns",
                },
                status_code=400,
            )
        # The export follows the batch's generation language, not the process language (D9).
        batch_messages = TesterMessages(str(snapshot.get("language") or LANGUAGE_ZH))
        trace_columns = None
        if langfuse_columns == "1" or (langfuse_columns == "auto" and trace_config is not None):
            if trace_config is not None:
                # Langfuse/the server can report spans seconds after the run ends. Wait the same
                # window as the background prefetch, so an immediate export does not cache a trace
                # without its late server spans.
                delay = _trace_settle_delay(snapshot)
                if delay > 0:
                    await asyncio.sleep(delay)
            trace_columns = await asyncio.to_thread(
                _trace_columns, snapshot, trace_config, runs_dir, batch_messages
            )
        content = await asyncio.to_thread(
            write_report,
            snapshot,
            runs_dir=runs_dir,
            trace_columns=trace_columns,
            messages=batch_messages,
        )
        return Response(
            content,
            media_type=XLSX_MEDIA_TYPE,
            headers={"Content-Disposition": f'attachment; filename="tester-report-{batch_id}.xlsx"'},
        )

    routes = [
        Route("/tester", page),
        # A run id is its own share link; the page and API are deliberately read-only.
        Route("/runs/{run_id}", detail_page),
        Route("/api/runs/{run_id}/detail", run_detail),
        Route("/tester/app.css", stylesheet),
        Route("/tester/main.js", script),
        Route("/tester/copy.js", copy_module),
        Route("/tester/catalog_query.js", catalog_query_module),
        Route("/api/tester/meta", meta),
        Route("/api/tester/catalog", catalog_rows),
        # Must precede the ``{case_id}`` route: Starlette matches in declaration order and would
        # otherwise read "reload" as a case id.
        Route("/api/tester/catalog/reload", catalog_reload, methods=["POST"]),
        Route("/api/tester/catalog/{case_id}", catalog_detail),
        Route("/api/tester/batches", list_batches),
        Route("/api/tester/batches", create_batch, methods=["POST"]),
        Route("/api/tester/scratch", create_scratch, methods=["POST"]),
        Route("/api/tester/batches/{batch_id}", get_batch),
        Route("/api/tester/batches/{batch_id}/start", start_batch, methods=["POST"]),
        Route("/api/tester/batches/{batch_id}/cancel", cancel_batch, methods=["POST"]),
        Route("/api/tester/batches/{batch_id}/retry", retry_batch, methods=["POST"]),
        Route(
            "/api/tester/batches/{batch_id}/items/{index}/cancel",
            cancel_item,
            methods=["POST"],
        ),
        Route(
            "/api/tester/batches/{batch_id}/items/{index}/rerun",
            rerun_item,
            methods=["POST"],
        ),
        Route("/api/tester/batches/{batch_id}/export.json", export_json),
        Route("/api/tester/batches/{batch_id}/export.xlsx", export_xlsx),
    ]
    return routes, batches


async def _run_only_detail(
    run_id: str,
    *,
    runs: RunManager,
    runs_dir: Path | None,
    client_db_path: str | None,
) -> dict[str, object] | None:
    """Return the degraded, run-level detail of a run that no tester batch owns.

    A presentation run has no tester item; its evidence is the live run, the persisted client
    record and the wire log on disk. ``None`` (never another run) is the only fallback.
    """
    if not run_id:
        return None
    live = runs.get(run_id)
    persisted_detail: Mapping[str, object] | None = None
    if client_db_path:
        persisted_detail = await asyncio.to_thread(
            read_client_run_detail, client_db_path, run_id
        )
    has_wire = False
    if runs_dir is not None:
        run_dir = Path(runs_dir) / run_id
        has_wire = run_dir.is_dir() and any(run_dir.glob("wire*.jsonl"))
    if live is None and persisted_detail is None and not has_wire:
        return None
    persisted = persisted_detail or {}
    return {
        "runId": run_id,
        "found": True,
        "persisted": live is None,
        "role": "run",
        "batch": None,
        "index": None,
        "caseId": None,
        "caseName": "",
        "item": None,
        "wire": has_wire,
        "run": {
            "live": live is not None,
            "runId": run_id,
            "status": live.status if live is not None else str(persisted.get("status") or ""),
            "protocol": live.protocol if live is not None else str(persisted.get("protocol") or ""),
            "detached": live.detached if live is not None else False,
            "remoteTaskId": (live.remote_task_id or "") if live is not None else "",
            "latestTaskState": (live.latest_task_state or "") if live is not None else "",
            "scenario": str(persisted.get("scenario") or ""),
            "userRequest": str(persisted.get("userRequest") or ""),
        },
    }


def _client_id(request: Request) -> str:
    """Return the anonymous browser identity carried by the tester cookie."""
    return (request.cookies.get(CLIENT_COOKIE) or "").strip()


async def _json_body(
    request: Request, messages: TesterMessages
) -> Mapping[str, Any]:
    try:
        payload = json.loads((await request.body()) or b"{}")
    except ValueError as exc:
        raise ValueError(messages.get("invalid_json_body")) from exc
    if not isinstance(payload, Mapping):
        raise ValueError(messages.get("json_body_not_object"))
    return payload


def _int_list(value: object, name: str, messages: TesterMessages) -> list[int]:
    if not isinstance(value, list):
        raise ValueError(messages.get("list_must_be_array", name=name))
    result: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(messages.get("list_must_be_int", name=name))
        result.append(item)
    if not result:
        raise ValueError(messages.get("list_must_not_be_empty", name=name))
    return result


def _optional_str(value: object) -> str | None:
    """Return a non-empty string value or ``None`` (``None`` means per-case)."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _concurrency(value: object, messages: TesterMessages) -> int:
    """Return the requested item concurrency; an absent value keeps the default."""
    if value is None or value == "":
        return DEFAULT_CONCURRENCY
    return validate_concurrency(value, messages)


def _rounds(value: object, messages: TesterMessages) -> int:
    """Return the requested batch rounds; an absent value keeps the default."""
    if value is None or value == "":
        return DEFAULT_ROUNDS
    return validate_rounds(value, messages)


def _optional_float(value: object, messages: TesterMessages) -> float | None:
    """Return a numeric value or ``None`` (``None`` means per-case)."""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(messages.get("invalid_number"))
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(messages.get("invalid_number")) from exc


def _str_list(value: object, name: str, messages: TesterMessages) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(messages.get("list_must_be_array", name=name))
    result = [str(item) for item in value if isinstance(item, str)]
    if not result:
        raise ValueError(messages.get("list_must_not_be_empty", name=name))
    return result


def _trace_settle_delay(
    snapshot: Mapping[str, Any], *, now: datetime | None = None
) -> float:
    """Return how long an export must still wait for the server's late Langfuse spans.

    The background prefetch already waits ``TRACE_PREFETCH_DELAY_SECONDS`` after each run. An
    export taken immediately after the batch finishes bypasses that wait and can cache a trace
    without the server spans that arrive late, so it waits the remaining part of the same window.
    A batch that is still running, or one without a readable ``finishedAt``, is not delayed.
    """
    finished_at = snapshot.get("finishedAt")
    parsed = parse_dt(finished_at) if isinstance(finished_at, str) else None
    if parsed is None:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    reference = now or datetime.now(timezone.utc)
    elapsed = (reference - parsed).total_seconds()
    return max(0.0, min(TRACE_PREFETCH_DELAY_SECONDS, TRACE_PREFETCH_DELAY_SECONDS - elapsed))


def _trace_columns(
    snapshot: Mapping[str, Any],
    config: LangfuseConfig | None,
    runs_dir: Path | None,
    messages: TesterMessages | None = None,
) -> dict[str, tuple[list[object], str]]:
    """Fetch the Langfuse cells of every distinct run in one batch snapshot.

    Runs are de-duplicated by ``runId`` (a multi-round batch repeats one run on several rows).
    Every per-trace failure stays on that row; a failed fetch never aborts the workbook.
    ``messages`` is the batch's message set (Chinese when omitted).
    """
    resolved_messages = messages if messages is not None else TesterMessages()
    targets: dict[str, str] = {}
    items = snapshot.get("items")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping):
            continue
        run_id = str(item.get("runId") or "")
        trace_id = str(item.get("langfuseTraceId") or "")
        if run_id and run_id not in targets:
            targets[run_id] = trace_id
    if not targets:
        return {}
    if runs_dir is None:
        empty = [""] * TRACE_COLUMN_COUNT
        note = resolved_messages.get(
            "langfuse_unavailable",
            text=resolved_messages.get("langfuse_runs_dir_missing"),
        )
        return {run_id: (list(empty), note) for run_id in targets}
    with ThreadPoolExecutor(max_workers=min(TRACE_FETCH_WORKERS, len(targets))) as pool:
        # Only forward the message set when the caller supplied one, so a direct call keeps the
        # historical four-argument helper contract (used by tests and older callers).
        message_kwargs: dict[str, TesterMessages] = (
            {"messages": messages} if messages is not None else {}
        )
        futures = {
            pool.submit(
                _trace_columns_with_timeout,
                config,
                run_id,
                trace_id,
                runs_dir / run_id / "langfuse-export",
                **message_kwargs,
            ): run_id
            for run_id, trace_id in targets.items()
        }
        collected: dict[str, tuple[list[object], str]] = {}
        for future, run_id in futures.items():
            try:
                collected[run_id] = future.result()
            except Exception as exc:  # noqa: BLE001 - one bad trace must not fail the report
                collected[run_id] = (
                    [""] * TRACE_COLUMN_COUNT,
                    resolved_messages.get(
                        "langfuse_unavailable",
                        text=f"{type(exc).__name__}: {exc}",
                    ),
                )
        return collected


def _trace_columns_with_timeout(
    config: LangfuseConfig | None,
    run_id: str,
    trace_id: str,
    out_root: Path,
    *,
    messages: TesterMessages | None = None,
) -> tuple[list[object], str]:
    """Run one export under the per-trace budget, leaving a note instead of raising."""
    resolved_messages = messages if messages is not None else TesterMessages()
    empty: list[object] = [""] * TRACE_COLUMN_COUNT
    pool = ThreadPoolExecutor(max_workers=1)
    future = pool.submit(
        build_trace_columns,
        config,
        run_id=run_id,
        trace_id=trace_id,
        out_root=out_root,
        messages=messages,
    )
    try:
        return future.result(timeout=TRACE_FETCH_TIMEOUT_SECONDS)
    except FuturesTimeoutError:
        future.cancel()
        return empty, resolved_messages.get(
            "langfuse_unavailable",
            text=resolved_messages.get(
                "langfuse_timeout", seconds=TRACE_FETCH_TIMEOUT_SECONDS
            ),
        )
    except Exception as exc:  # noqa: BLE001 - one bad trace must not fail the report
        return empty, resolved_messages.get(
            "langfuse_unavailable", text=f"{type(exc).__name__}: {exc}"
        )
    finally:
        # The export may still be blocked on a socket; do not hold the batch for it.
        pool.shutdown(wait=False, cancel_futures=True)


__all__ = ["TESTER_DIR", "build_tester_routes"]
