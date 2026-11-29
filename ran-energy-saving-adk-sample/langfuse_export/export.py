"""Output-free Langfuse metric export used by the tester report.

The sample only needs one operation from this package: turn one Langfuse trace id
into the metrics document the arbitration sheet consumes. The former CLI kept a
full directory export (transcript, raw rows, manifest, zip, media) that the tester
never read, so this module keeps only the fetch/normalize/metrics path.

The deployment is Langfuse 5.x, i.e. the observations-first public API, so the
backend is fixed to :class:`~langfuse_export.backend_v4.V4Backend`.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from .backend import Backend
from .backend_v4 import V4Backend
from .client import AuthError, ExportError, LangfuseClient, NotFoundError
from .config import Config, ConfigError
from .metrics import build_metrics, select_run_id
from .normalize import (
    build_tree,
    derive_summary,
    detect_metadata_truncation,
    normalize_scores,
)

TRACE_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,128}$")
ROUND_MODES = ("legacy", "decision")


def _round_mode(value: str) -> str:
    """Validate a round mode before it reaches the metrics builder."""
    if value not in ROUND_MODES:
        raise ValueError(f"round_mode must be one of {', '.join(ROUND_MODES)}: {value!r}")
    return value


def parse_trace_input(value: str) -> tuple[str, str | None]:
    """Return ``(trace_id, url_host)`` from a raw id or a Langfuse trace URL."""
    text = (value or "").strip()
    if not text:
        raise ConfigError("empty trace id")
    if text.startswith("http://") or text.startswith("https://"):
        parts = urlsplit(text)
        segments = [unquote(segment) for segment in parts.path.split("/") if segment]
        trace_id = None
        for index, segment in enumerate(segments):
            if segment in ("traces", "trace") and index + 1 < len(segments):
                trace_id = segments[index + 1]
                break
        if trace_id is None and segments:
            trace_id = segments[-1]
        if not trace_id or not TRACE_ID_RE.match(trace_id):
            raise ConfigError(f"cannot parse trace id from URL: {value}")
        return trace_id, f"{parts.scheme}://{parts.netloc}"
    if not TRACE_ID_RE.match(text):
        raise ConfigError(f"invalid trace id: {value!r} (expected 1-128 of [0-9A-Za-z_-])")
    return text, None


@dataclass
class _Collected:
    """Fetched and derived data shared by the metrics path."""

    client: LangfuseClient
    backend: Backend
    rows: list[dict[str, Any]]
    summary: Any
    warnings: list[str]


def _client_from(config: Config) -> LangfuseClient:
    connect = float(os.environ.get("LANGFUSE_CONNECT_TIMEOUT", "5"))
    read = float(os.environ.get("LANGFUSE_READ_TIMEOUT", "30"))
    return LangfuseClient(
        host=config.host,
        public_key=config.public_key,
        secret_key=config.secret_key,
        connect_timeout=connect,
        read_timeout=read,
        proxy=config.proxy,
        no_proxy=config.no_proxy,
        cacert=config.cacert,
        insecure=config.insecure,
    )


def _close_client(client: Any) -> None:
    """Close a client if it supports it (test doubles may not)."""
    close = getattr(client, "close", None)
    if close is not None:
        close()


def _walk(obs: Any) -> list[Any]:
    values = [obs]
    for child in obs.children:
        values.extend(_walk(child))
    return values


def _collect(
    trace_id: str,
    config: Config,
    *,
    expand_metadata: list[str] | None,
    url_host: str | None,
) -> _Collected:
    """Fetch one trace and derive the summary the metrics document needs."""
    warnings: list[str] = []
    if config.host.rstrip("/").endswith("/api/public"):
        config.host = config.host.rstrip("/")[: -len("/api/public")]
        warnings.append("host normalised: dropped /api/public suffix")
    if config.host_source == "default":
        warnings.append(
            f"host not configured; using default EU host {config.host} (set LANGFUSE_HOST)"
        )
    if url_host and url_host.rstrip("/") != config.host.rstrip("/"):
        warnings.append(
            f"URL host {url_host} differs from configured host {config.host}; using configured host"
        )

    client = _client_from(config)
    try:
        backend: Backend = V4Backend(client)
        rows = backend.fetch_observations(trace_id, None, None, expand_metadata or None)
        if not rows:
            raise NotFoundError(
                f"trace not found or no data yet: {trace_id} "
                "(v2 endpoints may lag 10-15 minutes for older SDK/OTel data)"
            )

        scores_rows: list[dict[str, Any]] = []
        try:
            scores_rows = backend.fetch_scores(trace_id)
        except AuthError:
            raise
        except ExportError as exc:
            warnings.append(f"scores fetch failed: {type(exc).__name__}")

        roots, tree_warnings = build_tree(rows, trace_id)
        warnings.extend(tree_warnings)
        scores = normalize_scores(scores_rows)
        observations = [obs for root in roots for obs in _walk(root)]
        summary, summary_warnings = derive_summary(observations, roots, len(scores), trace_id)
        warnings.extend(summary_warnings)
        if detect_metadata_truncation(rows):
            warnings.append("metadata may be truncated by the API; use expand_metadata to expand")

        warnings.extend(backend.warnings)
        if getattr(backend, "truncated", False):
            warnings.append("page limit reached; the export may be incomplete")
    except BaseException:
        _close_client(client)
        raise

    return _Collected(client=client, backend=backend, rows=rows, summary=summary, warnings=warnings)


def export_metrics(
    config: Config,
    trace_id: str,
    *,
    run_id: str | None = None,
    round_mode: str = "legacy",
    expand_metadata: list[str] | None = None,
) -> dict[str, Any]:
    """Return ``{"metrics": ..., "warnings": [...]}`` without writing or printing.

    A failure to find the trace raises; the tester treats that as an empty cell and
    appends the warning to the report row.
    """
    round_mode = _round_mode(round_mode)
    trace_id, url_host = parse_trace_input(trace_id)
    collected = _collect(
        trace_id,
        config,
        expand_metadata=expand_metadata,
        url_host=url_host,
    )
    try:
        return {
            "metrics": build_metrics(
                collected.rows,
                trace_id=trace_id,
                summary=collected.summary,
                run_id=run_id or select_run_id(collected.rows),
                round_mode=round_mode,
            ),
            "warnings": collected.warnings,
        }
    finally:
        _close_client(collected.client)


__all__ = ["export_metrics", "parse_trace_input"]
