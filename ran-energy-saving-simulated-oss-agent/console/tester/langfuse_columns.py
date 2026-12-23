"""Trace metric columns of the tester arbitration sheet.

Each run's cells come from the configured trace backend: ``console.tester.langsmith_export``
for LangSmith (default) or the vendored ``langfuse_export`` package for Langfuse. The reader
fetches the trace observations and derives the A2A token/negotiation metrics. The export is
fail-open — a missing trace id, an unavailable project, a network error or an unreadable
metrics document yields empty cells plus one note on the report row, never an exception that
would abort the workbook.

A settled result is cached under ``runs/<runId>/langfuse-export/metrics.json`` (the directory
name is kept for compatibility) so a second export (and the tester's background prefetch) never
re-spends quota on the same run. The cache records its backend, so LangSmith and Langfuse
entries are never shared. A fetch taken too soon after the run finished is cached as
*unsettled* and refreshed on the next export; a 429 starts a process-wide cooldown instead of
burning the per-trace budget.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from console.tester.langfuse_export.config import Config
from console.tester.langfuse_export.export import export_metrics
from console.tester.langsmith_export.config import LangSmithConfig
from console.tester.langsmith_export.export import export_metrics as export_langsmith_metrics

from console.tester.messages import TesterMessages

TraceExportConfig = Config | LangSmithConfig

#: File name of the per-run metrics cache inside ``runs/<runId>/langfuse-export``.
METRICS_CACHE_FILENAME: Final[str] = "metrics.json"

#: Cache document layout. Bumped when the token/settle semantics change so an older settled
#: entry (for example one captured before the terminal span arrived) is refetched instead of served.
METRICS_CACHE_VERSION: Final[int] = 5

#: Seconds a Langfuse 429 pauses every fetch (the public API admits 30 requests/minute).
RATE_LIMIT_COOLDOWN_SECONDS: Final[float] = 60.0

#: Wall-clock monotonic deadline of the shared 429 cooldown.
_cooldown_until: float = 0.0
_cooldown_lock: Final = threading.Lock()

TRACE_COLUMN_WIDTHS: Final[tuple[int, ...]] = (
    12, 14, 12, 12, 14, 14, 14,
    14, 14, 14, 14, 14, 14, 14, 14, 14,
    14,
)

#: Message-catalog keys of the headers, in column order.
_TRACE_HEADER_KEYS: Final[tuple[str, ...]] = (
    "langfuse_header_input_tokens",
    "langfuse_header_cached_input_tokens",
    "langfuse_header_output_tokens",
    "langfuse_header_negotiation_triggered",
    "langfuse_header_negotiation_latency",
    "langfuse_header_end_to_end_latency",
    "langfuse_header_client_interceptions",
    "langfuse_header_client_input_tokens",
    "langfuse_header_client_cached_input_tokens",
    "langfuse_header_client_output_tokens",
    "langfuse_header_server_input_tokens",
    "langfuse_header_server_cached_input_tokens",
    "langfuse_header_server_output_tokens",
    "langfuse_header_decision_agent_input_tokens",
    "langfuse_header_decision_agent_cached_input_tokens",
    "langfuse_header_decision_agent_output_tokens",
    "langfuse_header_decision_agent_latency",
)

#: Number of Langfuse columns appended to the arbitration worksheet.
TRACE_COLUMN_COUNT: Final[int] = len(_TRACE_HEADER_KEYS)

#: Message-catalog keys of the header notes; ``None`` leaves the header without a comment.
_TRACE_NOTE_KEYS: Final[tuple[str | None, ...]] = (
    "langfuse_note_input_tokens",
    "langfuse_note_cached_input_tokens",
    "langfuse_note_output_tokens",
    "langfuse_note_negotiation_triggered",
    "langfuse_note_negotiation_latency",
    "langfuse_note_end_to_end_latency",
    "langfuse_note_client_interceptions",
    "langfuse_note_client_input_tokens",
    "langfuse_note_client_cached_input_tokens",
    "langfuse_note_client_output_tokens",
    "langfuse_note_server_input_tokens",
    "langfuse_note_server_cached_input_tokens",
    "langfuse_note_server_output_tokens",
    "langfuse_note_decision_agent_input_tokens",
    "langfuse_note_decision_agent_cached_input_tokens",
    "langfuse_note_decision_agent_output_tokens",
    "langfuse_note_decision_agent_latency",
)

_TRACE_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)

_EMPTY_ROW: Final[tuple[str, ...]] = ("",) * TRACE_COLUMN_COUNT


def trace_column_headers(messages: TesterMessages | None = None) -> tuple[str, ...]:
    """Return the headers in the resolved message set's language (Chinese by default)."""
    resolved = messages if messages is not None else TesterMessages()
    return tuple(resolved.get(key) for key in _TRACE_HEADER_KEYS)


def trace_column_notes(messages: TesterMessages | None = None) -> tuple[str | None, ...]:
    """Return the header notes in the resolved message set's language (Chinese by default)."""
    resolved = messages if messages is not None else TesterMessages()
    return tuple(
        None if key is None else resolved.get(key) for key in _TRACE_NOTE_KEYS
    )


def build_trace_columns(
    config: TraceExportConfig | None,
    *,
    run_id: str,
    trace_id: str,
    out_root: Path,
    settled: bool = True,
    messages: TesterMessages | None = None,
) -> tuple[list[object], str]:
    """Return the trace-metric cells of one run plus an explanatory note.

    ``trace_id`` is the trace id recorded in the run snapshot (``run.langfuse["traceId"]``),
    not the vendor-facing trace id of the first report column. A failure returns empty cells
    and the reason to append to the row's notes cell; this function never raises.

    A settled cache under ``out_root`` is served without a request when it belongs to the same
    backend and trace. ``settled`` marks whether the fetch happened long enough after the run
    finished for the backend to hold every span; an unsettled result is cached but never served,
    so the next export refreshes it.
    """
    if messages is None:
        messages = TesterMessages()
    if config is None:
        return list(_EMPTY_ROW), _failure(messages.get("langfuse_no_credentials"), messages)
    if not trace_id:
        return list(_EMPTY_ROW), _failure(messages.get("langfuse_missing_trace_id"), messages)
    if not _TRACE_ID_PATTERN.match(trace_id):
        return list(_EMPTY_ROW), _failure(messages.get("langfuse_invalid_trace_id"), messages)
    if not run_id:
        return list(_EMPTY_ROW), _failure(messages.get("langfuse_missing_run_id"), messages)
    backend = "langsmith" if isinstance(config, LangSmithConfig) else "langfuse"
    cached = _read_cache(out_root, trace_id, messages, backend)
    if cached is not None:
        return cached
    remaining = _cooldown_remaining()
    if remaining > 0:
        note = messages.get("langfuse_cooldown", seconds=remaining)
        return list(_EMPTY_ROW), _failure(note, messages)
    try:
        if isinstance(config, LangSmithConfig):
            result = export_langsmith_metrics(config, trace_id, run_id=run_id)
        else:
            result = export_metrics(
                config,
                trace_id,
                run_id=run_id,
                expand_metadata=["detail"],
            )
    except Exception as exc:  # noqa: BLE001 - a report export must never fail on observability
        note = _failure(f"{type(exc).__name__}: {exc}", messages)
        _note_rate_limit(note)
        return list(_EMPTY_ROW), note
    metrics = result.get("metrics") if isinstance(result, Mapping) else None
    if not isinstance(metrics, Mapping):
        warnings = result.get("warnings") if isinstance(result, Mapping) else None
        separator = messages.get("export_note_separator")
        detail = (
            separator.join(str(item) for item in warnings)
            if isinstance(warnings, list)
            else ""
        )
        note = _failure(detail or messages.get("langfuse_no_metrics"), messages)
        _note_rate_limit(note)
        return list(_EMPTY_ROW), note
    settled = bool(settled and metrics.get("terminal") is True)
    _write_cache(out_root, trace_id, run_id, metrics, settled=settled, backend=backend)
    return _values(metrics, messages), ""


def _cache_path(out_root: Path) -> Path:
    """Return the metrics cache file of one run."""
    return Path(out_root) / METRICS_CACHE_FILENAME


def _read_cache(
    out_root: Path, trace_id: str, messages: TesterMessages, backend: str
) -> tuple[list[object], str] | None:
    """Return the cached cells when a settled cache belongs to this trace/backend, else ``None``."""
    path = _cache_path(out_root)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(document, Mapping):
        return None
    if document.get("cacheVersion") != METRICS_CACHE_VERSION:
        return None
    if document.get("backend") != backend:
        return None
    if str(document.get("traceId") or "") != trace_id or document.get("settled") is not True:
        return None
    metrics = document.get("metrics")
    if not isinstance(metrics, Mapping):
        return None
    return _values(metrics, messages), ""


def _write_cache(
    out_root: Path,
    trace_id: str,
    run_id: str,
    metrics: Mapping[str, Any],
    *,
    settled: bool,
    backend: str,
) -> None:
    """Write one run's metrics cache atomically; a cache failure never fails the export."""
    document = {
        "cacheVersion": METRICS_CACHE_VERSION,
        "backend": backend,
        "traceId": trace_id,
        "runId": run_id,
        "settled": settled,
        "fetchedAt": datetime.now(UTC).isoformat(timespec="seconds"),
        "metrics": metrics,
    }
    path = _cache_path(out_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(
            json.dumps(document, ensure_ascii=False, default=str), encoding="utf-8"
        )
        temporary.replace(path)
    except OSError:
        # The cache is an optimization; an unwritable run directory must not fail the export.
        return


def _cooldown_remaining() -> int:
    """Return the whole seconds left of the shared 429 cooldown, or ``0``."""
    with _cooldown_lock:
        remaining = _cooldown_until - time.monotonic()
    return max(0, int(remaining))


def _note_rate_limit(note: str) -> None:
    """Start the shared cooldown when a failure is a Langfuse 429."""
    lowered = note.lower()
    if "429" not in lowered and "rate limit" not in lowered and "rate_limit" not in lowered:
        return
    global _cooldown_until
    with _cooldown_lock:
        _cooldown_until = time.monotonic() + RATE_LIMIT_COOLDOWN_SECONDS


def _values(metrics: Mapping[str, Any], messages: TesterMessages | None = None) -> list[object]:
    """Map one metrics document onto the cells; a missing number is blank, not zero."""
    tokens = _map(metrics.get("tokens"))
    by_side = _map(tokens.get("bySide"))
    client = _map(by_side.get("client"))
    server = _map(by_side.get("server"))
    decision_agent = _map(tokens.get("excludedClient"))
    negotiation = _map(metrics.get("negotiation"))
    latency = _map(metrics.get("latency"))
    interception = _map(metrics.get("clientInterception"))
    rounds = _int(negotiation.get("rounds"))
    if messages is None:
        messages = TesterMessages()
    yes_no = "" if rounds is None else (
        messages.get("export_yes") if rounds > 0 else messages.get("export_no")
    )
    return [
        _int(tokens.get("input"), 0),
        _int(tokens.get("cachedInput"), 0),
        _int(tokens.get("output"), 0),
        yes_no,
        _or_blank(_int(negotiation.get("latencyMs"))),
        _or_blank(_int(latency.get("endToEndMs"))),
        _int(interception.get("count"), 0),
        _int(client.get("input"), 0),
        _int(client.get("cachedInput"), 0),
        _int(client.get("output"), 0),
        _int(server.get("input"), 0),
        _int(server.get("cachedInput"), 0),
        _int(server.get("output"), 0),
        _int(decision_agent.get("input"), 0),
        _int(decision_agent.get("cachedInput"), 0),
        _int(decision_agent.get("output"), 0),
        _or_blank(_int(negotiation.get("decisionAgentMs"))),
    ]


def _map(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _int(value: object, default: int | None = None) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _or_blank(value: int | None) -> object:
    return "" if value is None else value


def _failure(reason: str, messages: TesterMessages | None = None) -> str:
    if messages is None:
        messages = TesterMessages()
    text = " ".join(str(reason).split())
    if len(text) > 200:
        text = text[:200] + "…"
    return messages.get("langfuse_unavailable", text=text)
