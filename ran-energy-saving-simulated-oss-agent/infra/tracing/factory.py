"""Backend selection of the run trace exporter.

``A2AT_SAMPLE_TRACE_BACKEND`` (default ``langsmith``) selects the active backend:

* ``langsmith`` → :func:`infra.tracing.langsmith.create_langsmith_exporter`;
* ``langfuse`` → :func:`infra.tracing.langfuse.create_langfuse_exporter` (legacy).

The manager only depends on this factory and on the common exporter protocol
(``__call__``, ``finish``, ``snapshot``, ``workflow_root_span_id``, ``trace_id``,
``root_span_id``, ``start_vendor_span``).
"""

from __future__ import annotations

from typing import Any

from infra.config import TRACE_BACKEND_LANGFUSE, TRACE_BACKEND_LANGSMITH, SampleConfig
from infra.tracing.langfuse import (
    LangfuseRunMetadata,
    create_langfuse_exporter,
    langfuse_export_active,
)
from infra.tracing.langsmith import create_langsmith_exporter, langsmith_export_active

#: Metadata dataclass shared by both exporters.
RunTraceMetadata = LangfuseRunMetadata


def trace_backend(config: SampleConfig) -> str:
    """Return the configured trace backend name."""
    return str(getattr(config, "trace_backend", TRACE_BACKEND_LANGSMITH) or TRACE_BACKEND_LANGSMITH)


def trace_export_active(config: SampleConfig) -> bool:
    """Return whether the selected backend is configured and will export a run."""
    backend = trace_backend(config)
    if backend == TRACE_BACKEND_LANGFUSE:
        return langfuse_export_active(config)
    if backend == TRACE_BACKEND_LANGSMITH:
        return langsmith_export_active(config)
    return False


def create_trace_exporter(
    config: SampleConfig,
    metadata: RunTraceMetadata,
    *,
    parent_trace_id: str | None = None,
    workflow_root_span_id: str | None = None,
    create_workflow_root: bool = False,
) -> Any | None:
    """Build the exporter of the configured backend, or ``None`` when disabled."""
    backend = trace_backend(config)
    if backend == TRACE_BACKEND_LANGFUSE:
        return create_langfuse_exporter(
            config,
            metadata,
            parent_trace_id=parent_trace_id,
            workflow_root_span_id=workflow_root_span_id,
            create_workflow_root=create_workflow_root,
        )
    if backend == TRACE_BACKEND_LANGSMITH:
        return create_langsmith_exporter(
            config,
            metadata,
            parent_trace_id=parent_trace_id,
            workflow_root_span_id=workflow_root_span_id,
            create_workflow_root=create_workflow_root,
        )
    return None


__all__ = [
    "RunTraceMetadata",
    "create_trace_exporter",
    "trace_backend",
    "trace_export_active",
]
