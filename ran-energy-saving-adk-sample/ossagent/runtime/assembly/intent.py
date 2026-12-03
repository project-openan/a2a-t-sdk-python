"""Intent observation helpers of the client runtime."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any

from shared.trace import (
    PHASE_TASK_PROMPT,
    TraceRecorder,
    current_trace,
)

from ossagent.understanding.intent import (
    ProcessedIntent,
)

_LOGGER = logging.getLogger("ran_energy_saving.client_runtime")

def _intent_fields(intent: ProcessedIntent | None) -> dict[str, object]:
    """Map one parsed intent to the Task-T parameter names used by the accept refill.

    The values come from request understanding, so the refill has an LLM-derived base even when the
    decision model only supplies the negotiated item.
    """
    if intent is None:
        return {}
    fields: dict[str, object] = {
        "operationType": intent.operation_type,
        "region": intent.region,
        "siteList": ",".join(intent.sites),
        "guaranteedThroughputTarget": ", ".join(intent.windows),
        "energySavingGoal": intent.energy_saving_goal,
        "task_description": intent.task_description,
        "expectedOutput": intent.expected_output,
        "backgroundEvent": intent.background_event,
    }
    return {key: value for key, value in fields.items() if value}


def _emit_intent_span(
    *,
    trace_sink: Callable[[dict[str, object]], None] | None,
    intent: ProcessedIntent,
    mode: str,
    scenario: str,
) -> None:
    """Publish the business intent as one trace row."""
    if trace_sink is None:
        return
    recorder = TraceRecorder(current_trace().run_id or "", id_prefix="intent")
    span = recorder.emit(
        kind="intent_processed",
        phase=PHASE_TASK_PROMPT,
        title="Intent processed",
        actor="client",
        side="client",
        direction="internal",
        detail={
            "mode": mode,
            "scenario": scenario,
            "source": intent.source,
            "rawRequest": intent.raw_request,
            "normalizedText": intent.normalized_text,
            "intent": intent.to_dict(),
            "missingFields": list(intent.missing_fields),
            "conflicts": list(intent.conflicts),
            "warnings": list(intent.warnings),
        },
    )
    trace_sink(span.to_dict())


def _emit_intent_span_from_task(
    task: asyncio.Task[ProcessedIntent],
    *,
    trace_sink: Callable[[dict[str, object]], None] | None,
    mode: str,
    scenario: str,
) -> None:
    """Publish the intent row of a concurrently running intent read, ignoring a failed one.

    The callback runs in a copy of the run's context (see :meth:`ClientRuntime.run`), so the
    trace recorder still sees the run id and the task-local sink even though the task finished
    after the flow moved on.
    """
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        _LOGGER.warning("intent read failed; no intent row is published: %s", error)
        return
    _emit_intent_span(
        trace_sink=trace_sink,
        intent=task.result(),
        mode=mode,
        scenario=scenario,
    )


class _IntentFieldsAwaitable:
    """Awaitable adapter turning a concurrent intent task into its Task-T fields.

    A coroutine object would have to be awaited by someone; a run that ends before the flow
    reaches its merge points would leak it with a "never awaited" warning. This object builds the
    coroutine only when it is actually awaited.
    """

    def __init__(self, task: asyncio.Task[ProcessedIntent]) -> None:
        """Wrap one running intent read."""
        self._task = task

    def __await__(self) -> Any:
        """Return the fields read by the wrapped task, ``None`` when the read failed."""
        return self._resolve().__await__()

    async def _resolve(self) -> Mapping[str, object] | None:
        try:
            intent = await self._task
        except Exception as error:  # noqa: BLE001 - the intent layer must not break the run
            _LOGGER.warning("intent fields unavailable; continuing without them: %s", error)
            return None
        return _intent_fields(intent)


